"""在回环测试 PostgreSQL 演练跨账套并发写入。只使用本次独占创建的随机模式。"""

import argparse
import asyncio
import base64
import json
import math
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from uuid import uuid4

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from warden_agent.finance.ha_dispatch import Data, Request
from warden_agent.finance.ha_transport import service_app
from warden_agent.finance.pg_finance import PgFinance
from warden_agent.finance.pg_schema import PgSession

PAY = Path(__file__).resolve().parents[1] / "src/warden_agent/finance/examples/payroll_ready.csv"

# 所有写者都已写入财务凭证，当前阻塞在业务回执的 INSERT。无须依赖耗时猜测事务重叠。
_IN_FLIGHT = """
    SELECT count(DISTINCT w.pid)
    FROM pg_locks w
    JOIN pg_locks v ON w.pid=v.pid AND w.database=v.database
    JOIN pg_locks a ON w.pid=a.pid AND w.database=a.database
    WHERE w.relation='finance_ha_requests'::regclass
      AND w.mode='RowExclusiveLock' AND NOT w.granted
      AND pg_backend_pid()=ANY(pg_blocking_pids(w.pid))
      AND v.relation='finance_vouchers'::regclass AND v.mode='RowExclusiveLock' AND v.granted
      AND a.locktype='advisory' AND a.granted
"""
_WAITING = """
    SELECT count(DISTINCT w.pid) FROM pg_locks w
    WHERE w.locktype='advisory' AND NOT w.granted
      AND pg_backend_pid()=ANY(pg_blocking_pids(w.pid))
"""


def _entry(job: Request, i: int) -> Request:
    key, salary = job
    number = f"v-{i}"
    csv = (
        "日期,凭证号,科目,类别,借方,贷方\n"
        f"2026-09-01,{number},银行存款,资产,{i + 1},\n"
        f"2026-09-01,{number},营业收入,收入,,{i + 1}\n"
    )
    return key, {
        "book": salary["book"],
        "operation": "import",
        "request_id": number,
        "csv": base64.b64encode(csv.encode()).decode(),
    }


async def _submit(client: httpx.AsyncClient, req: Request) -> Data:
    key, body = req
    response = await client.post(
        "/run/postgres", json=body, headers={"Authorization": "Bearer " + key.hex()}
    )
    response.raise_for_status()
    result: Data = response.json()
    if result["账套"] != body["book"]:
        raise RuntimeError("回执跨账套")
    return result


async def _observe(db: PgSession, stmt: str, expected: int) -> int:
    async with asyncio.timeout(12):
        while True:
            row = db.execute(stmt).fetchone()
            if row and row[0] == expected:
                return int(row[0])
            await asyncio.sleep(0.02)


async def _prove(pg: PgFinance, client: httpx.AsyncClient, pay: list[Request]) -> Data:
    # SHARE 只用于本次随机模式，允许查询回执，但阻止各账套在已写凭证后插入回执。
    async with asyncio.TaskGroup() as group:
        with pg.transaction([]) as db:
            db.execute("LOCK TABLE finance_ha_requests IN SHARE MODE")
            for job in pay:
                group.create_task(_submit(client, _entry(job, 0)))
            writers = await _observe(db, _IN_FLIGHT, len(pay))

    # 锁住首账套，观测同账套请求等锁，再确认其它所有账套都已提交。
    async with asyncio.TaskGroup() as group:
        with pg.transaction([pay[0][1]["book"]]) as db:
            first = group.create_task(_submit(client, pay[0]))
            waiting = await _observe(db, _WAITING, 1)
            async with asyncio.timeout(12):
                others = [group.create_task(_submit(client, job)) for job in pay[1:]]
                for other in others:
                    await other
            committed = {r[0] for r in db.execute("SELECT book FROM finance_batches")}
            if (
                first.done()
                or committed != {req[1]["book"] for req in pay[1:]}
                or db.execute(_WAITING).fetchone() != (1,)
            ):
                raise RuntimeError("跨账套提交或同账套隔离异常")
    if pg.process([pay[0]]) != [(200, first.result())] or not first.result()["新建"]:
        raise RuntimeError("工资重试回执不一致")
    return {
        "实测同时持有凭证写锁的事务": writers,
        "首账套等待事务": waiting,
        "解锁前已提交工资的其他账套": len(committed),
    }


async def _load(client: httpx.AsyncClient, pay: list[Request], rounds: int) -> Data:
    delays: list[float] = []

    async def timed(job: Request) -> Data:
        start = perf_counter()
        reply = await _submit(client, job)
        delays.append(perf_counter() - start)
        return reply

    # 每轮所有账套并行。每第四轮同一账套额外并发发送一份完全相同的请求。
    before = perf_counter()
    for i in range(1, rounds + 1):
        jobs = [_entry(job, i) for job in pay]
        repeat = i % 4 == 0
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(timed(job)) for job in jobs * (2 if repeat else 1)]
        replies = [task.result() for task in tasks]
        if any(reply["新增凭证数"] != 1 for reply in replies) or (
            repeat and replies[: len(pay)] != replies[len(pay) :]
        ):
            raise RuntimeError("并发提交回执不一致")
    elapsed = perf_counter() - before
    added = rounds * len(pay)
    return {
        "计时段请求数": len(delays),
        "计时段重复请求": len(delays) - added,
        "计时段新增凭证": added,
        "计时段秒": round(elapsed, 3),
        "每秒请求": round(len(delays) / elapsed, 1),
        "每秒新增凭证": round(added / elapsed, 1),
        "请求P95毫秒": round(sorted(delays)[math.ceil(0.95 * len(delays)) - 1] * 1000, 2),
    }


async def _run(pg: PgFinance, root: Path, books: int, rounds: int) -> Data:
    salary = base64.b64encode(PAY.read_bytes()).decode()
    jobs: list[Request] = []
    for i in range(books):
        book, keys = f"并发{i}", root / str(i)
        pg.initialize(book, keys, "甲", "乙", "丙")
        jobs.append(
            (
                (keys / "maker.key").read_bytes(),
                {
                    "book": book,
                    "operation": "submit",
                    "month": "2026-09",
                    "csv": salary,
                    "request_id": "salary",
                },
            )
        )
    app = service_app(pg, capacity=books * 2)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        locks = await _prove(pg, client, jobs)
        load = await _load(client, jobs, rounds)
        stats = (await client.get("/status")).json()["queue"]
    checks = pg.check()
    with pg.transaction([]) as db:
        summary = db.execute("""
            SELECT a.book,
                (SELECT count(*) FROM finance_batches b WHERE b.book=a.book),
                (SELECT count(*) FROM finance_vouchers v WHERE v.book=a.book),
                (SELECT count(*) FROM finance_ha_requests r WHERE r.book=a.book),
                (SELECT count(*) FROM finance_journal_audit_log l WHERE l.book=a.book)
            FROM payroll_access a WHERE role='maker'
        """).fetchall()
    expected = {(job[1]["book"], 1, rounds + 1, rounds + 2, rounds + 1) for job in jobs}
    if (
        set(summary) != expected
        or checks["账套数"] != books
        or checks["工资批次"] != books
        or checks["凭证数"] != books * (rounds + 1)
        or stats["failed"]
        or stats["rejected"]
        or stats["inflight"]
        or stats["accepted"] != load["计时段请求数"] + 2 * books
    ):
        raise RuntimeError("工资、凭证、审计、回执或队列核对失败")
    return {
        **checks,
        **locks,
        **load,
        "每账套轮数": rounds,
        "服务并发请求峰值": stats["peak"],
        "全程唯一回执": books * (rounds + 2),
    }


def exercise(books: int = 8, rounds: int = 12) -> Data:
    if not 4 <= books <= 8 or rounds < 4:
        raise ValueError("演练需要 4 至 8 账套，每账套至少 4 轮")
    dsn = os.environ.get("WARDEN_FINANCE_TEST_DSN", "")
    fields = conninfo_to_dict(dsn)
    if (
        fields.get("host") not in {"127.0.0.1", "::1"}
        or fields.get("hostaddr") not in {None, "127.0.0.1", "::1"}
        or "service" in fields
    ):
        raise ValueError("请在 WARDEN_FINANCE_TEST_DSN 中明确指定本机回环测试实例")
    schema = "warden_pg_drill_" + uuid4().hex
    name = sql.Identifier(schema)
    with (
        TemporaryDirectory(prefix="warden-pg-drill-") as root,
        psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn,
    ):
        if conn.execute("SELECT inet_server_addr()::text").fetchone() not in (
            ("127.0.0.1/32",),
            ("::1/128",),
        ):
            raise RuntimeError("仅允许本机回环测试实例")
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        try:
            return asyncio.run(_run(PgFinance(dsn, schema), Path(root), books, rounds))
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--books", type=int, default=8)
    parser.add_argument("--rounds", type=int, default=12)
    args = parser.parse_args()
    print(json.dumps(exercise(args.books, args.rounds), ensure_ascii=False))
