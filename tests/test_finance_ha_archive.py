"""仅用临时模拟库验证仲裁归档和离线复核。"""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from warden_agent.finance import ha_archive
from warden_agent.finance.arbiter import Arbiter
from warden_agent.finance.ha_node import seed, sha
from warden_agent.finance.health import validate
from warden_agent.finance.replica import snapshot
from warden_agent.finance.vault import Vault
from warden_agent.finance.workflow import init_book

CLUSTER = "1" * 32
BACKUP = b"A" * 32
STORAGE = b"B" * 32


@pytest.fixture
def image(tmp_path: Path) -> bytes:
    source = tmp_path / "demo.db"
    init_book(source, "demo", tmp_path / "keys", "甲", "乙", "丙")
    base = tmp_path / "snapshot.db"
    info = snapshot(source, base, validate=validate)
    (tmp_path / "backup.key").write_bytes(BACKUP)
    (tmp_path / "storage.key").write_bytes(STORAGE)
    return seed(base, info["sha256"], CLUSTER)


def _call(
    root: Path,
    action: str,
    *,
    cluster: str = CLUSTER,
    archive: str = "one.wfa",
    key: str = "backup.key",
    storage: str | None = None,
    floor: int = 0,
    output: str = "review.db",
) -> None:
    parser = argparse.ArgumentParser()
    ha_archive.configure_archive(parser)
    args = [action, "--archive-key", str(root / key), "--cluster", cluster]
    if action == "save":
        args += ["--state", str(root / "state.db"), "--output", str(root / archive)]
        if storage:
            args += ["--storage-key", str(root / storage)]
    else:
        args += ["--input", str(root / archive), "--min-revision", str(floor)]
        if action == "extract":
            args += ["--output", str(root / output)]
    ha_archive.run_archive(parser.parse_args(args))


def _changed(data: bytes, sql: str) -> bytes:
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(data)
        db.execute(sql)
        db.commit()
        return db.serialize()


@pytest.mark.parametrize("encrypted", [False, True])
def test_generations(
    tmp_path: Path, image: bytes, capsys: pytest.CaptureFixture[str], encrypted: bool
) -> None:
    storage = "storage.key" if encrypted else None
    arb = Arbiter(tmp_path / "state.db", vault=Vault(STORAGE) if encrypted else None, ttl=60)
    arb.initialize(CLUSTER, image)
    _call(tmp_path, "save", storage=storage)
    saved = json.loads(capsys.readouterr().out)
    assert saved["revision"] == 0 and saved["sha256"] == sha(image)
    first = (tmp_path / "one.wfa").read_bytes()
    assert CLUSTER.encode() not in first and b"SQLite format 3" not in first
    assert bytes.fromhex(sha(image)) not in first
    lease = arb.acquire(CLUSTER, "A", 0, sha(image))
    latest = _changed(image, "PRAGMA user_version=42")
    arb.publish(CLUSTER, "A", lease["term"], 0, sha(image), latest)
    _call(tmp_path, "save", archive="two.wfa", storage=storage)
    assert json.loads(capsys.readouterr().out)["revision"] == 1
    assert (tmp_path / "one.wfa").read_bytes() == first

    # 不再提供仲裁文件或落盘密钥，仍可独立进行复核、提取。
    (tmp_path / "state.db").rename(tmp_path / "away.db")
    (tmp_path / "storage.key").rename(tmp_path / "away.key")
    before = set(tmp_path.iterdir())
    _call(tmp_path, "check", archive="two.wfa", floor=1)
    report = json.loads(capsys.readouterr().out)
    assert report["checks"]["账套数"] == 1 and report["checks"]["待交付"] == 0
    assert report["bytes"] == len(latest) and report["sha256"] == sha(latest)
    assert set(tmp_path.iterdir()) == before
    with pytest.raises(SystemExit):
        _call(tmp_path, "check", floor=1)
    _call(tmp_path, "extract", archive="two.wfa", floor=1)
    assert (tmp_path / "review.db").read_bytes() == latest
    _call(tmp_path, "extract", output="older.db")
    assert (tmp_path / "older.db").read_bytes() == image
    assert not (tmp_path / "state.db").exists()


@pytest.mark.parametrize("storage", [None, "backup.key", "same.key", "wrong.key"])
def test_requires_separate_keys(tmp_path: Path, image: bytes, storage: str | None) -> None:
    same = storage in ("same.key", "backup.key")
    arb = Arbiter(tmp_path / "state.db", vault=Vault(BACKUP if same else STORAGE))
    arb.initialize(CLUSTER, image)
    (tmp_path / "same.key").write_bytes(BACKUP)
    (tmp_path / "wrong.key").write_bytes(b"C" * 32)
    with pytest.raises(SystemExit):
        _call(tmp_path, "save", storage=storage)
    assert not (tmp_path / "one.wfa").exists()


@pytest.mark.parametrize(
    "problem", ["key", "cluster", "format", "stale", "negative", "flip", "truncate", "append"]
)
def test_refuse_before_write(
    tmp_path: Path, image: bytes, problem: str, capsys: pytest.CaptureFixture[str]
) -> None:
    Arbiter(tmp_path / "state.db").initialize(CLUSTER, image)
    _call(tmp_path, "save")
    capsys.readouterr()
    path = tmp_path / "one.wfa"
    blob = path.read_bytes()
    if problem == "flip":
        path.write_bytes(blob[:-1] + bytes([blob[-1] ^ 1]))
    elif problem == "truncate":
        path.write_bytes(blob[:-32])
    elif problem == "append":
        path.write_bytes(blob + b"x")
    for action in ("check", "extract"):
        with pytest.raises(SystemExit) as exc:
            _call(
                tmp_path,
                action,
                key="storage.key" if problem == "key" else "backup.key",
                cluster={"cluster": "a" * 32, "format": "not-a-cluster"}.get(problem, CLUSTER),
                floor={"stale": 1, "negative": -1}.get(problem, 0),
            )
        captured = capsys.readouterr()
        assert exc.value.code == 2 and not captured.out and captured.err
        assert "backup.key" not in captured.err and BACKUP.decode() not in captured.err
        assert not (tmp_path / "review.db").exists()


def test_no_replace_or_sidecars(tmp_path: Path, image: bytes) -> None:
    arb = Arbiter(tmp_path / "state.db")
    arb.initialize(CLUSTER, image)
    _call(tmp_path, "save")
    original = (tmp_path / "one.wfa").read_bytes()
    with pytest.raises(SystemExit):
        _call(tmp_path, "save")
    assert (tmp_path / "one.wfa").read_bytes() == original
    (tmp_path / "review.db-wal").write_bytes(b"occupied")
    for dest in ("state.db", "state.db-journal", "one.wfa", "backup.key", "review.db"):
        with pytest.raises(SystemExit):
            _call(tmp_path, "extract", output=dest)
    assert not (tmp_path / "review.db").exists()
    assert not (tmp_path / "state.db-journal").exists()
    assert (tmp_path / "review.db-wal").read_bytes() == b"occupied"
    assert (tmp_path / "backup.key").read_bytes() == BACKUP
    assert (tmp_path / "one.wfa").read_bytes() == original
    assert arb.fetch(CLUSTER)[1] == image


@pytest.mark.parametrize("problem", ["business", "embedded-cluster", "sha", "sqlite"])
def test_recheck_authenticated_image(tmp_path: Path, image: bytes, problem: str) -> None:
    if problem == "business":
        image = _changed(image, "DELETE FROM payroll_access WHERE role='maker'")
    elif problem == "embedded-cluster":
        image = _changed(image, "UPDATE finance_ha_meta SET cluster='different'")
    elif problem == "sqlite":
        image = image[:-1]
    if problem != "sha":
        Arbiter(tmp_path / "state.db").initialize(CLUSTER, image)
        with pytest.raises(SystemExit):
            _call(tmp_path, "save")
        assert not (tmp_path / "one.wfa").exists()
    digest = bytes(32) if problem == "sha" else bytes.fromhex(sha(image))
    header = ha_archive._HEADER.pack(b"WFA1", bytes.fromhex(CLUSTER), 0, digest)
    sealed = Vault(BACKUP).seal(header + image, ha_archive._CONTEXT)
    (tmp_path / "one.wfa").write_bytes(sealed)
    for action in ("check", "extract"):
        with pytest.raises(SystemExit):
            _call(tmp_path, action)
    assert not (tmp_path / "review.db").exists()
