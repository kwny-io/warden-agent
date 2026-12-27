"""模拟已入账凭证，核对跨年损益、现金直接法与三表追溯。"""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance import journal_controls as controls
from warden_agent.finance import journal_store as store
from warden_agent.finance.statements import statements
from warden_agent.finance.verified_history import History, verified_history

type Line = tuple[str, str, int]
type Entry = tuple[str, str, list[Line]]
A = "2025-12"
B = "2026-01"
C = "2026-02"
CASH = ["甲行", "乙行"]


def _history(*entries: Entry) -> History:
    with closing(sqlite3.connect(":memory:")) as db:
        store.init_journal(db)
        controls.init_journal_controls(db)
        for month, number, lines in entries:
            items: list[dict[str, Any]] = [
                {"account": n, "kind": k, "debit": max(0, v), "credit": max(0, -v)}
                for n, k, v in lines
            ]
            store.post_voucher(
                db, "模拟", month + "-13", number, items, f"模拟来源:{month}:{number}"
            )
        for m in sorted({v[0] for v in entries}):
            digest = store._hash(store.vouchers(db, "模拟", m))
            controls.record_journal(db, "模拟", m, digest, "甲", "maker", "post")
        return verified_history(db, "模拟")


@pytest.fixture
def history() -> History:
    return _history(
        ("2024-06", "1", [("甲行", "资产", 10000), ("资本", "权益", -10000)]),
        ("2025-03", "1", [("甲行", "资产", 3500), ("销售", "收入", -3500)]),
        (A, "1", [("甲行", "资产", -400), ("薪金", "费用", 400)]),
        (B, "1", [("乙行", "资产", 450), ("甲行", "资产", 50), ("销售", "收入", -500)]),
        (B, "2", [("甲行", "资产", -200), ("在制", "成本", 200)]),
        (B, "3", [("甲行", "资产", -301), ("乙行", "资产", 300), ("手续费", "费用", 1)]),
        (B, "4", [("乙行", "资产", -400), ("甲行", "资产", 400)]),
        (B, "5", [("设备", "资产", 700), ("应付", "负债", -700)]),
        (C, "1", [("甲行", "资产", 2000), ("短期借款", "负债", -2000)]),
        (C, "2", [("厂房", "资产", 700), ("甲行", "资产", -700)]),
        (C, "3", [("在制", "成本", -150), ("销售成本", "费用", 150)]),
        (C, "4", [("甲行", "资产", -99), ("销售", "收入", 99)]),
    )


def test_real_shape_cross_year(history: History) -> None:
    labels = {f"{m}/{n}": "经营" for m, n in [(A, "1"), (B, "1"), (B, "2"), (B, "3"), (C, "4")]}
    labels.update({C + "/1": "筹资", C + "/2": "投资"})
    original = deepcopy(history)
    report = statements(history, A, C, cash_accounts=CASH, classifications=labels)
    assert history == original and report["汇总"]["全部通过"]
    assert all(r["差额"] == 0 for r in report["勾稽"])
    assert report["汇总"]["本期凭证数"] == 10
    sheet = report["资产负债表"]
    assert sheet["期初"]["资产合计"] == 13500
    assert sheet["期初"]["本年损益"] == 3500
    end = sheet["期末"]
    assert end["以前年度损益"] == 3100
    assert end["本年损益"] == 250
    assert end["未结转成本"] == 50
    assert end["负债合计"] == 2700
    assert end["资产合计"] == end["负债和权益合计"] == 16050
    profit = report["利润表"]
    assert profit["收入"] == 401 and profit["费用"] == 551 and profit["净利润"] == -150
    assert [r["净利润"] for r in profit["分年"]] == [-400, 250]
    flow = report["现金流量表"]
    assert flow["期初现金"] == 13500 and flow["期末现金"] == 14600
    assert flow["现金净增加额"] == 1100 and flow["内部互转"] == 700
    assert flow["经营"]["流入"] == 500 and flow["经营"]["流出"] == 700
    assert flow["投资"]["流出"] == 700 and flow["筹资"]["流入"] == 2000
    assert flow["经营"]["凭证"] == [A + "/1", B + "/1", B + "/2", B + "/3", C + "/4"]
    trace = report["凭证追溯"]
    assert len(trace) == 12 and trace[B + "/3"]["voucher_id"] == history[B][2]["id"]
    assert trace[B + "/3"]["分录"][2]["debit"] == 1
    assert trace[A + "/1"]["凭证摘要"] == history[A][0]["digest"]
    assert "模拟来源" not in json.dumps(report, ensure_ascii=False)
    for row in sheet["明细"] + profit["明细"]:
        lines = [
            item
            for ref in row["本期凭证"]
            for item in trace[ref]["分录"]
            if item["account"] == row["科目"]
        ]
        assert row["借方"] == sum(item["debit"] for item in lines)
        assert row["贷方"] == sum(item["credit"] for item in lines)
    shuffled = {m: list(reversed(rows)) for m, rows in reversed(history.items())}
    assert statements(shuffled, A, C, cash_accounts=CASH[::-1], classifications=labels) == report


def test_cutoff_and_missing_labels(history: History) -> None:
    report = statements(history, B, B, cash_accounts=CASH)
    assert not report["汇总"]["全部通过"]
    assert report["资产负债表"]["期初"]["以前年度损益"] == 3100
    assert report["利润表"]["净利润"] == 499
    pending = report["现金流量表"]["未分类"]
    assert pending["流入"] == 500 and pending["流出"] == 201
    assert pending["凭证"] == [B + "/1", B + "/2", B + "/3"]
    history[C][0].clear()
    assert statements(history, B, B, cash_accounts=CASH) == report


def test_balanced_unclassified_is_not_pass() -> None:
    history = _history(
        (A, "收", [("甲行", "资产", 100), ("销售", "收入", -100)]),
        (A, "付", [("甲行", "资产", -100), ("费用", "费用", 100)]),
    )
    report = statements(history, A, A, cash_accounts=["甲行"])
    assert report["现金流量表"]["未分类"]["净额"] == 0
    assert len(report["待复核"]) == 2 and not report["汇总"]["全部通过"]


@pytest.mark.parametrize("net", [0, 15])
def test_two_sided_mixed_requires_split(net: int) -> None:
    history = _history(
        (
            B,
            "复/1",
            [
                ("甲行", "资产", 100 + net),
                ("乙行", "资产", -100),
                ("费用", "费用", 60),
                ("收入", "收入", -60 - net),
            ],
        )
    )
    report = statements(history, B, B, cash_accounts=CASH, classifications={B + "/复/1": "经营"})
    flow = report["现金流量表"]
    assert flow["经营"]["净额"] == net
    assert flow["内部互转"] == 40 and flow["待拆分双向金额"] == 60
    assert flow["流入"] == net and flow["流出"] == 0
    assert report["待复核"] and not report["汇总"]["全部通过"]


def test_transfer_and_one_sided_extra(history: History) -> None:
    report = statements(history, B, B, cash_accounts=CASH)
    flows = report["现金流量表"]["明细"]
    assert flows[2]["流出"] == 1 and flows[2]["内部互转"] == 300
    assert flows[3]["分类"] == "内部互转" and flows[3]["流入"] == flows[3]["流出"] == 0
    history = _history(
        (A, "收", [("乙行", "资产", 130), ("甲行", "资产", -100), ("收入", "收入", -30)])
    )
    report = statements(history, A, A, cash_accounts=CASH, classifications={A + "/收": "经营"})
    assert report["现金流量表"]["经营"]["流入"] == 30
    assert report["现金流量表"]["内部互转"] == 100 and report["汇总"]["全部通过"]


def test_no_data_or_unknown_cash(history: History) -> None:
    for rows in ({}, history):
        report = statements(rows, A, B, cash_accounts=["未知"])
        assert report["待复核"] and not report["汇总"]["全部通过"]


@pytest.mark.parametrize("cash", [[], ["甲行", "甲行"], ["甲行 "], ["销售"], ["在制"]])
def test_cash_config(history: History, cash: list[str]) -> None:
    with pytest.raises(ValueError):
        statements(history, A, B, cash_accounts=cash)


@pytest.mark.parametrize(
    "mapping", [{A + "/1": "其他"}, {A + "/": "经营"}, {"2025-13/1": "经营"}, {B + "/未知": "投资"}]
)
def test_bad_mapping(history: History, mapping: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        statements(history, A, B, cash_accounts=CASH, classifications=mapping)


@pytest.mark.parametrize("issue", ["book", "number", "id", "day", "kind", "debit", "cent"])
def test_refuse_invalid_history(history: History, issue: str) -> None:
    row = history[B][1]
    if issue in ("book", "number", "id", "day"):
        row[issue] = {
            "book": "别处",
            "number": "1",
            "id": history[A][0]["id"],
            "day": "2025-12-30",
        }[issue]
    elif issue == "kind":
        row["lines"][0]["kind"] = "权益"
    elif issue == "cent":
        row["lines"][1]["debit"] += 1
    else:
        row["lines"][1]["debit"] = 200.0
    with pytest.raises(ValueError):
        statements(history, A, B, cash_accounts=CASH)


@pytest.mark.parametrize(("start", "end"), [(B, A), ("2025-1", A), (A, "2026-13")])
def test_bad_dates(start: str, end: str) -> None:
    with pytest.raises(ValueError):
        statements({}, start, end, cash_accounts=CASH)


def test_trace_cannot_substitute_balanced_voucher(history: History) -> None:
    lines = history[A][0]["lines"]
    lines[0]["credit"] += 1
    lines[1]["debit"] += 1
    with pytest.raises(ValueError, match="摘要"):
        statements(history, A, B, cash_accounts=CASH)


def test_exact_large_amount_and_no_cash_this_period() -> None:
    value = 2**60 + 1
    history = _history(
        (A, "1", [("甲行", "资产", value), ("实收资本", "权益", -value)]),
        (B, "1", [("应收", "资产", 29), ("销售", "收入", -29)]),
    )
    report = statements(history, B, B, cash_accounts=["甲行"])
    assert report["资产负债表"]["期末"]["资产合计"] == value + 29
    assert report["利润表"]["净利润"] == 29
    assert report["现金流量表"]["期初现金"] == report["现金流量表"]["期末现金"] == value
    assert report["汇总"]["全部通过"]
