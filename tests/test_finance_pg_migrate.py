"""可用 WARDEN_FINANCE_TEST_DSN 指定隔离测试库。每个测试只使用自己的随机模式。"""

from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from warden_agent.finance import health, replica
from warden_agent.finance.delivery import enqueue
from warden_agent.finance.ha_dispatch import Local, Request
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.pg_finance import PgFinance
from warden_agent.finance.pg_migrate import migrate
from warden_agent.finance.workflow import init_book, open_payroll

EX = Path(__file__).resolve().parents[1] / "src/warden_agent/finance/examples"
BOOK = "审计演示"
MONTH = "2026-09"


@pytest.fixture
def pg() -> Iterator[PgFinance]:
    dsn = os.environ.get("WARDEN_FINANCE_TEST_DSN")
    if not dsn:
        pytest.skip("需要独立的 WARDEN_FINANCE_TEST_DSN")
    schema = "migrate_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            yield PgFinance(dsn, schema)
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "source.db"
    init_book(path, BOOK, tmp_path / "keys", "制单人", "复核人", "审计员")
    return path


def _snapshot(source: Path) -> tuple[Path, str]:
    image = source.parent / "verified.db"
    result = replica.snapshot(source, image, validate=health.validate)
    return image, result["sha256"]


def _submitted(source: Path) -> Request:
    raw = (EX / "payroll_ready.csv").read_bytes()
    request: Request = (
        (source.parent / "keys" / "maker.key").read_bytes(),
        {
            "operation": "submit",
            "book": BOOK,
            "request_id": "salary-once",
            "month": MONTH,
            "csv": base64.b64encode(raw).decode(),
        },
    )
    assert Local(source).process([request])[0][1]["新建"]
    return request


def test_all_tables_and_sequence(pg: PgFinance, source: Path, tmp_path: Path) -> None:
    init_book(source, "Alpha", tmp_path / "second", "a", "b", "c")
    review = tmp_path / "keys" / "reviewer.key"
    maker = tmp_path / "keys" / "maker.key"
    with open_payroll(source, BOOK, review) as desk:
        desk.set_limit(MONTH, 990000)
    job = _submitted(source)
    with open_payroll(source, BOOK, review) as desk:
        desk.process("approve", 1)
        desk.process("export", 1, output=tmp_path / "pay.json")
    with open_payroll(source, BOOK, review) as desk:
        desk.process("reconcile", 1, receipts=EX / "payroll_receipts.csv")
    with open_payroll(source, BOOK, maker) as desk:
        journal = Journal(desk)
        files = EX / "erp_2026_09.csv", EX / "erp_mapping.json"
        preview = journal.erp(*files, "erp_preview")
        journal.erp(*files, "erp_import", expected=preview["文件摘要"])
        journal.post_payroll(1, "2026-09-30")
        pending = journal.period(MONTH, "request_close")
    with open_payroll(source, BOOK, review) as desk:
        Journal(desk).period(MONTH, "close", expected=pending["凭证集摘要"])
    with closing(sqlite3.connect(source)) as db, db:
        db.execute("UPDATE sqlite_sequence SET seq=208 WHERE name='finance_batches'")

    image, sha = _snapshot(source)
    result = migrate(pg, image, sha)
    assert result["sha256"] == sha == hashlib.sha256(image.read_bytes()).hexdigest()
    assert len(result["rows"]) == 20
    assert result["rows"]["finance_book_archives"] == 0
    assert result["rows"]["payroll_receipts"] == 3
    assert result["rows"]["finance_delivery"] == result["rows"]["finance_ha_requests"] == 1
    checked = pg.check()
    assert checked["账套数"] == 2 and checked["凭证数"] == 8
    assert checked["工资批次"] == checked["已结月份"] == 1
    assert checked["待交付"] == 0 and checked["风险事件"] > 0
    assert result["checks"].items() <= checked.items()
    # 迁移后同号重试仍返回首次回执，换账套或凭据不会越权。
    assert pg.process([job]) == Local(source).process([job])
    assert pg.process([(job[0], dict(job[1], book="Alpha"))])[0][0] == 403
    fresh = (tmp_path / "second" / "maker.key").read_bytes()
    status, reply = pg.process([(fresh, dict(job[1], book="Alpha"))])[0]
    assert status == 200 and reply["批次"] == 209
    assert pg.check()["工资批次"] == 2


def test_target_must_be_empty(pg: PgFinance, source: Path, tmp_path: Path) -> None:
    pg.initialize("其他", tmp_path / "other", "x", "y", "z")
    with pytest.raises(ValueError, match="已有业务"):
        migrate(pg, *_snapshot(source))
    assert pg.check()["账套数"] == 1
    with pg.transaction(["其他"]) as target:
        assert target.execute("SELECT DISTINCT book FROM payroll_access").fetchall() == [("其他",)]


def test_target_must_be_dedicated(pg: PgFinance, source: Path) -> None:
    pg.prepare_schema()
    with pg.transaction([BOOK]) as target:
        target.execute("CREATE TABLE unrelated(id bigint primary key)")
        target.execute("INSERT INTO unrelated VALUES(42)")
    with pytest.raises(ValueError, match="独立财务模式"):
        migrate(pg, *_snapshot(source))
    with pg.transaction([BOOK]) as target:
        assert target.execute("SELECT * FROM unrelated").fetchall() == [(42,)]
        assert not target.execute("SELECT 1 FROM payroll_access").fetchall()


def test_late_failure_rollback(pg: PgFinance, source: Path) -> None:
    job = _submitted(source)
    image, digest = _snapshot(source)
    with closing(sqlite3.connect(image)) as db, db:
        db.execute("ALTER TABLE finance_ha_requests ADD COLUMN unknown TEXT")
    changed = hashlib.sha256(image.read_bytes()).hexdigest()
    assert changed != digest
    with pytest.raises(ValueError, match="列定义"):
        migrate(pg, image, changed)
    with pg.transaction([BOOK]) as target:
        assert not target.execute("SELECT 1 FROM payroll_access").fetchall()
        assert not target.execute("SELECT 1 FROM finance_batches").fetchall()
        assert target.execute(
            "SELECT nextval(pg_get_serial_sequence('finance_batches','id'))"
        ).fetchone() == (1,)
    assert pg.process([job])[0][0] == 403


def test_competing_migrations(pg: PgFinance, source: Path) -> None:
    _submitted(source)
    image, digest = _snapshot(source)
    gate = Barrier(2)

    def transfer() -> int:
        gate.wait(timeout=15)
        try:
            migrate(pg, image, digest)
        except ValueError as exc:
            assert "已有业务" in str(exc)
            return 0
        return 1

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(transfer) for _ in range(2)]
        assert sum(job.result(timeout=45) for job in futures) == 1
    assert pg.check()["工资批次"] == 1


@pytest.mark.parametrize(
    "case", ["digest", "sidecar", "cluster", "pending", "table", "receipt", "chain"]
)
def test_invalid_source_rejected_before_connect(source: Path, tmp_path: Path, case: str) -> None:
    if case == "pending":
        with open_payroll(source, BOOK, tmp_path / "keys" / "maker.key") as desk:
            enqueue(desk.db, BOOK, desk.actor, desk.role, tmp_path / "blocked", b"waiting")
    elif case in ("receipt", "chain"):
        _submitted(source)
    image, digest = _snapshot(source)
    if case == "digest":
        digest = "0" * 64
    elif case == "sidecar":
        Path(str(image) + "-wal").touch()
    elif case not in ("pending",):
        with closing(sqlite3.connect(image)) as db, db:
            db.execute(
                {
                    "cluster": "CREATE TABLE finance_ha_meta(cluster TEXT PRIMARY KEY NOT NULL)",
                    "table": "CREATE TABLE unknown_financial_table(name TEXT)",
                    "receipt": "UPDATE finance_ha_requests SET actor='wrong'",
                    "chain": "DELETE FROM finance_audit_heads",
                }[case]
            )
        digest = hashlib.sha256(image.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        migrate(PgFinance("invalid-no-network"), image, digest)
