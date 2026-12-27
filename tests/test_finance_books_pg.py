"""第八阶段跨库验收。仅在明确配置的 PostgreSQL 测试库中使用独立随机模式。"""

from __future__ import annotations

import base64
import json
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

from warden_agent import cli
from warden_agent.finance import health, replica
from warden_agent.finance.book_archive import archives
from warden_agent.finance.journal_controls import journal_audit
from warden_agent.finance.journal_store import vouchers
from warden_agent.finance.pg_finance import PgFinance
from warden_agent.finance.rule_engine import example_policy
from warden_agent.finance.workflow import authenticate, init_book, open_payroll

BOOK = "跨库往来"
AS_OF = "2026-09-30"


@pytest.fixture
def pg() -> Iterator[PgFinance]:
    dsn = os.environ.get("WARDEN_FINANCE_TEST_DSN")
    if not dsn:
        pytest.skip("需要专用 WARDEN_FINANCE_TEST_DSN")
    pytest.importorskip("psycopg")
    import psycopg
    from psycopg import sql

    schema = "test_books_" + uuid4().hex
    name = sql.Identifier(schema)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(name))
        try:
            yield PgFinance(dsn, schema)
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(name))


def test_pg_salary_cli_and_reports(
    pg: PgFinance,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = tmp_path / "keys"
    pg.initialize(BOOK, keys, "模拟制单", "模拟复核", "模拟审计")
    monkeypatch.setenv("WARDEN_FINANCE_PG_DSN", os.environ["WARDEN_FINANCE_TEST_DSN"])
    ex = Path(__file__).parents[1] / "src/warden_agent/finance/examples"

    def run(*args: str) -> dict[str, Any]:
        cli.main(
            [
                "finance-books",
                "--schema",
                pg.schema,
                "--book",
                BOOK,
                "--key",
                str(keys / "maker.key"),
                *args,
            ]
        )
        data = json.loads(capsys.readouterr().out)
        assert isinstance(data, dict)
        return data

    args = ("salary", "--config", str(ex / "books_salary.json"), "--as-of", AS_OF)
    digest = run("preview", *args)["摘要"]
    submitted = run("confirm", *args, "--digest", digest)
    batch = submitted["批次"]
    assert run("replay", "--seq", str(submitted["档案序号"]))["结果"]["totals"]["net"] == 699952
    reviewer = (keys / "reviewer.key").read_bytes()
    maker = (keys / "maker.key").read_bytes()
    csv = base64.b64encode((ex / "books_receipts.csv").read_bytes()).decode()
    base = {"book": BOOK, "batch": batch}
    replies = pg.process(
        [
            (reviewer, {**base, "operation": "approve", "request_id": "approve"}),
            (reviewer, {**base, "operation": "reconcile", "request_id": "bank", "csv": csv}),
            (
                maker,
                {**base, "operation": "post-payroll", "date": "2026-10-08", "request_id": "post"},
            ),
        ]
    )
    assert [r[0] for r in replies] == [200, 200, 200]
    assert replies[2][1]["新增凭证数"] == 2
    period = ("--start", "2026-09", "--end", "2026-10")
    assert run("ledger", *period)["结果"]["试算平衡"]["平衡"]
    report = run("statements", *period)["结果"]
    assert report["利润表"]["净利润"] == -1039336
    assert report["现金流量表"]["经营"]["净额"] == -699952
    assert report["汇总"]["全部通过"]
    assert pg.check()["凭证数"] == 2


def _trade() -> dict[str, Any]:
    return {
        "parties": [{"id": "C1", "name": "客户甲", "side": "AR"}],
        "invoices": [
            {"id": "A1", "party": "C1", "day": "2026-09-01", "due": "2026-09-15", "amount": 120001}
        ],
        "payments": [
            {
                "id": "R1",
                "party": "C1",
                "day": "2026-09-14",
                "amount": 100000,
                "allocations": [{"invoice": "A1", "amount": 100000}],
            }
        ],
        "collections": [{"id": "N1", "invoice": "A1", "day": "2026-09-18", "note": "确认尾款"}],
    }


def test_migrate_rule_and_trade_then_replay(pg: PgFinance, tmp_path: Path) -> None:
    from warden_agent.finance.books_service import BooksService
    from warden_agent.finance.pg_migrate import migrate

    local = tmp_path / "live.db"
    keys = tmp_path / "keys"
    init_book(local, BOOK, keys, "制单甲", "复核乙", "审计丙")
    with open_payroll(local, BOOK, keys / "reviewer.key") as desk:
        policy = BooksService(desk).publish(example_policy(), AS_OF)
    with open_payroll(local, BOOK, keys / "maker.key") as desk:
        service = BooksService(desk)
        preview = service.transact("trade", _trade(), AS_OF, "preview")
        saved = service.transact("trade", _trade(), AS_OF, "confirm", expected=preview["摘要"])
        assert saved["新增凭证数"] == 2
        seq = saved["档案序号"]
        expected_records = archives(desk.db, BOOK)
        expected_log = journal_audit(desk.db, BOOK)
        expected_entries = vouchers(desk.db, BOOK, AS_OF[:7])
        assert [record["kind"] for record in expected_records.values()] == ["policy", "trade"]
        assert expected_records[seq]["kind"] == "trade"
        assert expected_records[seq]["policy_seq"] == policy["档案序号"]
        assert expected_records[seq]["checks"] == preview["规则检查"]
        assert {c["event"]["kind"] for c in preview["规则检查"]} == {"trade", "payment"}
        assert any(event["action"] == "book_policy" for event in expected_log)

    image = tmp_path / "snapshot.db"
    receipt = replica.snapshot(local, image, validate=health.validate)
    moved = migrate(pg, image, receipt["sha256"])
    assert moved["rows"]["finance_book_archives"] == 2
    assert moved["checks"] == receipt["checks"]
    assert pg.check()["凭证数"] == 2
    with pg.transaction([BOOK]) as session:
        db = cast(sqlite3.Connection, session)
        desk = authenticate(db, BOOK, (keys / "reviewer.key").read_bytes())
        assert archives(db, BOOK) == expected_records
        assert journal_audit(db, BOOK) == expected_log
        assert vouchers(db, BOOK, AS_OF[:7]) == expected_entries
        service = BooksService(desk)
        assert service.replay(policy["档案序号"])["结果"] == example_policy()
        replay = service.replay(seq)
        assert replay["历史校验"] == "重算一致"
        assert replay["结果"] == preview["计划"]
        inspection = service.transact("trade", _trade(), AS_OF, "inspect")
        assert inspection["预计新增"] == 0
        assert inspection["计划"]["summary"]["AR"]["outstanding"] == 20001
    assert pg.check()["凭证数"] == 2


def test_concurrent_confirmation_one_business_archive(pg: PgFinance, tmp_path: Path) -> None:
    from warden_agent.finance.books_service import BooksService

    keys = tmp_path / "keys"
    pg.initialize(BOOK, keys, "制单甲", "复核乙", "审计丙")
    token = (keys / "maker.key").read_bytes()
    with pg.transaction([BOOK]) as session:
        desk = authenticate(cast(sqlite3.Connection, session), BOOK, token)
        digest = BooksService(desk).transact("trade", _trade(), AS_OF, "preview")["摘要"]

    ready = Barrier(3)

    def confirm() -> dict[str, Any]:
        ready.wait(timeout=15)
        with pg.transaction([BOOK]) as session:
            desk = authenticate(cast(sqlite3.Connection, session), BOOK, token)
            return BooksService(desk).transact("trade", _trade(), AS_OF, "confirm", expected=digest)

    with ThreadPoolExecutor(max_workers=2) as pool:
        # 临时持有同一账套的写锁，实测两个独立会话均在等待后再放行。
        with pg.transaction([BOOK]) as holder:
            requests = [pool.submit(confirm) for _ in range(2)]
            ready.wait(timeout=15)
            end = monotonic() + 15
            while holder.execute("""
                SELECT count(DISTINCT w.pid) FROM pg_locks h JOIN pg_locks w
                USING (locktype,database,classid,objid,objsubid)
                WHERE h.pid=pg_backend_pid() AND h.locktype='advisory'
                  AND h.granted AND NOT w.granted
                """).fetchone() != (2,):
                if monotonic() >= end or any(r.done() for r in requests):
                    pytest.fail("未观察到两条确认请求同时等待该账套的写锁")
                sleep(0.02)
        replies = [r.result(timeout=30) for r in requests]
    assert sorted(r["新增凭证数"] for r in replies) == [0, 2]
    assert sum(bool(r.get("重复确认")) for r in replies) == 1
    assert len({r["档案序号"] for r in replies}) == 1
    with pg.transaction([BOOK]) as session:
        db = cast(sqlite3.Connection, session)
        assert list(archives(db, BOOK)) == [replies[0]["档案序号"]]
        actions = [e["action"] for e in journal_audit(db, BOOK)]
        assert actions.count("post") == actions.count("book_save") == 1
        assert {v["source"] for v in vouchers(db, BOOK, AS_OF[:7])} == {
            "trade:AR:invoice:A1",
            "trade:AR:payment:R1",
        }
    assert pg.check()["凭证数"] == 2
