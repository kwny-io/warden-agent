"""只使用临时目录和模拟数据验证导出任务。"""

import hashlib
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from warden_agent.finance.delivery import deliver, enqueue, init_delivery, pending, verify_delivery

WHO = ("甲", "小王", "reviewer")
DATA = b"\x00report\n\xff"


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute("BEGIN IMMEDIATE")
        init_delivery(conn)
        yield conn


def _queued(db: sqlite3.Connection, path: Path) -> int:
    job = enqueue(db, *WHO, path, DATA, batch=3)
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    return job


def test_business_rollback_and_metadata(db: sqlite3.Connection, tmp_path: Path) -> None:
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    path = tmp_path / "工资.json"
    job = enqueue(db, *WHO, path, DATA, batch=7)
    assert pending(db, *WHO) == [
        {
            "id": job,
            "batch": 7,
            "target": str(path.resolve()),
            "digest": hashlib.sha256(DATA).hexdigest(),
        }
    ]
    assert db.in_transaction and not path.exists()
    db.rollback()
    assert not pending(db, *WHO) and not path.exists()


def test_publish_then_uncommitted_close_and_retry(tmp_path: Path) -> None:
    path, ledger = tmp_path / "文件", tmp_path / "模拟.db"
    with closing(sqlite3.connect(ledger)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        init_delivery(conn)
        job = _queued(conn, path)
        result = deliver(conn, *WHO, job)
        assert path.read_bytes() == DATA and conn.in_transaction
        assert not pending(conn, *WHO)
        assert conn.execute("SELECT data FROM finance_delivery").fetchone() == (None,)
        before = path.stat()
        # 在交付事务提交前断开连接，SQLite 将回滚完成标记。
    with closing(sqlite3.connect(ledger)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        verify_delivery(conn)
        assert pending(conn, *WHO) == [result]
        assert deliver(conn, *WHO, job) == result
        conn.commit()
        assert path.read_bytes() == DATA and os.path.samestat(before, path.stat())
        assert path.stat().st_mtime_ns == before.st_mtime_ns
        assert not pending(conn, *WHO)
        verify_delivery(conn)
        conn.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="已完成"):
            deliver(conn, *WHO, job, target=tmp_path / "重复")


@pytest.mark.parametrize(
    "other", [("乙", "小王", "reviewer"), ("甲", "他人", "reviewer"), ("甲", "小王", "maker")]
)
def test_identity(db: sqlite3.Connection, tmp_path: Path, other: tuple[str, str, str]) -> None:
    path = tmp_path / "报告"
    job = _queued(db, path)
    assert pending(db, *other) == []
    with pytest.raises(PermissionError):
        deliver(db, *other, job)
    assert not path.exists()


@pytest.mark.parametrize("other", [DATA[:3], b"x" * len(DATA), b""])
def test_conflict_then_redirect(db: sqlite3.Connection, tmp_path: Path, other: bytes) -> None:
    path = tmp_path / "旧地址"
    job = _queued(db, path)
    path.write_bytes(other)
    with pytest.raises(FileExistsError):
        deliver(db, *WHO, job)
    assert path.read_bytes() == other and len(pending(db, *WHO)) == 1
    new = tmp_path / "新地址"
    result = deliver(db, *WHO, job, target=new)
    assert new.read_bytes() == DATA and result["target"] == str(new.resolve())
    assert path.read_bytes() == other
    verify_delivery(db)


def test_symlink_never_accepted(db: sqlite3.Connection, tmp_path: Path) -> None:
    path = tmp_path / "目标"
    job = _queued(db, path)
    foreign = tmp_path / "其他"
    foreign.write_bytes(DATA)
    try:
        path.symlink_to(foreign)
    except OSError:
        pytest.skip("当前环境无创建符号链接权限")
    with pytest.raises(FileExistsError):
        deliver(db, *WHO, job)
    foreign.unlink()
    with pytest.raises(FileExistsError):
        deliver(db, *WHO, job)
    assert path.is_symlink() and pending(db, *WHO)


@pytest.mark.parametrize("field", ["data", "digest", "target", "batch", "done", "seal"])
def test_corruption_blocks_delivery(db: sqlite3.Connection, tmp_path: Path, field: str) -> None:
    dest = tmp_path / "文件"
    job = _queued(db, dest)
    db.execute(f"UPDATE finance_delivery SET {field}=?", (1 if field == "done" else b"bad",))
    with pytest.raises(ValueError):
        verify_delivery(db)
    with pytest.raises(ValueError):
        deliver(db, *WHO, job)
    assert not dest.exists()


def test_fsync_failure_is_recoverable(db: sqlite3.Connection, tmp_path: Path) -> None:
    dest = tmp_path / "目标"
    other = tmp_path / ".warden-other.tmp"
    other.write_bytes(b"other")
    job = _queued(db, dest)
    with patch("os.fsync", side_effect=OSError("模拟故障")), pytest.raises(OSError):
        deliver(db, *WHO, job)
    db.rollback()
    assert list(tmp_path.iterdir()) == [other]
    db.execute("BEGIN IMMEDIATE")
    deliver(db, *WHO, job)
    assert dest.read_bytes() == DATA and other.read_bytes() == b"other"


def test_concurrent_occupant(db: sqlite3.Connection, tmp_path: Path) -> None:
    dest = tmp_path / "文件"
    job = _queued(db, dest)
    publish = os.rename if os.name == "nt" else os.link

    def race(source: Path, target: Path) -> None:
        target.write_bytes(b"other")
        publish(source, target)

    with patch("os.rename" if os.name == "nt" else "os.link", race), pytest.raises(FileExistsError):
        deliver(db, *WHO, job)
    assert dest.read_bytes() == b"other"
    assert len(pending(db, *WHO)) == 1 and list(tmp_path.iterdir()) == [dest]


@pytest.mark.parametrize("mode", [stat.S_IFREG, stat.S_IFLNK])
def test_reject_mock_link_or_reparse_point(
    db: sqlite3.Connection, tmp_path: Path, mode: int
) -> None:
    path = tmp_path / "文件"
    job = _queued(db, path)
    attrs = stat.FILE_ATTRIBUTE_REPARSE_POINT if mode == stat.S_IFREG else 0
    info = SimpleNamespace(st_mode=mode, st_file_attributes=attrs)
    with patch.object(Path, "lstat", return_value=info), pytest.raises(FileExistsError):
        deliver(db, *WHO, job)
    assert not path.exists() and pending(db, *WHO)


def test_verify_and_redirect_never_touch_old_host(db: sqlite3.Connection, tmp_path: Path) -> None:
    old_dir = tmp_path / "旧目录"
    old_dir.mkdir()
    old = old_dir / "原文件"
    job = _queued(db, old)
    old_dir.rmdir()
    verify_delivery(db)
    assert pending(db, *WHO)[0]["id"] == job
    new = tmp_path / "新文件"
    deliver(db, *WHO, job, target=new)
    assert new.read_bytes() == DATA and not old_dir.exists()
