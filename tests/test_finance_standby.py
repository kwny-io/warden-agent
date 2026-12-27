"""仅在临时目录使用模拟账套，覆盖发布之前和之后两类中断。"""

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

import pytest

from warden_agent.finance import replica
from warden_agent.finance.standby import current_image, install_image, verify_image
from warden_agent.finance.workflow import init_book

CLUSTER = "a1" * 16


@pytest.fixture
def data(tmp_path: Path) -> bytes:
    path = tmp_path / "模拟.db"
    init_book(path, "模拟", tmp_path / "keys", "甲", "乙", "丙")
    return path.read_bytes()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _changed(data: bytes, sql: str = "PRAGMA user_version=7") -> bytes:
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(data)
        db.executescript(sql)
        return db.serialize()


def _put(root: Path, rev: int, data: bytes) -> Path:
    return install_image(root, CLUSTER, rev, _sha(data), data)


def test_two_nodes_restart_order_and_retention(tmp_path: Path, data: bytes) -> None:
    a, b = tmp_path / "甲", tmp_path / "乙"
    assert current_image(a, CLUSTER) is None
    assert verify_image(data, _sha(data))["账套数"] == 1
    initial = _put(a, 0, data)
    stamp = initial.stat().st_mtime_ns
    assert _put(a, 0, data).stat().st_mtime_ns == stamp
    with pytest.raises(ValueError, match="冲突"):
        _put(a, 0, _changed(data))
    for revision in (2, 3, 12):
        _put(a, revision, data)
    peer = _put(b, 12, data)
    assert current_image(b, CLUSTER) == (12, _sha(data), peer)
    assert peer.read_bytes() == data
    assert len(list(a.glob("*.db"))) == 1
    with pytest.raises(ValueError, match="倒退"):
        _put(a, 11, data)
    with pytest.raises(ValueError, match="集群"):
        install_image(a, "b" * 32, 13, _sha(data), data)


def test_invalid_inputs_and_database_checks(tmp_path: Path, data: bytes) -> None:
    root = tmp_path / "节点"
    with pytest.raises(ValueError, match="SHA256"):
        verify_image(data, "0" * 64)
    for bad in (data[:-1], data + b"x", b"x", data[:18] + b"\x02\x02" + data[20:]):
        with pytest.raises(ValueError, match="SQLite"):
            verify_image(bad, _sha(bad))
    for rev in (-1, True, 2**63):
        with pytest.raises(ValueError):
            _put(root, rev, data)
    with pytest.raises(ValueError, match="集群"):
        install_image(root, "A" * 32, 0, _sha(data), data)
    with pytest.raises(ValueError, match="外键"):
        _put(
            root,
            1,
            _changed(
                data, "CREATE TABLE t(id REFERENCES finance_batches(id));INSERT INTO t VALUES(5);"
            ),
        )
    with pytest.raises(ValueError, match="岗位"):
        _put(root, 1, _changed(data, "DELETE FROM payroll_access WHERE role='maker'"))
    assert not root.exists()


@pytest.mark.parametrize("suffix", ["-wal", "-journal", "-shm", ".notes"])
def test_no_sidecars_or_foreign_files(tmp_path: Path, data: bytes, suffix: str) -> None:
    root = tmp_path / "节点"
    image = _put(root, 0, data)
    other = Path(str(image) + suffix)
    other.write_bytes(b"keep")
    with pytest.raises(ValueError):
        current_image(root, CLUSTER)
    with pytest.raises(ValueError):
        _put(root, 1, data)
    assert other.read_bytes() == b"keep" and image.read_bytes() == data


def test_atomic_failure_and_no_fallback(tmp_path: Path, data: bytes) -> None:
    root = tmp_path / "节点"
    prior = _put(root, 0, data)
    with (
        patch.object(replica, "_publish", side_effect=OSError("发布前中断")),
        pytest.raises(OSError),
    ):
        _put(root, 1, data)
    assert current_image(root, CLUSTER) == (0, _sha(data), prior)
    assert not list(root.glob("*.tmp"))
    publish = replica._publish

    def interrupt(stage: Path, dest: Path) -> None:
        publish(stage, dest)
        raise OSError("发布后清理前中断")

    with patch.object(replica, "_publish", interrupt), pytest.raises(OSError):
        _put(root, 1, data)
    latest = current_image(root, CLUSTER)
    assert latest and latest[0] == 1 and prior.exists()
    latest[2].write_bytes(data[:-5])
    with pytest.raises(ValueError, match="SHA256"):
        current_image(root, CLUSTER)
    with pytest.raises(ValueError):
        _put(root, 2, data)
    assert prior.read_bytes() == data


def test_missing_image_and_foreign_directory(tmp_path: Path, data: bytes) -> None:
    root = tmp_path / "目录"
    _put(root, 0, data).unlink()
    with pytest.raises(ValueError, match="丢失"):
        current_image(root, CLUSTER)
    with pytest.raises(ValueError):
        _put(tmp_path, 1, data)
    assert (tmp_path / "模拟.db").read_bytes() == data


def test_conflicting_publishers(tmp_path: Path, data: bytes) -> None:
    root = tmp_path / "节点"
    start = Barrier(2, timeout=10)

    def compete(blob: bytes) -> bytes | None:
        start.wait()
        try:
            _put(root, 3, blob)
        except ValueError as exc:
            assert "冲突" in str(exc)
            return None
        return blob

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [v for v in pool.map(compete, [data, _changed(data)]) if v is not None]
    current = current_image(root, CLUSTER)
    assert len(winners) == 1 and current and current[2].read_bytes() == winners[0]


def test_target_taken_during_publish(tmp_path: Path, data: bytes) -> None:
    root = tmp_path / "节点"
    prior = _put(root, 1, data)
    publish = replica._publish

    def race(stage: Path, dest: Path) -> None:
        dest.write_bytes(b"foreign")
        publish(stage, dest)

    with patch.object(replica, "_publish", race), pytest.raises(ValueError, match="覆盖"):
        _put(root, 2, data)
    assert prior.read_bytes() == data
    assert any(p.read_bytes() == b"foreign" for p in root.glob("*.db"))
    with pytest.raises(ValueError):
        current_image(root, CLUSTER)


def test_metadata_damage(tmp_path: Path, data: bytes) -> None:
    root = tmp_path / "节点"
    image = _put(root, 2, data)
    moved = image.rename(image.with_name(image.name.replace("-2-", "-1-")))
    with pytest.raises(ValueError, match="元数据"):
        current_image(root, CLUSTER)
    assert moved.read_bytes() == data
