"""本机账库写事务。事务边界由本模块管理，调用方不得自行提交或执行 executescript。"""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from sys import float_info
from time import monotonic, sleep


class BusyError(sqlite3.OperationalError):
    """未能取得账库锁，调用方可以稍后重试。"""


def _locked(exc: sqlite3.OperationalError) -> bool:
    # 扩展错误码的低八位是主错误码，不从报错文本猜测争锁。
    code = getattr(exc, "sqlite_errorcode", 0)
    return (code & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


class _Wait:
    def __init__(self, seconds: float) -> None:
        if type(seconds) not in (int, float) or not 0 <= seconds <= float_info.max:
            raise ValueError("锁等待秒数必须是非负有限数字")
        self.remaining = float(seconds)

    def run[T](self, operation: Callable[[], T]) -> T:
        """准备、加锁和提交共用预算，业务体耗时不消耗等待预算。"""
        deadline = monotonic() + self.remaining
        delay = 0.002
        try:
            while True:
                try:
                    return operation()
                except sqlite3.OperationalError as exc:
                    if not _locked(exc):
                        raise
                    left = deadline - monotonic()
                    if left <= 0:
                        raise BusyError("账库锁等待超时，请稍后重试") from exc
                    sleep(min(delay, left))
                    delay = min(delay * 2, 0.025)
        finally:
            self.remaining = max(0.0, deadline - monotonic())


def _protect(db: sqlite3.Connection) -> None:
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='finance_ha_meta'").fetchone():
        raise sqlite3.OperationalError("集群镜像不能直接操作，请通过 finance-ha 访问")
    mode = db.execute("PRAGMA main.journal_mode").fetchone()[0]
    if mode not in ("delete", "truncate", "persist", "wal"):
        raise sqlite3.OperationalError("账库日志模式不安全，拒绝写入")
    if db.execute("PRAGMA main.synchronous").fetchone()[0] < 2:
        db.execute("PRAGMA main.synchronous=FULL")
    if db.execute("PRAGMA main.synchronous").fetchone()[0] < 2:
        raise sqlite3.OperationalError("账库同步级别未达到 FULL，拒绝写入")


@contextmanager
def _connection(path: Path, wait: _Wait) -> Iterator[sqlite3.Connection]:
    uri = path.resolve().as_uri() + "?mode=rw"
    # 禁用 SQLite 内层的默认等待，避免叠加超时。仅打开已有文件。
    db = wait.run(lambda: sqlite3.connect(uri, uri=True, timeout=0.0, isolation_level=None))
    with closing(db):
        wait.run(lambda: _protect(db))
        yield db


@contextmanager
def transaction(path: Path, *, wait_seconds: float = 10.0) -> Iterator[sqlite3.Connection]:
    """单次执行业务体。提交争锁时只重试同一个未完成的提交。"""
    wait = _Wait(wait_seconds)
    with _connection(path, wait) as db:
        try:
            wait.run(lambda: db.execute("BEGIN IMMEDIATE"))
            yield db
            if not db.in_transaction:
                raise sqlite3.OperationalError("账库事务已提前结束，请核实操作结果")
            wait.run(db.commit)
        except BaseException as exc:
            if db.in_transaction:
                db.rollback()
            if isinstance(exc, sqlite3.OperationalError) and _locked(exc):
                raise BusyError("账库操作遇到锁冲突，事务已回滚，请稍后重试") from exc
            raise


def enable_wal(path: Path, *, wait_seconds: float = 10.0) -> str:
    """仅由本机管理员在维护窗口显式调用，普通业务不会自动切换日志模式。"""
    if str(path).startswith(("//", "\\\\")):
        raise ValueError("仅允许在本机账库启用 WAL")
    wait = _Wait(wait_seconds)
    with _connection(path, wait) as db:
        mode = wait.run(lambda: db.execute("PRAGMA main.journal_mode=WAL").fetchone()[0])
        if mode != "wal":
            raise sqlite3.OperationalError("未能启用 WAL，请核实本机账库和维护窗口")
        wait.run(lambda: _protect(db))
        return "wal"
