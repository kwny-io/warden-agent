"""驾驶舱和台账只读验收，使用内存账套与模拟凭证。"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from typing import Any

import pytest

from warden_agent.finance import journal_controls as controls
from warden_agent.finance import journal_store as store
from warden_agent.finance.book_archive import archive
from warden_agent.finance.console_overview import ledger_rows, overview
from warden_agent.finance.general_ledger import general_ledger
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.ledger_extensions import correction_plan
from warden_agent.finance.statements import statements
from warden_agent.finance.verified_history import verified_history
from warden_agent.finance.workflow import Payroll

type Data = dict[str, Any]
type Line = tuple[str, str, int]
NOV, DEC, JAN, FEB = "2025-11", "2025-12", "2026-01", "2026-02"
BANK = "银行存款"


@pytest.fixture
def desk() -> Iterator[Payroll]:
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
        store.init_journal(db)
        controls.init_journal_controls(db)
        yield Payroll(db, "甲", "内部操作员", "maker")


def _post(desk: Payroll, day: str, number: str, source: str, *values: Line) -> None:
    lines = [
        {"account": name, "kind": kind, "debit": max(0, v), "credit": max(0, -v)}
        for name, kind, v in values
    ]
    store.post_voucher(desk.db, desk.book, day, number, lines, source)
    month = day[:7]
    digest = store._hash(store.vouchers(desk.db, desk.book, month))
    controls.record_journal(desk.db, desk.book, month, digest, desk.actor, "maker", "post")


def _close(desk: Payroll, month: str) -> None:
    digest = store._hash(store.vouchers(desk.db, desk.book, month))
    controls.record_journal(desk.db, desk.book, month, digest, desk.actor, "maker", "request_close")
    controls.record_journal(desk.db, desk.book, month, digest, "复核员", "reviewer", "close")
    assert store.close_month(desk.db, desk.book, month) == digest


def _sale(desk: Payroll, day: str, number: str, amount: int) -> None:
    _post(desk, day, number, "manual:" + number, (BANK, "资产", amount), ("销售", "收入", -amount))


@pytest.mark.parametrize("role", ["maker", "reviewer", "auditor"])
def test_empty_and_roles(desk: Payroll, role: str) -> None:
    current = replace(desk, role=role)
    report = overview(current, DEC, FEB)
    assert report["kpi"] == dict.fromkeys(
        ("revenue", "expense", "profit", "cash", "receivable", "payable"), 0
    )
    assert [row["month"] for row in report["trend"]] == [DEC, JAN, FEB]
    assert report["warnings"] and report["recent"] == report["accounts"] == []
    assert report["count"] == 0 and report["closed_through"] == ""
    assert ledger_rows(current, DEC, FEB, "", 1) == {"rows": [], "page": 1, "total": 0}
    assert not desk.db.in_transaction


def test_cross_year_closing_and_opening(desk: Payroll) -> None:
    _post(
        desk,
        NOV + "-30",
        "OPENING",
        "opening:initial",
        (BANK, "资产", 100000),
        ("应收账款", "资产", 1500),
        ("应付账款", "负债", -1800),
        ("实收资本", "权益", -99700),
    )
    _post(
        desk,
        DEC + "-02",
        "01",
        "trade:AR:private",
        (BANK, "资产", 1001),
        ("应收账款", "资产", 500),
        ("销售", "收入", -1501),
    )
    _post(
        desk, DEC + "-03", "02", "trade:AP:abc", ("运费", "费用", 201), ("应付账款", "负债", -201)
    )
    _post(desk, DEC + "-04", "03", "cost:abc", ("生产成本", "成本", 176), (BANK, "资产", -176))
    for action in ("period_close", "year_close"):
        history = verified_history(desk.db, desk.book)
        entry = correction_plan(history, {"action": action}, DEC + "-31")["entries"][0]
        values = [(r["account"], r["kind"], r["debit"] - r["credit"]) for r in entry["lines"]]
        _post(desk, entry["day"], entry["number"], entry["source"], *values)
    _close(desk, NOV)
    _close(desk, DEC)
    _post(desk, FEB + "-02", "01", "trade:AR:p", (BANK, "资产", 400), ("应收账款", "资产", -400))
    _post(desk, FEB + "-05", "02", "trade:AP:p", ("应付账款", "负债", 60), (BANK, "资产", -60))
    _sale(desk, "2026-03-01", "未来", 80000)
    _sale(replace(desk, book="乙"), FEB + "-28", "别的账套", 7777)
    result = overview(desk, DEC, FEB)
    assert result["kpi"] == {
        "cash": 101165,
        "receivable": 1600,
        "payable": 1941,
        "revenue": 1501,
        "expense": 201,
        "profit": 1300,
    }
    assert result["trend"] == [
        {
            "month": DEC,
            "revenue": 1501,
            "expense": 201,
            "profit": 1300,
            "inflow": 1001,
            "outflow": 176,
        },
        {"month": JAN, "revenue": 0, "expense": 0, "profit": 0, "inflow": 0, "outflow": 0},
        {"month": FEB, "revenue": 0, "expense": 0, "profit": 0, "inflow": 400, "outflow": 60},
    ]
    assert result["closed_through"] == DEC
    assert result["count"] == len(result["recent"]) == 7
    assert [r["status"] for r in result["recent"]] == ["已入账"] * 2 + ["已结账"] * 5
    assert [r["source"] for r in result["recent"][2:4]] == ["年度结转", "损益结转"]
    assert not result["warnings"]
    history = verified_history(desk.db, desk.book, cutoff=FEB)
    gl = general_ledger(history, DEC, FEB)
    assert result["accounts"] == [
        {
            "name": row["科目"],
            "kind": row["类别"],
            "debit": row["借方发生"],
            "credit": row["贷方发生"],
            "balance": row["期末余额"],
        }
        for row in gl["总账"]
    ]
    tables = statements(history, DEC, FEB, cash_accounts=[BANK])
    assert tables["利润表"]["净利润"] == result["kpi"]["profit"]
    assert tables["现金流量表"]["期末现金"] == result["kpi"]["cash"]
    gap = overview(desk, JAN, JAN)
    assert gap["kpi"]["cash"] == 100825 and gap["kpi"]["profit"] == 0
    assert gap["count"] == 0 and gap["recent"] == []
    assert all(row["credit"] == row["debit"] == 0 for row in gap["accounts"])


def test_reversal_and_ambiguous_flow(desk: Payroll) -> None:
    _sale(desk, DEC + "-01", "记1", 101)
    _post(
        desk, JAN + "-02", "反冲", "adjust:reverse:1", (BANK, "资产", -101), ("销售", "收入", 101)
    )
    _post(
        desk,
        JAN + "-02",
        "混合",
        "erp:demo:private",
        (BANK, "资产", 100),
        (BANK, "资产", -40),
        ("其他应收款", "资产", 20),
        ("销售", "收入", -80),
    )
    result = overview(desk, DEC, JAN)
    assert result["kpi"]["revenue"] == 80
    assert result["trend"][1] == {
        "month": JAN,
        "revenue": -21,
        "expense": 0,
        "profit": -21,
        "inflow": 60,
        "outflow": 101,
    }
    assert result["recent"][0]["amount"] == 120
    assert any("拆分" in text for text in result["warnings"])
    assert any("分类" in text for text in result["warnings"])


def test_paging_query_and_data_minimization(desk: Payroll) -> None:
    for i in range(27):
        _sale(desk, JAN + "-14", f"Ab-{i:02}", i + 1)
    _post(
        desk,
        JAN + "-01",
        "PAY-1-1",
        "payroll:内部批次:private",
        ("工资费用", "费用", 200),
        ("应付职工薪酬", "负债", -200),
    )
    report = overview(desk, JAN, JAN)
    first = ledger_rows(desk, JAN, JAN, "", 1)
    second = ledger_rows(desk, JAN, JAN, " ", 2)
    assert first["total"] == second["total"] == report["count"] == 28
    assert len(first["rows"]) == 25 and len(second["rows"]) == 3
    assert [r["id"] for r in report["recent"]] == list(range(27, 19, -1))
    assert [r["id"] for r in first["rows"] + second["rows"]] == [*range(27, 0, -1), 28]
    assert ledger_rows(desk, JAN, JAN, "", 3)["rows"] == []
    assert ledger_rows(desk, JAN, JAN, " ab-0 ", 1)["total"] == 10
    assert ledger_rows(desk, JAN, JAN, "销售", 1)["total"] == 27
    assert ledger_rows(desk, JAN, JAN, "%", 1)["total"] == 0
    salary = ledger_rows(desk, JAN, JAN, "工资", 1)
    assert salary["total"] == 1 and len(salary["rows"][0]["lines"]) == 2
    row = salary["rows"][0]
    assert row.keys() == {"id", "day", "number", "source", "amount", "status", "lines"}
    assert row["source"] == "工资核算"
    assert row["lines"][0] == {"account": "工资费用", "kind": "费用", "debit": 200, "credit": 0}
    text = json.dumps([report, first, second], ensure_ascii=False, allow_nan=False)
    for forbidden in ("内部操作员", "private", "payroll:", "内部批次", "digest", "manual:"):
        assert forbidden not in text


def test_no_sensitive_source_or_identifiers(desk: Payroll) -> None:
    _post(
        desk,
        JAN + "-01",
        "测试-13800000000",
        "erp:私人系统:机密编号",
        ("abc@example.invalid", "费用", 25),
        (BANK, "资产", -25),
    )
    text = json.dumps(
        [overview(desk, JAN, JAN), ledger_rows(desk, JAN, JAN, "", 1)], ensure_ascii=False
    )
    assert all(x not in text for x in ("13800000000", "私人系统", "机密编号", "example.invalid"))
    assert not ledger_rows(desk, JAN, JAN, "13800000000", 1)["total"]


def test_archive_discrepancy_read_only_and_tamper(desk: Payroll) -> None:
    _sale(desk, JAN + "-01", "记1", 1000)
    config = {
        "parties": [{"id": "P1", "name": "保密客户", "side": "AR"}],
        "invoices": [
            {"id": "S", "party": "P1", "day": JAN + "-01", "due": JAN + "-30", "amount": 500}
        ],
    }
    archive(
        Journal(desk),
        JAN,
        {"kind": "trade", "book": desk.book, "as_of": JAN + "-30", "config": config},
    )
    desk.db.execute("BEGIN")
    changes = desk.db.total_changes
    trace: list[str] = []
    desk.db.set_trace_callback(trace.append)
    result = overview(desk, JAN, JAN)
    desk.db.set_trace_callback(None)
    assert sum("FROM finance_journal_audit_log" in sql for sql in trace) == 1
    assert any("差额" in w for w in result["warnings"])
    assert result["kpi"]["receivable"] == 0
    assert "保密客户" not in json.dumps(result, ensure_ascii=False)
    assert desk.db.in_transaction and desk.db.total_changes == changes
    desk.db.execute("DELETE FROM finance_book_archives")
    with pytest.raises(ValueError, match="档案"):
        overview(desk, JAN, JAN)
    with pytest.raises(ValueError, match="档案"):
        ledger_rows(desk, JAN, JAN, "", 1)
    desk.db.rollback()
    assert overview(desk, JAN, JAN) == result


def test_tampering_and_permissions(desk: Payroll) -> None:
    _sale(desk, JAN + "-01", "记", 100)
    with pytest.raises(PermissionError):
        overview(replace(desk, role="guest"), JAN, JAN)
    desk.db.execute("UPDATE finance_vouchers SET number='更改'")
    with pytest.raises(ValueError, match="摘要"):
        overview(desk, JAN, JAN)
    with pytest.raises(ValueError, match="摘要"):
        ledger_rows(desk, JAN, JAN, "", 1)
    assert not desk.db.in_transaction


@pytest.mark.parametrize("start,end", [(JAN, DEC), ("2026-1", JAN), (JAN, "2026-13")])
def test_bad_period(desk: Payroll, start: str, end: str) -> None:
    with pytest.raises(ValueError, match="月份"):
        overview(desk, start, end)
    with pytest.raises(ValueError, match="月份"):
        ledger_rows(desk, start, end, "", 1)


@pytest.mark.parametrize(
    "query,page", [("", 0), ("", -1), ("", True), ("", 1.5), (1, 1), ("\n", 1)]
)
def test_bad_search(desk: Payroll, query: Any, page: Any) -> None:
    with pytest.raises(ValueError):
        ledger_rows(desk, JAN, JAN, query, page)
