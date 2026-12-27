"""使用临时模拟账库验证迁移、旁文件隔离与拒绝覆盖。"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance import replica
from warden_agent.finance.replica import restore, snapshot


def _check(db: sqlite3.Connection) -> dict[str, Any]:
    assert db.execute("PRAGMA query_only").fetchone() == (1,)
    return {"合计分": db.execute("SELECT sum(cents) FROM ledger").fetchone()[0]}


def _create(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE ledger(cents INTEGER)")
        db.execute("INSERT INTO ledger VALUES (123)")
        db.commit()


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_wal_and_cross_directory_restore(tmp_path: Path) -> None:
    live = tmp_path / "源账库 #10%.db"
    image = tmp_path / "快照目录" / "搬运.db"
    target = tmp_path / "异地" / "恢复.db"
    _create(live)
    with closing(sqlite3.connect(live)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO ledger VALUES (456)")
        writer.commit()
        writer.execute("INSERT INTO ledger VALUES (999)")
        assert Path(str(live) + "-wal").stat().st_size > 0
        result = snapshot(live, image, validate=_check)
        assert writer.in_transaction
        assert result["checks"] == {"合计分": 579}
        assert result["sha256"] == _sha(image)
        assert result["bytes"] == image.stat().st_size
        assert list(image.parent.iterdir()) == [image]
        writer.rollback()
    restored = restore(image, target, result["sha256"], validate=_check)
    assert restored["checks"] == result["checks"]
    assert image.read_bytes() == target.read_bytes()
    with closing(sqlite3.connect(target)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert db.execute("SELECT sum(cents) FROM ledger").fetchone() == (579,)
    assert list(target.parent.iterdir()) == [target]


def test_reject_invalid_sources_and_same_path(tmp_path: Path) -> None:
    source, dest = tmp_path / "a.db", tmp_path / "b.db"
    with pytest.raises(ValueError):
        snapshot(source, dest, validate=_check)
    assert not source.exists()
    source.write_bytes(b"X" * 4096)
    with pytest.raises(ValueError):
        snapshot(source, dest, validate=_check)
    with pytest.raises(ValueError):
        restore(source, dest, _sha(source), validate=_check)
    assert not dest.exists()
    good = tmp_path / "c.db"
    _create(good)
    before = _sha(good)
    with pytest.raises(ValueError):
        snapshot(good, good, validate=_check)
    with pytest.raises(ValueError):
        restore(good, good, before, validate=_check)
    assert _sha(good) == before


def test_damage_and_independent_digest(tmp_path: Path) -> None:
    image, dest = tmp_path / "a.db", tmp_path / "b.db"
    _create(image)
    original = _sha(image)
    for wrong in ("", "g" * 64, "0" * 64):
        with pytest.raises(ValueError, match="SHA256"):
            restore(image, dest, wrong, validate=_check)
    damaged = bytearray(image.read_bytes())
    damaged[100] = 255
    image.write_bytes(damaged)
    with pytest.raises(ValueError, match="SHA256"):
        restore(image, dest, original, validate=_check)
    with pytest.raises(ValueError):
        restore(image, dest, _sha(image), validate=_check)
    assert list(tmp_path.iterdir()) == [image]


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_existing_destination_or_sidecar(tmp_path: Path, suffix: str) -> None:
    source, dest = tmp_path / "a.db", tmp_path / "b.db"
    _create(source)
    blocked = Path(str(dest) + suffix)
    blocked.write_bytes(b"keep")
    with pytest.raises(ValueError):
        snapshot(source, dest, validate=_check)
    with pytest.raises(ValueError):
        restore(source, dest, _sha(source), validate=_check)
    assert blocked.read_bytes() == b"keep"
    assert set(tmp_path.iterdir()) == {source, blocked}


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_do_not_trust_restore_sidecars(tmp_path: Path, suffix: str) -> None:
    image, dest = tmp_path / "a.db", tmp_path / "b.db"
    _create(image)
    side = Path(str(image) + suffix)
    side.write_bytes(b"foreign")
    with pytest.raises(ValueError):
        restore(image, dest, _sha(image), validate=_check)
    assert not dest.exists()
    assert side.read_bytes() == b"foreign"


def test_callback_failure_and_cleanup(tmp_path: Path) -> None:
    source, dest = tmp_path / "a.db", tmp_path / "b.db"
    _create(source)

    def reject(db: sqlite3.Connection) -> dict[str, Any]:
        raise ValueError("业务拒绝")

    with pytest.raises(ValueError, match="业务拒绝"):
        snapshot(source, dest, validate=reject)
    with pytest.raises(ValueError, match="业务拒绝"):
        restore(source, dest, _sha(source), validate=reject)
    with pytest.raises(ValueError):
        snapshot(source, dest, validate=lambda db: {"ok": False})
    assert list(tmp_path.iterdir()) == [source]


def test_restore_validates_staged_copy(tmp_path: Path) -> None:
    source, dest = tmp_path / "a.db", tmp_path / "b.db"
    _create(source)
    original = source.read_bytes()

    def change_source(db: sqlite3.Connection) -> dict[str, Any]:
        source.write_bytes(b"changed")
        return _check(db)

    restore(source, dest, _sha(source), validate=change_source)
    assert dest.read_bytes() == original


def test_no_clobber_publication_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, dest = tmp_path / "a.db", tmp_path / "b.db"
    _create(source)
    name = "rename" if os.name == "nt" else "link"
    original = getattr(os, name)

    def concurrent_create(src: Path, dst: Path) -> None:
        dst.write_bytes(b"concurrent")
        original(src, dst)

    monkeypatch.setattr(os, name, concurrent_create)
    with pytest.raises(ValueError):
        snapshot(source, dest, validate=_check)
    assert dest.read_bytes() == b"concurrent"
    assert set(tmp_path.iterdir()) == {source, dest}


def test_backup_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source, dest = tmp_path / "a.db", tmp_path / "b.db"
    _create(source)
    monkeypatch.setattr(replica, "_TIMEOUT", 0.0)
    with pytest.raises(TimeoutError):
        snapshot(source, dest, validate=_check)
    assert list(tmp_path.iterdir()) == [source]


def test_new_sidecar_during_validation(tmp_path: Path) -> None:
    source, dest = tmp_path / "a.db", tmp_path / "b.db"
    _create(source)
    side = Path(str(dest) + "-journal")

    def collision(db: sqlite3.Connection) -> dict[str, Any]:
        side.write_bytes(b"keep")
        return _check(db)

    with pytest.raises(ValueError, match="旁文件"):
        restore(source, dest, _sha(source), validate=collision)
    assert side.read_bytes() == b"keep"
    assert set(tmp_path.iterdir()) == {source, side}


def test_validator_cannot_write(tmp_path: Path) -> None:
    source, dest = tmp_path / "a.db", tmp_path / "b.db"
    _create(source)
    original = _sha(source)

    def mutate(db: sqlite3.Connection) -> dict[str, Any]:
        db.execute("DELETE FROM ledger")
        return {}

    with pytest.raises(ValueError, match="SQLite"):
        restore(source, dest, original, validate=mutate)
    assert _sha(source) == original
    assert list(tmp_path.iterdir()) == [source]
