import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event, get_ident
from time import monotonic, sleep
from typing import Any

import pytest

from warden_agent.finance import group_commit as gc
from warden_agent.finance.transactions import transaction


def _until(ready: Callable[[], bool]) -> None:
    deadline = monotonic() + 5
    while not ready():
        if monotonic() >= deadline:
            pytest.fail("等待队列状态超时")
        sleep(0.001)


def _echo(items: list[int]) -> list[int]:
    return items


@pytest.mark.parametrize(
    "settings",
    [
        {"capacity": 0},
        {"capacity": True},
        {"batch_size": 0},
        {"batch_size": 1.5},
        {"window_ms": -1},
        {"window_ms": False},
        {"window_ms": 10**40},
    ],
)
def test_config(settings: dict[str, Any]) -> None:
    with pytest.raises(ValueError), gc.GroupCommit(_echo, **settings):
        pytest.fail("无效配置不能启动写入线程")


def test_fifo_and_routing() -> None:
    calls: list[list[int]] = []
    writers: set[int] = set()

    def process(values: list[int]) -> list[str]:
        writers.add(get_ident())
        calls.append(values)
        return [f"结果{x}" for x in values]

    with (
        ThreadPoolExecutor(max_workers=12) as pool,
        gc.GroupCommit(process, batch_size=4, window_ms=30000) as q,
    ):
        replies = []
        for i in range(12):
            replies.append(pool.submit(q.submit, i))
            _until(lambda: q.stats()["accepted"] == len(replies))
        assert [f.result(timeout=5) for f in replies] == [f"结果{i}" for i in range(12)]
        assert calls == [list(range(i, i + 4)) for i in (0, 4, 8)]
        assert len(writers) == 1 and get_ident() not in writers
        stats = q.stats()
        assert stats["batches"] == 3 and stats["largest"] == 4
        assert stats["succeeded"] == stats["accepted"] == 12
        stats["accepted"] = -1
        assert q.stats()["accepted"] == 12


def test_full_and_close_race() -> None:
    start, release = Event(), Event()
    calls: list[int] = []

    def process(values: list[int]) -> list[int]:
        calls.extend(values)
        start.set()
        assert release.wait(8)
        return values

    with (
        ThreadPoolExecutor(max_workers=5) as pool,
        gc.GroupCommit(process, capacity=2, batch_size=1) as q,
    ):
        try:
            active = pool.submit(q.submit, 1)
            assert start.wait(5)
            second = pool.submit(q.submit, 2)
            _until(lambda: q.stats()["queued"] == 1)
            third = pool.submit(q.submit, 3)
            _until(lambda: q.stats()["queued"] == 2)
            assert q.stats()["inflight"] == 1
            with pytest.raises(gc.OverloadedError):
                q.submit(4)
            closing_calls = [pool.submit(q.close) for _ in range(2)]
            _until(lambda: q.stats()["closed"] == 1)
            assert all(not f.done() for f in (active, second, third))
            assert all(not f.done() for f in closing_calls)
            with pytest.raises(RuntimeError, match="关闭"):
                q.submit(5)
        finally:
            release.set()
        for pending in closing_calls:
            pending.result(timeout=5)
        assert [r.result(timeout=5) for r in (active, second, third)] == [1, 2, 3]
        assert calls == [1, 2, 3]
        assert q.stats()["rejected"] == 2
        assert q.stats()["queued"] == q.stats()["inflight"] == 0
    q.close()
    with pytest.raises(RuntimeError, match="关闭"):
        q.submit(6)


def test_close_flushes_partial_batch() -> None:
    with (
        ThreadPoolExecutor(max_workers=2) as pool,
        gc.GroupCommit(_echo, batch_size=8, window_ms=30000) as q,
    ):
        reply = pool.submit(q.submit, 7)
        _until(lambda: q.stats()["accepted"] == 1)
        pool.submit(q.close).result(timeout=5)
        assert reply.result(timeout=5) == 7
        assert q.stats()["largest"] == 1


@pytest.mark.parametrize("case", ["error", "exit", "short", "long", "wrong_type"])
def test_group_failure(case: str) -> None:
    calls: list[list[int]] = []

    def process(items: list[int]) -> Any:
        calls.append(items)
        if len(calls) > 1:
            return items
        if case == "error":
            raise ValueError("回调失败")
        if case == "exit":
            raise SystemExit("模拟写线程中断")
        if case == "wrong_type":
            return tuple(items)
        return items[:-1] if case == "short" else [*items, 0]

    with (
        ThreadPoolExecutor(max_workers=3) as pool,
        gc.GroupCommit[int, int](process, batch_size=3, window_ms=30000) as q,
    ):
        first = [pool.submit(q.submit, i) for i in range(3)]
        errors = [f.exception(timeout=5) for f in first]
        kind = {"error": ValueError, "exit": SystemExit}.get(case, RuntimeError)
        assert all(isinstance(e, kind) for e in errors)
        assert len({id(e) for e in errors}) == 3
        following = [pool.submit(q.submit, i) for i in range(3, 6)]
        assert [f.result(timeout=5) for f in following] == [3, 4, 5]
        assert [sorted(c) for c in calls] == [[0, 1, 2], [3, 4, 5]]
        assert q.stats()["failed"] == q.stats()["succeeded"] == 3


def test_reentry() -> None:
    def process(items: list[int]) -> list[int]:
        with pytest.raises(RuntimeError, match="重入"):
            q.submit(99)
        with pytest.raises(RuntimeError, match="关闭"):
            q.close()
        return items

    with gc.GroupCommit(process, window_ms=0) as q:
        assert q.submit(42) == 42
        assert q.stats()["rejected"] == 1


def test_single_request_timeout_and_context_exception() -> None:
    with pytest.raises(ValueError, match="业务错误"), gc.GroupCommit(_echo) as q:
        assert q.submit(1) == 1
        raise ValueError("业务错误")
    assert q.stats()["closed"] == 1
    with pytest.raises(RuntimeError, match="关闭"), q:
        pytest.fail("已关闭队列不能重新进入")


def test_sqlite_atomic_group(tmp_path: Path) -> None:
    path = tmp_path / "模拟账套.sqlite"
    path.touch()
    with transaction(path) as db:
        db.execute("CREATE TABLE entry (id INTEGER PRIMARY KEY)")

    def write(items: list[int]) -> list[int]:
        with transaction(path) as db:
            db.executemany("INSERT INTO entry VALUES (?)", [(i,) for i in items])
        return items

    def ids() -> list[int]:
        with closing(sqlite3.connect(path)) as reader:
            return [r[0] for r in reader.execute("SELECT id FROM entry ORDER BY id")]

    with (
        ThreadPoolExecutor(max_workers=2) as pool,
        gc.GroupCommit(write, batch_size=2, window_ms=30000) as q,
    ):
        failed = [pool.submit(q.submit, 7) for _ in range(2)]
        for f in failed:
            with pytest.raises(sqlite3.IntegrityError):
                f.result(timeout=5)
        assert ids() == []
        ok = [pool.submit(q.submit, i) for i in (8, 9)]
        assert ok[0].result(timeout=5) == 8
        assert ids() == [8, 9]
        assert ok[1].result(timeout=5) == 9
        assert q.stats()["batches"] == 2
