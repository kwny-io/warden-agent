"""每个 PostgreSQL 请求获得独立事务，账套间不经过 SQLite 写队列。"""

from threading import BoundedSemaphore, Lock

from warden_agent.finance.group_commit import OverloadedError
from warden_agent.finance.ha_dispatch import Reply, Request
from warden_agent.finance.pg_finance import PgFinance


class ParallelWriter:
    def __init__(self, pg: PgFinance, capacity: int):
        if not 1 <= capacity <= 128:
            raise ValueError("PG 并发连接限制为 1 至 128")
        self._slots = BoundedSemaphore(capacity)
        self._pg = pg
        self._lock = Lock()
        self._stats = {"accepted": 0, "inflight": 0, "peak": 0, "failed": 0, "rejected": 0}

    def stats(self) -> dict[str, int]:
        with self._lock:
            return self._stats.copy()

    def submit(self, job: Request) -> Reply:
        import psycopg

        if not self._slots.acquire(blocking=False):
            with self._lock:
                self._stats["rejected"] += 1
            raise OverloadedError("数据库连接已满")
        try:
            with self._lock:
                self._stats["accepted"] += 1
                self._stats["inflight"] += 1
                self._stats["peak"] = max(self._stats["inflight"], self._stats["peak"])
            return self._pg.process([job])[0]
        except psycopg.Error:
            with self._lock:
                self._stats["failed"] += 1
            raise RuntimeError("数据库操作未确认") from None
        finally:
            with self._lock:
                self._stats["inflight"] -= 1
            self._slots.release()
