"""用审计历史验证科目分级、辅助余额、冲销及期末结转。"""

import sqlite3
from contextlib import closing
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance import journal_controls as controls
from warden_agent.finance import journal_store as store
from warden_agent.finance.general_ledger import general_ledger
from warden_agent.finance.ledger_extensions import correction_plan, expand_ledger
from warden_agent.finance.verified_history import History, verified_history

type Data = dict[str, Any]

ACCOUNTS = [
    {"code": "1002", "name": "银行存款", "kind": "资产", "parent": "10"},
    {"code": "10", "name": "货币资金", "kind": "资产", "parent": "1"},
    {"code": "1001", "name": "库存现金", "kind": "资产", "parent": "10"},
    {"code": "1", "name": "资产类", "kind": "资产"},
    {"code": "6001", "name": "服务收入", "kind": "收入"},
    {"code": "6602", "name": "办公费", "kind": "费用"},
]
REVERSE = {"action": "reverse", "voucher": 1, "reason": "金额错误"}
PERIOD = {"action": "period_close"}
YEAR = {"action": "year_close"}


def _entry(day: str, source: str, amount: int = 301, expense: bool = False) -> Data:
    dr, cr = (ACCOUNTS[5], ACCOUNTS[0]) if expense else (ACCOUNTS[0], ACCOUNTS[4])
    return {
        "day": day,
        "number": "支" if expense else "收",
        "source": source,
        "lines": [
            {"account": dr["name"], "kind": dr["kind"], "debit": amount, "credit": 0},
            {"account": cr["name"], "kind": cr["kind"], "debit": 0, "credit": amount},
        ],
    }


def _post(db: sqlite3.Connection, entry: Data) -> History:
    store.post_voucher(db, "甲", entry["day"], entry["number"], entry["lines"], entry["source"])
    month = entry["day"][:7]
    digest = store._hash(store.vouchers(db, "甲", month))
    controls.record_journal(db, "甲", month, digest, "制单", "maker", "post")
    return verified_history(db, "甲")


def _db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    store.init_journal(db)
    controls.init_journal_controls(db)
    return db


def _history(source: str = "manual:1") -> History:
    with closing(_db()) as db:
        return _post(db, _entry("2026-08-05", source))


def test_real_history_reversal_rollup_and_trace() -> None:
    with closing(_db()) as db:
        _post(db, _entry("2026-08-05", "erp:demo:1"))
        original = _post(db, _entry("2026-09-07", "manual:2", 26, expense=True))
        before = deepcopy(original)
        plan = correction_plan(original, REVERSE, "2026-09-21")
        assert original == before
        origin = before["2026-08"][0]
        assert plan["origin"] == {
            field: origin[field] for field in ("id", "day", "number", "source", "digest")
        }
        reverse = plan["entries"][0]
        assert reverse["source"] == "adjust:reverse:1"
        assert reverse["day"] == "2026-09-21"
        history = _post(db, reverse)
    assert history["2026-08"] == before["2026-08"]
    tags = [
        {"voucher": 1, "department": "销售部", "project": "甲"},
        {"voucher": 2, "line": 1, "department": "行政部"},
    ]
    result = expand_ledger(
        history, "2026-09", "2026-09", {"accounts": ACCOUNTS, "dimensions": tags}
    )
    assert result["勾稽"]["一级科目试算"]["平衡"]
    rows = {r["科目编码"]: r for r in result["科目层级"]}
    assert rows["1002"]["层级"] == 3 and rows["1002"]["末级"]
    assert not rows["10"]["末级"] and rows["1001"]["期末余额"] == 0
    for code in ("1002", "10", "1"):
        assert rows[code]["期初余额"] == 301
        assert rows[code]["贷方发生"] == 327
        assert rows[code]["期末余额"] == -26
    details = result["辅助明细"]
    assert [(row["凭证编号"], row["分录序号"]) for row in details] == [
        (1, 1),
        (1, 2),
        (2, 1),
        (2, 2),
        (3, 1),
        (3, 2),
    ]
    assert details[0]["计入期初"] and details[0]["凭证摘要"] == origin["digest"]
    assert details[2]["部门"] == "行政部" and details[3]["部门"] is None
    assert details[4]["部门"] == "销售部" and details[5]["项目"] == "甲"
    for group in result["勾稽"]["逐科目核对"]:
        by_account = [r for r in result[group] if r["科目"] == "银行存款"]
        assert sorted(r["期末余额"] for r in by_account) == [-26, 0]
    with pytest.raises(ValueError, match="冲销维度"):
        expand_ledger(
            history,
            "2026-09",
            "2026-09",
            {"accounts": ACCOUNTS, "dimensions": [*tags, {"voucher": 3, "project": "乙"}]},
        )
    with pytest.raises(ValueError, match="已经冲销"):
        correction_plan(history, REVERSE, "2026-10-21")


@pytest.mark.parametrize(
    "extra",
    [
        {"code": "10", "name": "其他", "kind": "资产"},
        {"code": "1009", "name": "银行存款", "kind": "资产"},
        {"code": "8", "name": "循环", "kind": "资产", "parent": "8"},
        {"code": "7", "name": "无上级", "kind": "费用", "parent": "9"},
        {"code": "9", "name": "错类", "kind": "收入", "parent": "1"},
        {"code": "100201", "name": "末级", "kind": "资产", "parent": "1002"},
    ],
)
def test_invalid_chart(extra: Data) -> None:
    with pytest.raises(ValueError):
        expand_ledger(_history(), "2026-08", "2026-08", {"accounts": [*ACCOUNTS, extra]})


@pytest.mark.parametrize(
    "dimensions",
    [
        [{"voucher": 1, "line": 0, "project": "乙"}],
        [{"voucher": 1, "line": 3, "project": "乙"}],
        [{"voucher": 2, "project": "乙"}],
        [{"voucher": True, "project": "乙"}],
        [{"voucher": 1, "department": ""}],
        [{"voucher": 1, "department": "甲"}, {"voucher": 1, "line": 2, "project": "乙"}],
    ],
)
def test_invalid_dimensions(dimensions: list[Data]) -> None:
    with pytest.raises(ValueError):
        expand_ledger(
            _history(), "2026-08", "2026-08", {"accounts": ACCOUNTS, "dimensions": dimensions}
        )


@pytest.mark.parametrize(
    "source", ["payroll:1", "asset:1", "trade:1", "opening:1", "adjust:period:2026-08", "other:1"]
)
def test_protected_business(source: str) -> None:
    with pytest.raises(ValueError, match="不得直接冲销"):
        correction_plan(_history(source), REVERSE, "2026-09-01")


@pytest.mark.parametrize(
    "account", ["应付职工薪酬", "应收账款", "应付账款", "固定资产", "累计折旧", "本年利润"]
)
def test_protected_account(account: str) -> None:
    entry = _entry("2026-08-05", "manual:1")
    entry["lines"][0]["account"] = account
    with closing(_db()) as db:
        history = _post(db, entry)
    with pytest.raises(ValueError, match="不得直接冲销"):
        correction_plan(history, REVERSE, "2026-09-01")


def test_bad_history_and_parameters() -> None:
    history = _history()
    cases: list[Data] = [
        {**REVERSE, "reason": " "},
        {**REVERSE, "voucher": True},
        {**REVERSE, "voucher": 2},
        {"action": "reopen"},
    ]
    for config in cases:
        with pytest.raises(ValueError):
            correction_plan(history, config, "2026-09-01")
    with pytest.raises(ValueError, match="原凭证"):
        correction_plan(history, REVERSE, "2026-08-04")
    history["2026-08"][0]["digest"] = ""
    with pytest.raises(ValueError, match="摘要"):
        correction_plan(history, REVERSE, "2026-09-01")
    with pytest.raises(ValueError, match="摘要"):
        expand_ledger(history, "2026-08", "2026-08", {"accounts": ACCOUNTS})


@pytest.mark.parametrize("expense", [1, 301, 399])
def test_monthly_and_annual_close(expense: int) -> None:
    with closing(_db()) as db:
        _post(db, _entry("2024-02-01", "manual:1"))
        initial = _post(db, _entry("2024-02-28", "manual:2", expense, expense=True))
        with pytest.raises(ValueError, match="月末"):
            correction_plan(initial, PERIOD, "2024-02-28")
        with pytest.raises(ValueError, match="12 月"):
            correction_plan(initial, YEAR, "2024-02-29")
        with pytest.raises(ValueError, match="先完成"):
            correction_plan(initial, YEAR, "2024-12-31")
        closing_entry = correction_plan(initial, PERIOD, "2024-02-29")["entries"][0]
        assert closing_entry["source"] == "adjust:period:2024-02"
        history = _post(db, closing_entry)
        with pytest.raises(ValueError, match="重复"):
            correction_plan(history, PERIOD, "2024-02-29")
        with pytest.raises(ValueError, match="禁止"):
            correction_plan(history, REVERSE, "2024-02-29")
        with pytest.raises(ValueError, match="没有"):
            correction_plan(history, PERIOD, "2024-03-31")
        if expense == 301:
            assert len(closing_entry["lines"]) == 2
            with pytest.raises(ValueError, match="无余额"):
                correction_plan(history, YEAR, "2024-12-31")
            return
        transfer = correction_plan(history, YEAR, "2024-12-31")["entries"][0]
        assert transfer["source"] == "adjust:year:2024"
        final = _post(db, transfer)
    balances = {
        r["科目"]: r["期末余额"] for r in general_ledger(final, "2024-01", "2024-12")["总账"]
    }
    assert balances["本年利润"] == balances["办公费"] == balances["服务收入"] == 0
    assert balances["利润分配-未分配利润"] == expense - 301
    with pytest.raises(ValueError, match="年度已结转"):
        correction_plan(final, YEAR, "2024-12-31")


def test_only_unclosed_income_transferred() -> None:
    with closing(_db()) as db:
        first = _post(db, _entry("2026-01-01", "manual:1"))
        _post(db, correction_plan(first, PERIOD, "2026-01-31")["entries"][0])
        history = _post(db, _entry("2026-02-15", "manual:2", 42))
        plan = correction_plan(history, PERIOD, "2026-02-28")
    assert [line["debit"] for line in plan["entries"][0]["lines"]] == [42, 0]
    with pytest.raises(ValueError, match="以前年度"):
        correction_plan(history, PERIOD, "2027-01-31")
