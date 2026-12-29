"""通过 Console.dispatch 在专用 PostgreSQL 测试库的随机模式中验收工作台。"""

from __future__ import annotations

import base64
import json
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from tests.finance_pg_helpers import _HAS_PG, finance_pg, finance_pg_dsn

from warden_agent.finance.console_server import Console
from warden_agent.finance.journal_controls import journal_audit
from warden_agent.finance.pg_finance import PgFinance

type Data = dict[str, Any]
BOOK, OTHER = "模拟甲账套", "模拟乙账套"
PERIOD = {"start": "2026-08", "end": "2026-09"}


@pytest.fixture
def pg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[PgFinance]:
    if not _HAS_PG:
        pytest.skip("需要可用的 PostgreSQL 测试库")
    with finance_pg("test_console_") as backend:
        monkeypatch.setenv("WARDEN_FINANCE_PG_DSN", finance_pg_dsn())
        backend.initialize(BOOK, tmp_path / BOOK, "模拟制单", "模拟复核", "模拟审计")
        yield backend


@dataclass
class _User:
    console: Console
    sid: str = field(repr=False)

    def run(self, op: str, **body: Any) -> Data:
        result = self.console.dispatch(self.sid, op, {**PERIOD, **body})
        assert json.loads(json.dumps(result, allow_nan=False)) == result
        return result


def _login(console: Console, keys: Path, role: str) -> _User:
    key = base64.b64encode((keys / f"{role}.key").read_bytes()).decode("ascii")
    result = console.dispatch("", "login", {"key": key})
    sid = result.pop("session")
    assert result["role"] == role and result["backend"] == "PostgreSQL" and not result["demo"]
    return _User(console, sid)


def _journal(number: str, amount: str) -> Data:
    raw = (
        "日期,凭证号,科目,类别,借方,贷方\n"
        f"2026-09-05,{number},银行存款,资产,{amount},\n"
        f"2026-09-05,{number},服务收入,收入,,{amount}\n"
    )
    return {"file": base64.b64encode(raw.encode()).decode("ascii"), "format": "csv"}


def test_pg_console_sessions_and_book_isolation(pg: PgFinance, tmp_path: Path) -> None:
    pg.initialize(OTHER, tmp_path / OTHER, "模拟制单", "模拟复核", "模拟审计")
    a = Console(BOOK, schema=pg.schema)
    b = Console(OTHER, schema=pg.schema)
    maker = _login(a, tmp_path / BOOK, "maker")
    reviewer = _login(a, tmp_path / BOOK, "reviewer")
    auditor = _login(a, tmp_path / BOOK, "auditor")
    with pytest.raises(PermissionError):
        _login(b, tmp_path / BOOK, "maker")
    with pytest.raises(PermissionError):
        b.dispatch(maker.sid, "identity", {})
    for user, op in [
        (maker, "approve"),
        (reviewer, "confirm"),
        (auditor, "preview"),
        (auditor, "pending"),
    ]:
        with pytest.raises(PermissionError):
            user.run(op)
    other = _login(b, tmp_path / OTHER, "maker")
    assert maker.run("identity", book=OTHER)["book"] == BOOK
    body = {"kind": "opening", "config": maker.run("examples", kind="opening")}
    digest = maker.run("preview", **body)["摘要"]
    assert other.run("preview", **body)["摘要"] != digest
    with pytest.raises(ValueError):
        other.run("confirm", **body, digest=digest, book=BOOK)
    assert maker.run("confirm", **body, digest=digest)["新增凭证数"] == 1
    assert maker.run("confirm", **body, digest=digest)["重复确认"]
    assert auditor.run("overview")["kpi"]["cash"] == 2_000_000
    assert other.run("ledger", book=BOOK)["total"] == 0
    assert pg.check()["凭证数"] == 1
    assert maker.run("logout")["ok"]
    with pytest.raises(PermissionError):
        maker.run("identity")


def test_pg_console_budget_review_and_reports(pg: PgFinance, tmp_path: Path) -> None:
    console = Console(BOOK, schema=pg.schema)
    maker = _login(console, tmp_path / BOOK, "maker")
    reviewer = _login(console, tmp_path / BOOK, "reviewer")
    auditor = _login(console, tmp_path / BOOK, "auditor")
    body = {"kind": "cost", "config": maker.run("examples", kind="cost")}
    preview = maker.run("preview", **body)
    assert preview["预计新增"] == 7 and auditor.run("ledger")["total"] == 0
    assert maker.run("confirm", **body, digest=preview["摘要"])["新增凭证数"] == 7
    config = maker.run("examples", kind="budget")
    digest = maker.run("preview", kind="budget", config=config)["摘要"]
    proposal = maker.run("propose", kind="budget", config=config, digest=digest)
    row = reviewer.run("pending")["rows"][0]
    assert row["seq"] == proposal["送审序号"] and not row["reviewed"]
    with pytest.raises(PermissionError):
        maker.run("finish", **row)
    assert not auditor.run("compare")["版本数"]
    assert reviewer.run("inspect", **row)["计划"]["voucher_evidence"][0]["id"] == "X"
    assert reviewer.run("approve", **row)["复核通过"]
    assert maker.run("pending")["rows"][0]["reviewed"]
    assert maker.run("finish", **row)["新增凭证数"] == 0
    assert maker.run("finish", **row)["重复确认"]
    assert not reviewer.run("pending")["rows"]
    budget = auditor.run("ask", query="查2026年9月预算")["result"]
    assert budget["汇总"]["执行"] == 334 and budget["汇总"]["可用"] == 166
    report = auditor.run("statements")
    assert report["汇总"]["全部通过"] and report["利润表"]["净利润"] == 566
    assert report["现金流量表"]["期末现金"] == -202
    assert reviewer.run("overview")["kpi"]["profit"] == 566
    assert auditor.run("ledger", query="COST-S")["total"] == 1
    scenario = auditor.run("scenarios")
    assert scenario["期初现金"] == -202 and len(scenario["情景"]) == 4
    with pg.transaction([BOOK]) as db:
        events = journal_audit(cast(sqlite3.Connection, db), BOOK)
    reviews = [e for e in events if e["action"] == "book_review"]
    assert (
        len(reviews) == 1 and reviews[0]["role"] == "reviewer" and reviews[0]["evidence"] == digest
    )
    assert pg.check()["凭证数"] == 7


def test_pg_console_journal_and_audit_history(pg: PgFinance, tmp_path: Path) -> None:
    console = Console(BOOK, schema=pg.schema)
    maker = _login(console, tmp_path / BOOK, "maker")
    reviewer = _login(console, tmp_path / BOOK, "reviewer")
    auditor = _login(console, tmp_path / BOOK, "auditor")
    first, another = _journal("手工一", "100.01"), _journal("手工二", "10.00")
    pending = maker.run("journal-preview", **first)
    assert pending["借方合计"] == 10001
    with pytest.raises(ValueError, match="预览"):
        maker.run("journal-import", **another, digest=pending["摘要"])
    assert auditor.run("ledger")["total"] == 0
    assert maker.run("journal-import", **first, digest=pending["摘要"])["新增凭证数"] == 1
    cfg = auditor.run("examples", kind="audit")
    snapshot = reviewer.run("smart-audit", config=cfg)
    seq = snapshot["档案序号"]
    evidence = auditor.run("audit-show", seq=seq)
    assert evidence["凭证未变化"] and evidence["结果"] == snapshot["结果"]
    options = {"context": cfg, "limit": 1, "due_days": 2}
    created = auditor.run("schedule-audit", config=options)
    assert created["新增工单数"] == 1
    assert auditor.run("schedule-audit", config=options)["重复"]
    assert len(maker.run("cases")["工单"]) == 1
    assert auditor.run("monitor")["counts"]["risks"] > 0
    assert "database" in reviewer.run("operations")
    digest = maker.run("journal-preview", **another)["摘要"]
    maker.run("journal-import", **another, digest=digest)
    assert not auditor.run("audit-show", seq=seq)["凭证未变化"]
    assert pg.check()["凭证数"] == 2
