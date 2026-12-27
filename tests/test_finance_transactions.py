import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from time import monotonic
from unittest.mock import patch

import pytest

from warden_agent.finance import transactions as tx


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    path = tmp_path / "财务 账套#100%2F.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY)")
    return path


@pytest.fixture(params=["delete", "wal"])
def book(ledger: Path, request: pytest.FixtureRequest) -> Path:
    if request.param == "wal":
        assert tx.enable_wal(ledger) == "wal"
    return ledger


def _ids(path: Path) -> list[int]:
    with closing(sqlite3.connect(path)) as db:
        return [r[0] for r in db.execute("SELECT id FROM entries ORDER BY id")]


def test_existing_only(tmp_path: Path) -> None:
    path = tmp_path / "不存在.db"
    with pytest.raises(sqlite3.OperationalError), tx.transaction(path):
        pytest.fail("不应进入业务体")
    with pytest.raises(sqlite3.OperationalError):
        tx.enable_wal(path)
    assert not path.exists()


def test_empty_existing_and_path(tmp_path: Path) -> None:
    path = tmp_path / "新账套#%23.db"
    path.touch()
    with tx.transaction(path, wait_seconds=0) as db:
        assert db.in_transaction
        assert db.execute("PRAGMA synchronous").fetchone()[0] >= 2
        db.execute("CREATE TABLE entries (id INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO entries VALUES (1)")
    assert _ids(path) == [1]
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")


def test_explicit_wal(ledger: Path) -> None:
    with tx.transaction(ledger) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    assert tx.enable_wal(ledger) == tx.enable_wal(ledger) == "wal"
    with tx.transaction(ledger) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA synchronous").fetchone()[0] >= 2
        db.execute("INSERT INTO entries VALUES (42)")
    assert _ids(ledger) == [42]


@pytest.mark.parametrize("bad", [-1, True, float("nan"), float("inf"), "2", None])
def test_wait_validation(ledger: Path, bad: float) -> None:
    with pytest.raises(ValueError), tx.transaction(ledger, wait_seconds=bad):
        pytest.fail("无效参数不应进入业务体")
    with pytest.raises(ValueError):
        tx.enable_wal(ledger, wait_seconds=bad)


@pytest.mark.parametrize("mode", ["off", "memory"])
def test_unsafe(ledger: Path, mode: str) -> None:
    with closing(sqlite3.connect(ledger)) as conn:
        assert conn.execute(f"PRAGMA journal_mode={mode}").fetchone() == (mode,)
        with (
            patch.object(sqlite3, "connect", return_value=conn),
            pytest.raises(sqlite3.OperationalError, match="日志模式"),
            tx.transaction(ledger),
        ):
            pytest.fail("不应写入不安全的账库")


@pytest.mark.parametrize(("initial", "expected"), [(0, 2), (1, 2), (2, 2), (3, 3)])
def test_sync(ledger: Path, initial: int, expected: int) -> None:
    with closing(sqlite3.connect(ledger)) as conn:
        conn.execute(f"PRAGMA synchronous={initial}")
        with patch.object(sqlite3, "connect", return_value=conn), tx.transaction(ledger) as db:
            assert db.execute("PRAGMA synchronous").fetchone() == (expected,)


def test_writer_timeout(book: Path) -> None:
    with tx.transaction(book):
        started = monotonic()
        with pytest.raises(tx.BusyError) as err, tx.transaction(book, wait_seconds=0.04):
            pytest.fail("争锁失败不应进入业务体")
        assert 0.03 <= monotonic() - started < 3
        assert isinstance(err.value.__cause__, sqlite3.OperationalError)
    with tx.transaction(book, wait_seconds=0) as db:
        db.execute("INSERT INTO entries VALUES (1)")
    assert _ids(book) == [1]


def test_writer_release(book: Path) -> None:
    with closing(sqlite3.connect(book)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        with (
            patch.object(tx, "sleep", side_effect=lambda _: holder.rollback()) as pause,
            tx.transaction(book, wait_seconds=1) as db,
        ):
            db.execute("INSERT INTO entries VALUES (2)")
        pause.assert_called_once()
    assert _ids(book) == [2]


def test_wal_busy(ledger: Path) -> None:
    with tx.transaction(ledger), pytest.raises(tx.BusyError):
        tx.enable_wal(ledger, wait_seconds=0)
    assert tx.enable_wal(ledger) == "wal"


def test_commit_timeout_rolls_back(ledger: Path) -> None:
    calls = 0
    with closing(sqlite3.connect(ledger)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM entries").fetchall()
        with pytest.raises(tx.BusyError), tx.transaction(ledger, wait_seconds=0.02) as db:
            calls += 1
            db.execute("INSERT INTO entries VALUES (3)")
    assert calls == 1
    assert _ids(ledger) == []


def test_commit_release_no_replay(ledger: Path) -> None:
    calls = 0
    with closing(sqlite3.connect(ledger)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM entries").fetchall()
        with (
            patch.object(tx, "sleep", side_effect=lambda _: reader.rollback()) as pause,
            tx.transaction(ledger, wait_seconds=1) as db,
        ):
            calls += 1
            db.execute("INSERT INTO entries VALUES (3)")
        pause.assert_called_once()
    assert calls == 1
    assert _ids(ledger) == [3]


def test_business_failure(book: Path) -> None:
    with pytest.raises(KeyboardInterrupt), tx.transaction(book) as db:
        db.execute("INSERT INTO entries VALUES (1)")
        raise KeyboardInterrupt
    assert _ids(book) == []


def test_nonlock_failure(book: Path) -> None:
    with patch.object(tx, "sleep") as pause:
        with pytest.raises(sqlite3.OperationalError) as err, tx.transaction(book) as db:
            db.execute("INSERT INTO entries VALUES (1)")
            db.execute("SELECT * FROM missing_table")
        pause.assert_not_called()
    assert not isinstance(err.value, tx.BusyError)
    assert _ids(book) == []


def test_commit_error(ledger: Path) -> None:
    events = []

    class Broken(sqlite3.Connection):
        def commit(self) -> None:
            events.append("commit")
            raise sqlite3.OperationalError("模拟提交失败")

        def rollback(self) -> None:
            events.append("rollback")
            super().rollback()

    conn = sqlite3.connect(ledger, factory=Broken)
    with (
        patch.object(sqlite3, "connect", return_value=conn),
        pytest.raises(sqlite3.OperationalError, match="模拟提交失败"),
        tx.transaction(ledger) as db,
    ):
        db.execute("INSERT INTO entries VALUES (4)")
    assert events == ["commit", "rollback"]
    assert _ids(ledger) == []


def test_concurrent_writers(book: Path) -> None:
    ready = Barrier(6, timeout=10)

    def worker(worker_id: int) -> None:
        ready.wait()
        for i in range(5):
            with tx.transaction(book, wait_seconds=5) as db:
                db.execute("INSERT INTO entries VALUES (?)", (worker_id * 5 + i,))

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(worker, range(6)))
    assert _ids(book) == list(range(30))


def test_business_busy_no_retry(book: Path) -> None:
    calls = 0
    with (
        closing(sqlite3.connect(book, timeout=0)) as other,
        patch.object(tx, "sleep") as pause,
        pytest.raises(tx.BusyError, match="已回滚"),
        tx.transaction(book) as db,
    ):
        calls += 1
        db.execute("INSERT INTO entries VALUES (1)")
        other.execute("BEGIN IMMEDIATE")
    assert calls == 1
    pause.assert_not_called()
    assert _ids(book) == []


def test_wal_rejects_network_path() -> None:
    with patch.object(sqlite3, "connect") as connect, pytest.raises(ValueError, match="本机"):
        tx.enable_wal(Path("//example.invalid/share/ledger.db"))
    connect.assert_not_called()


def test_exclusive_timeout(ledger: Path) -> None:
    with closing(sqlite3.connect(ledger)) as owner:
        owner.execute("BEGIN EXCLUSIVE")
        with pytest.raises(tx.BusyError), tx.transaction(ledger, wait_seconds=0):
            pytest.fail("独占锁下不应进入业务体")


def test_unexpected_rollback(ledger: Path) -> None:
    with pytest.raises(sqlite3.OperationalError, match="提前结束"), tx.transaction(ledger) as db:
        db.execute("INSERT INTO entries VALUES (5)")
        db.rollback()
    assert _ids(ledger) == []
