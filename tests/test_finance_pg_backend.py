"""使用独立临时 PostgreSQL 模式验证生产调度入口，不回退连接到默认数据库。"""

from __future__ import annotations

import base64
import os
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from time import monotonic, sleep
from typing import Any, cast
from uuid import uuid4

import pytest

from warden_agent.finance import delivery, ha_dispatch, risk_store
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.pg_finance import PgFinance
from warden_agent.finance.workflow import authenticate

EXAMPLES = Path(__file__).parents[1] / "src/warden_agent/finance/examples"
MONTH = "2026-09"


@pytest.fixture
def pg() -> Iterator[PgFinance]:
    dsn = os.environ.get("WARDEN_FINANCE_TEST_DSN")
    if not dsn:
        pytest.skip("未配置专用 WARDEN_FINANCE_TEST_DSN")
    pytest.importorskip("psycopg")
    import psycopg
    from psycopg import sql

    schema = "warden_test_fin_" + uuid4().hex
    name = sql.Identifier(schema)
    with psycopg.connect(dsn) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(name))
    try:
        yield PgFinance(dsn, schema)
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))


def _init(pg: PgFinance, directory: Path, book: str = "甲") -> bytes:
    pg.initialize(book, directory, "制单", "复核", "审计")
    return (directory / "maker.key").read_bytes()


def _request(token: bytes, number: str, book: str = "甲", amount: int = 1) -> ha_dispatch.Request:
    csv = (
        "日期,凭证号,科目,类别,借方,贷方\n"
        f"{MONTH}-01,{number},银行存款,资产,{amount},\n"
        f"{MONTH}-01,{number},营业收入,收入,,{amount}\n"
    )
    return token, {
        "operation": "import",
        "book": book,
        "request_id": number,
        "csv": base64.b64encode(csv.encode()).decode(),
    }


@pytest.mark.parametrize("name", ["", "public", "pg_catalog", "a;b", "a.b", "abc" * 22])
def test_schema_rejected(name: str) -> None:
    with pytest.raises(ValueError, match="模式名"):
        PgFinance("dbname=unused", name)


def test_schema_and_identity(pg: PgFinance, tmp_path: Path) -> None:
    pg.prepare_schema()
    pg.prepare_schema()
    token = _init(pg, tmp_path / "one")
    assert len(token) == 32
    with pytest.raises(ValueError, match="重新初始化"):
        _init(pg, tmp_path / "two")
    assert not (tmp_path / "two").exists()
    with pytest.raises(FileExistsError):
        _init(pg, tmp_path / "one", "乙")
    assert pg.check()["账套数"] == 1
    with pg.transaction(["甲"]) as db:
        assert db.in_transaction
        row = db.execute(
            """SELECT column_name,data_type,is_generated FROM information_schema.columns
               WHERE table_schema=current_schema() AND table_name='finance_vouchers'"""
        ).fetchall()
        assert ("id", "bigint", "NEVER") in row
        assert ("month", "text", "ALWAYS") in row
        assert db.execute("SELECT current_schema()").fetchone() == (pg.schema,)


def test_batch_savepoints_and_idempotency(pg: PgFinance, tmp_path: Path) -> None:
    token = _init(pg, tmp_path / "keys")
    first = _request(token, "a")
    replies = pg.process(
        [
            first,
            _request(b"x" * 32, "b"),
            _request(token, "a", amount=2),
            _request(token, "b"),
            first,
        ]
    )
    assert [status for status, _ in replies] == [200, 403, 400, 200, 200]
    assert replies[0] == replies[4]
    assert pg.process([first])[0] == replies[0]
    assert pg.check()["凭证数"] == 2
    with pg.transaction(["甲"]) as db:
        assert db.execute("SELECT count(*) FROM finance_ha_requests").fetchone() == (2,)
        assert db.execute("SELECT count(*) FROM finance_journal_audit_log").fetchone() == (2,)


def test_book_lock_parallelism(pg: PgFinance, tmp_path: Path) -> None:
    first = _request(_init(pg, tmp_path / "a"), "one")
    second = _request(_init(pg, tmp_path / "b", "乙"), "one", "乙")
    with ThreadPoolExecutor(max_workers=2) as pool:
        with pg.transaction(["甲"]) as db:
            original, changed = ha_dispatch.apply_batch(cast(sqlite3.Connection, db), [first])
            assert changed and original[0][0] == 200
            duplicate = pool.submit(pg.process, [first])
            other = pool.submit(pg.process, [second])
            assert other.result(timeout=10)[0][0] == 200
            # 确认同账套的重复请求确实在服务器上等待本连接持有的事务锁。
            deadline = monotonic() + 5
            while not db.execute(
                """SELECT 1 FROM pg_locks h JOIN pg_locks w
                   USING (locktype,database,classid,objid,objsubid)
                   WHERE h.pid=pg_backend_pid() AND h.locktype='advisory'
                   AND h.granted AND NOT w.granted"""
            ).fetchone():
                if monotonic() > deadline or duplicate.done():
                    pytest.fail("同账套请求未等待事务锁")
                sleep(0.01)
            assert not duplicate.done()
        assert duplicate.result(timeout=10) == original
    assert pg.check()["凭证数"] == 2
    assert pg.process([(first[0], second[1])])[0][0] == 403


def test_concurrent_same_request(pg: PgFinance, tmp_path: Path) -> None:
    req = _request(_init(pg, tmp_path / "keys"), "shared")
    gate = Barrier(6, timeout=10)

    def submit() -> ha_dispatch.Reply:
        gate.wait()
        return pg.process([req])[0]

    with ThreadPoolExecutor(max_workers=6) as pool:
        tasks = [pool.submit(submit) for _ in range(6)]
        replies = [task.result(timeout=20) for task in tasks]
    assert replies[0][0] == 200
    assert all(reply == replies[0] for reply in replies)
    assert pg.check()["凭证数"] == 1
    with pg.transaction(["甲"]) as db:
        assert db.execute("SELECT count(*) FROM finance_ha_requests").fetchone() == (1,)
        assert db.execute("SELECT count(*) FROM finance_journal_audit_log").fetchone() == (1,)


def test_rollback_and_corruption(pg: PgFinance, tmp_path: Path) -> None:
    request = _request(_init(pg, tmp_path / "k"), "v")
    with pytest.raises(ValueError, match="模拟失败"), pg.transaction(["甲"]) as db:
        replies, changed = ha_dispatch.apply_batch(cast(sqlite3.Connection, db), [request])
        assert changed and replies[0][0] == 200
        raise ValueError("模拟失败")
    assert pg.check()["凭证数"] == 0
    assert pg.process([request])[0][0] == 200
    with pg.transaction(["甲"]) as db:
        db.execute("UPDATE finance_journal_audit_log SET actor=? WHERE book=?", ("错", "甲"))
    with pytest.raises(ValueError, match="审计链"):
        pg.check()


def test_concurrent_initialization(pg: PgFinance, tmp_path: Path) -> None:
    gate = Barrier(4, timeout=10)

    def initialize(i: int) -> None:
        gate.wait()
        _init(pg, tmp_path / str(i), f"账套{i}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = [pool.submit(initialize, i) for i in range(4)]
        for job in jobs:
            job.result(timeout=30)
    assert pg.check()["账套数"] == 4


def test_database_conflict_rolls_back_only_one_request(pg: PgFinance, tmp_path: Path) -> None:
    token = _init(pg, tmp_path / "keys")
    lines: list[ha_dispatch.Data] = [
        {"account": "银行存款", "kind": "资产", "debit": 100, "credit": 0},
        {"account": "营业收入", "kind": "收入", "debit": 0, "credit": 100},
    ]
    with pg.transaction(["甲"]) as db:
        desk = authenticate(cast(sqlite3.Connection, db), "甲", token)
        Journal(desk)._post(MONTH, [(MONTH + "-01", "a", lines, "erp:demo:a")])
    # 手工凭证与此前 ERP 凭证的来源不同，编号相同，实际触发 PG 唯一约束。
    replies = pg.process([_request(token, "a"), _request(token, "b")])
    assert [status for status, _ in replies] == [400, 200]
    assert "凭证号" in replies[0][1]["error"]
    assert pg.check()["凭证数"] == 2
    with pg.transaction(["甲"]) as db:
        assert db.execute("SELECT id FROM finance_ha_requests").fetchall() == [("b",)]
        db.execute("UPDATE finance_ha_requests SET result='[]' WHERE book=?", ("甲",))
    with pytest.raises(ValueError, match="回执结果"):
        pg.check()


def test_payroll_to_close(pg: PgFinance, tmp_path: Path) -> None:
    keys = tmp_path / "keys"
    maker = _init(pg, keys)
    reviewer = (keys / "reviewer.key").read_bytes()
    auditor = (keys / "auditor.key").read_bytes()

    def request(token: bytes, action: str, **fields: Any) -> ha_dispatch.Data:
        req = {"operation": action, "request_id": action, "book": "甲", **fields}
        status, result = pg.process([(token, req)])[0]
        assert status == 200, result
        return result

    def encoded(name: str) -> str:
        return base64.b64encode((EXAMPLES / name).read_bytes()).decode()

    item = request(maker, "submit", csv=encoded("payroll_ready.csv"), month=MONTH)
    key = item["批次"]
    request(reviewer, "approve", batch=key)
    request(reviewer, "reconcile", batch=key, csv=encoded("payroll_receipts.csv"))
    request(maker, "post-payroll", batch=key, date=MONTH + "-30")
    report = request(auditor, "report", month=MONTH)
    assert report["凭证数"] == 2
    digest = request(maker, "request-close", month=MONTH)["凭证集摘要"]
    assert request(reviewer, "close", month=MONTH, digest=digest)["月结状态"] == "closed"
    assert request(auditor, "audit", month=MONTH)["月结审计"]
    result = pg.check()
    assert (result["工资批次"], result["已结月份"], result["凭证数"]) == (1, 1, 2)


def test_lastrowid_bytea_and_health(pg: PgFinance, tmp_path: Path) -> None:
    token = _init(pg, tmp_path / "keys")
    status, result = pg.process([_request(token, "v")])[0]
    assert status == 200
    finding = {
        "account": "银行存款",
        "code": "demo",
        "问题": "模拟",
        "voucher_id": result["凭证编号"][0],
    }
    with pg.transaction(["甲"]) as session:
        db = cast(sqlite3.Connection, session)
        scan = risk_store.save_scan(db, "甲", MONTH, "a" * 64, [finding])
        assert scan["items"][0]["id"] > 0
        key = delivery.enqueue(db, "甲", "复核", "reviewer", tmp_path / "x.html", b"test")
        assert key > 0
    assert pg.check()["待交付"] == 1
    assert not (tmp_path / "x.html").exists()
