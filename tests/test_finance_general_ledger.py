"""使用项目入账及审计路径构造离线模拟总账。"""

import sqlite3
from contextlib import closing
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance import journal_controls as controls
from warden_agent.finance import journal_store as store
from warden_agent.finance.general_ledger import general_ledger
from warden_agent.finance.verified_history import verified_history

type Data = dict[str, Any]
type History = dict[str, list[Data]]

A, B, C, D = "2024-02", "2025-12", "2026-01", "2026-03"
CHART = {"存款": "资产", "资本": "权益", "服务": "收入", "费用": "费用", "借款": "负债"}


def _voucher(
    key: int, day: str, source: str, dr: str, cr: str, amount: int, number: str = "01"
) -> Data:
    lines = [
        {"account": dr, "kind": CHART[dr], "debit": amount, "credit": 0},
        {"account": cr, "kind": CHART[cr], "debit": 0, "credit": amount},
    ]
    return {
        "id": key,
        "book": "甲",
        "day": day,
        "source": source,
        "number": number,
        "lines": lines,
        "digest": store._hash(["甲", day, number, lines, source]),
    }


def _seal(item: Data) -> None:
    item["digest"] = store._hash([item[k] for k in ("book", "day", "number", "lines", "source")])


def _history() -> History:
    return {
        A: [_voucher(1, A + "-29", "opening:1", "存款", "资本", 12001)],
        B: [_voucher(2, B + "-31", "erp:demo:001", "存款", "服务", 2500)],
        C: [_voucher(3, C + "-01", "manual:2026-01:01", "费用", "存款", 301)],
        D: [_voucher(4, D + "-08", "loan:04", "存款", "借款", 900)],
    }


def test_real_history_and_cross_year() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        store.init_journal(db)
        controls.init_journal_controls(db)
        for month, items in _history().items():
            for v in items:
                store.post_voucher(db, "甲", v["day"], v["number"], v["lines"], v["source"])
            digest = store._hash(store.vouchers(db, "甲", month))
            controls.record_journal(db, "甲", month, digest, "制单", "maker", "post")
        history = verified_history(db, "甲")
        cutoff = verified_history(db, "甲", C)
    result = general_ledger(history, B, C)
    assert result == general_ledger(cutoff, B, C)
    assert result["账套"] == "甲" and result["金额单位"] == "分"
    assert result["凭证数"] == 2
    assert "借款" not in result["科目表"]
    assert result["期初追溯"] == [
        {"月份": A, "凭证编号": [1], "凭证集摘要": store._hash(history[A])}
    ]
    rows = {r["科目"]: r for r in result["总账"]}
    assert rows["存款"] == {
        "科目": "存款",
        "类别": "资产",
        "期初余额": 12001,
        "期初借方": 12001,
        "期初贷方": 0,
        "借方发生": 2500,
        "贷方发生": 301,
        "期末余额": 14200,
        "期末借方": 14200,
        "期末贷方": 0,
    }
    assert rows["资本"]["期末余额"] == -12001
    assert rows["服务"]["期末贷方"] == 2500
    assert result["试算平衡"] == {
        "期初借方": 12001,
        "期初贷方": 12001,
        "借方发生": 2801,
        "贷方发生": 2801,
        "期末借方": 14501,
        "期末贷方": 14501,
        "平衡": True,
    }
    assert [r["余额"] for r in result["明细账"]] == [14501, -2500, 301, 14200]
    for line in result["明细账"]:
        v = history[line["日期"][:7]][0]
        assert (line["凭证编号"], line["凭证号"], line["凭证摘要"], line["来源"]) == (
            v["id"],
            v["number"],
            v["digest"],
            v["source"],
        )
        assert line["科目"] == v["lines"][line["分录序号"] - 1]["account"]


def test_auxiliary_and_direction_change() -> None:
    history = _history()
    history[C] += [
        _voucher(6, C + "-01", "erp:demo:002", "费用", "存款", 15000, "02"),
        _voucher(5, C + "-01", "erp:b:001", "存款", "服务", 105, "03"),
        _voucher(7, C + "-02", "payroll:1:p", "费用", "存款", 5, "04"),
    ]
    history = dict(reversed(history.items()))
    before = deepcopy(history)
    report = general_ledger(history, C, C)
    assert history == before
    bank = [r for r in report["明细账"] if r["科目"] == "存款"]
    assert [r["凭证编号"] for r in bank] == [3, 5, 6, 7]
    assert [r["余额"] for r in bank] == [14200, 14305, -695, -700]
    account = next(r for r in report["总账"] if r["科目"] == "存款")
    assert account["期末借方"] == 0 and account["期末贷方"] == 700
    parts = {r["来源组"]: r for r in report["辅助核算"] if r["科目"] == "存款"}
    assert set(parts) == {"opening", "manual", "erp:demo", "erp:b", "payroll"}
    assert parts["erp:demo"]["期初余额"] == 2500
    assert parts["erp:demo"]["期末余额"] == -12500
    for column in ("期初余额", "借方发生", "贷方发生", "期末余额"):
        assert sum(p[column] for p in parts.values()) == account[column]


def test_empty_period_and_strict_chart() -> None:
    chart = {**CHART, "生产成本": "成本"}
    result = general_ledger(_history(), "2026-02", "2026-02", chart=chart)
    assert result["凭证数"] == 0 and not result["明细账"]
    assert result["试算平衡"]["期初借方"] == result["试算平衡"]["期末贷方"] == 14501
    assert result["试算平衡"]["借方发生"] == 0
    assert result["科目表"] == chart
    assert all(r["期初余额"] == r["期末余额"] for r in result["总账"])
    assert {r["科目"] for r in result["总账"] if not r["期末余额"]} == {"生产成本", "借款"}
    empty = general_ledger({}, B, C)
    assert not empty["总账"] and empty["试算平衡"]["平衡"]
    assert empty["账套"] is None


def test_repeat_account_in_same_voucher_and_large_amounts() -> None:
    amount = 2**63 - 1
    item = _voucher(1, C + "-01", "demo:1", "存款", "资本", amount)
    item["lines"] *= 2
    _seal(item)
    result = general_ledger({C: [item]}, C, C)
    assert [r["余额"] for r in result["明细账"]] == [amount, -amount, 2 * amount, -2 * amount]
    assert result["试算平衡"]["期末借方"] == 2 * amount


@pytest.mark.parametrize("start,end", [(C, B), ("2025-1", C), (B, "2026-13"), ("0000-01", C)])
def test_invalid_period(start: str, end: str) -> None:
    with pytest.raises(ValueError, match="月份"):
        general_ledger({}, start, end)


@pytest.mark.parametrize(
    "chart",
    [
        {},
        {"存款": "资产", "服务": "收入"},
        {**CHART, "存款": "费用"},
        {"a ": "资产"},
        {"x": "未知"},
        [],
        False,
    ],
)
def test_invalid_chart(chart: Any) -> None:
    with pytest.raises(ValueError, match="科目|类别"):
        general_ledger(_history(), B, C, chart=chart)


@pytest.mark.parametrize("value", [True, 0.01, "1", 0, -1, 2**63, 12000])
def test_invalid_opening_amount(value: Any) -> None:
    history = _history()
    item = history[A][0]
    item["lines"][0]["debit"] = value
    _seal(item)
    with pytest.raises(ValueError):
        general_ledger(history, B, C)


@pytest.mark.parametrize(
    "field,value,match",
    [
        ("book", "乙", "账套"),
        ("day", "2026-01-31", "月份"),
        ("id", True, "编号"),
        ("id", 1, "重复"),
        ("source", "opening:1", "重复"),
        ("source", "", "来源"),
        ("number", " 01", "凭证号"),
    ],
)
def test_invalid_identity(field: str, value: object, match: str) -> None:
    history = _history()
    item = history[B][0]
    item[field] = value
    _seal(item)
    with pytest.raises(ValueError, match=match):
        general_ledger(history, B, C)


def test_duplicate_number_category_drift_and_tampering() -> None:
    history = _history()
    history[B].append(_voucher(8, B + "-30", "other:2", "费用", "存款", 11))
    with pytest.raises(ValueError, match="重复"):
        general_ledger(history, B, C)
    history[B].pop()
    item = history[B][0]
    item["lines"][0]["kind"] = "成本"
    with pytest.raises(ValueError, match="摘要"):
        general_ledger(history, B, C)
    _seal(item)
    with pytest.raises(ValueError, match="类别"):
        general_ledger(history, B, C)


@pytest.mark.parametrize("data", [None, [], {"bad": []}, {A: None}, {B: [{}]}])
def test_invalid_structure(data: Any) -> None:
    with pytest.raises(ValueError):
        general_ledger(data, B, C)
