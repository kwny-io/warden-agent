"""临时内存账套验证 F801。所有资料均为模拟数据。"""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance import journal_controls as controls
from warden_agent.finance import journal_store as store
from warden_agent.finance.organization import consolidate, validate_org
from warden_agent.finance.verified_history import History, verified_history

type Row = dict[str, Any]
type Line = tuple[str, str, int]
type Entry = tuple[str, str, list[Line]]
A = "2025-12"
B = "2026-01"
C = "2026-02"


@pytest.fixture
def org() -> Row:
    return {
        "book": "甲",
        "version": 1,
        "name": "模拟甲",
        "currency": "CNY",
        "start": B,
        "end": C,
        "departments": [{"id": "D", "name": "研发", "parent": "H"}, {"id": "H", "name": "总部"}],
        "positions": [{"id": "P", "name": "工程师", "department": "D"}],
        "people": [
            {"id": "E", "name": "测试员工", "position": "P", "department": "D", "start": A + "-01"}
        ],
        "salaries": [
            {"id": "S1", "person": "E", "base_fen": 123456, "start": A + "-01", "end": A + "-31"},
            {"id": "S2", "person": "E", "base_fen": 234567, "start": B + "-01"},
        ],
    }


def test_snapshot(org: Row) -> None:
    original = deepcopy(org)
    report = validate_org(org, "甲")
    assert org == original and report["version"] == 1 and report["book"] == "甲"
    assert report["summary"] == {"departments": 2, "positions": 1, "people": 1, "salaries": 2}
    raw = json.dumps(report, ensure_ascii=False)
    assert "测试员工" not in raw and "base_fen" not in raw
    org["departments"].reverse()
    org["salaries"].reverse()
    assert validate_org(org, "甲") == report
    org["salaries"][0]["base_fen"] += 1
    assert report["digest"] != validate_org(org, "甲")["digest"]
    with pytest.raises(ValueError, match="账套"):
        validate_org(org, "乙")


@pytest.mark.parametrize(
    "key,value",
    [
        ("version", True),
        ("version", 1.0),
        ("version", 0),
        ("currency", "cny"),
        ("start", "2026-13"),
        ("end", A),
        ("departments", []),
        ("positions", None),
        ("approved", True),
    ],
)
def test_org_shape(org: Row, key: str, value: Any) -> None:
    with pytest.raises(ValueError):
        validate_org({**org, key: value}, "甲")


@pytest.mark.parametrize("table", ["departments", "positions", "people", "salaries"])
def test_duplicate_identity(org: Row, table: str) -> None:
    org[table].append(org[table][0].copy())
    with pytest.raises(ValueError, match="重复"):
        validate_org(org, "甲")


@pytest.mark.parametrize(
    "table,index,field,value",
    [
        ("departments", 1, "parent", "D"),
        ("departments", 0, "parent", "D"),
        ("departments", 0, "parent", "?"),
        ("positions", 0, "department", "?"),
        ("people", 0, "department", "H"),
        ("people", 0, "position", "?"),
        ("people", 0, "end", A + "-31"),
        ("salaries", 0, "start", "2025-11-30"),
        ("salaries", 1, "start", A + "-31"),
        ("salaries", 0, "end", "2025-11-30"),
        ("salaries", 0, "person", "?"),
        ("salaries", 0, "base_fen", False),
        ("salaries", 0, "base_fen", 1.0),
        ("salaries", 0, "base_fen", -1),
    ],
)
def test_reject_broken_structure(org: Row, table: str, index: int, field: str, value: Any) -> None:
    org[table][index][field] = value
    with pytest.raises(ValueError):
        validate_org(org, "甲")


def _history(book: str, *entries: Entry) -> History:
    with closing(sqlite3.connect(":memory:")) as db:
        store.init_journal(db)
        controls.init_journal_controls(db)
        for m, number, lines in entries:
            rows: list[Row] = [
                {
                    "account": account,
                    "kind": kind,
                    "debit": max(amount, 0),
                    "credit": max(-amount, 0),
                }
                for account, kind, amount in lines
            ]
            store.post_voucher(db, book, m + "-05", number, rows, f"模拟来源:{m}:{number}")
        for month in sorted({m for m, _, _ in entries}):
            digest = store._hash(store.vouchers(db, book, month))
            controls.record_journal(db, book, month, digest, "模拟制单", "maker", "post")
        return verified_history(db, book)


@pytest.fixture
def histories() -> dict[str, History]:
    return {
        "甲": _history(
            "甲",
            (A, "1", [("银行存款", "资产", 1000), ("资本", "权益", -1000)]),
            (B, "1", [("应收乙", "资产", 700), ("服务收入", "收入", -700)]),
            (C, "1", [("银行存款", "资产", 99), ("借款", "负债", -99)]),
        ),
        "乙": _history(
            "乙",
            (A, "1", [("现金", "资产", 200), ("资本", "权益", -200)]),
            (B, "1", [("研发费用", "费用", 100), ("应付甲", "负债", -100)]),
        ),
    }


@pytest.fixture
def cfg() -> Row:
    return {
        "currency": "CNY",
        "books": {
            "甲": {"currency": "CNY", "rate_num": 1, "rate_den": 1},
            "乙": {
                "currency": "USD",
                "rate_num": 7,
                "rate_den": 1,
                "accounts": {"现金": "银行存款", "应付甲": "内部应付"},
            },
        },
        "eliminations": [
            {
                "id": "X1",
                "receivable": {"book": "甲", "account": "应收乙"},
                "payable": {"book": "乙", "account": "应付甲"},
                "amount_fen": 700,
            }
        ],
    }


def test_consolidate_verified(histories: dict[str, History], cfg: Row) -> None:
    before = deepcopy((histories, cfg))
    plan = consolidate(histories, B, B, cfg)
    assert before == (histories, cfg)
    trial = plan["trial"]
    assert trial["balanced"] and trial["opening_debit_fen"] == trial["opening_credit_fen"] == 2400
    assert trial["debit_fen"] == trial["credit_fen"] == 1400
    assert trial["elimination_debit_fen"] == trial["elimination_credit_fen"] == 700
    assert trial["closing_debit_fen"] == trial["closing_credit_fen"] == 3100
    totals = plan["summary"]
    assert totals["voucher_count"] == 2 and totals["eliminated_fen"] == 700
    assert totals["assets_fen"] == totals["equity_fen"] == 2400 and totals["liabilities_fen"] == 0
    assert totals["profit_fen"] == 0 and totals["income_fen"] == totals["expense_fen"] == 700
    mapped = {r["account"]: r for r in plan["accounts"]}
    assert mapped["银行存款"]["closing_fen"] == 2400
    assert mapped["内部应付"]["before_elimination_fen"] == -700
    assert mapped["应收乙"]["closing_fen"] == mapped["内部应付"]["closing_fen"] == 0
    assert plan["eliminations"][0]["payable"]["group_account"] == "内部应付"
    assert "模拟来源" not in json.dumps(plan, ensure_ascii=False)
    assert json.loads(json.dumps(plan)) == plan
    histories["甲"][C][0].clear()
    assert plan == consolidate(dict(reversed(histories.items())), B, B, cfg)
    cfg["eliminations"] = []
    unadjusted = consolidate(histories, B, B, cfg)["summary"]
    assert unadjusted["assets_fen"] == 3100 and unadjusted["liabilities_fen"] == 700


def test_rounding_and_integer_precision() -> None:
    value = 2**60 + 1
    history = _history(
        "外",
        (A, "1", [("A", "资产", 1), ("B", "资产", 1), ("资本", "权益", -2)]),
        (B, "1", [("A", "资产", value), ("B", "资产", 1), ("收入", "收入", -value - 1)]),
    )
    cfg = {"currency": "CNY", "books": {"外": {"currency": "USD", "rate_num": 1, "rate_den": 2}}}
    report = consolidate({"外": history}, B, B, cfg)
    rows = {row["account"]: row for row in report["accounts"]}
    assert rows["A"]["opening_fen"] == 1 and rows["B"]["opening_fen"] == 0
    assert rows["A"]["debit_fen"] == (value + 1) // 2 and rows["B"]["debit_fen"] == 0
    assert report["trial"]["balanced"]
    assert report["summary"]["assets_fen"] == (value + 1) // 2 + 1


@pytest.mark.parametrize("value", [False, 1.0, 0, -1, 2**63, "7"])
def test_invalid_rate(histories: dict[str, History], cfg: Row, value: Any) -> None:
    cfg["books"]["乙"]["rate_num"] = value
    with pytest.raises(ValueError):
        consolidate(histories, B, B, cfg)


@pytest.mark.parametrize(
    "bad", ["range", "unknown", "swapped", "kind", "digest", "duplicate", "rate", "local"]
)
def test_scope(histories: dict[str, History], cfg: Row, bad: str) -> None:
    if bad == "unknown":
        histories["丙"] = {}
    elif bad == "swapped":
        histories["乙"] = histories["甲"]
    elif bad == "kind":
        cfg["books"]["乙"]["accounts"]["应付甲"] = "银行存款"
    elif bad == "digest":
        histories["乙"][B][0]["lines"][0]["debit"] += 1
        histories["乙"][B][0]["lines"][1]["credit"] += 1
    elif bad == "duplicate":
        histories["乙"][B].append(histories["乙"][B][0])
    elif bad == "rate":
        cfg["books"]["甲"]["rate_den"] = 2
    elif bad == "local":
        cfg["books"]["甲"]["accounts"] = {"缺失": "银行存款"}
    with pytest.raises(ValueError):
        consolidate(histories, C if bad == "range" else B, B, cfg)


@pytest.mark.parametrize("value", [True, 700.0, 699, 701, -1, 0])
def test_elimination_amount(histories: dict[str, History], cfg: Row, value: Any) -> None:
    cfg["eliminations"][0]["amount_fen"] = value
    with pytest.raises(ValueError):
        consolidate(histories, B, B, cfg)


@pytest.mark.parametrize("bad", ["duplicate", "reuse", "self", "swapped", "group", "unknown"])
def test_elimination_scope(histories: dict[str, History], cfg: Row, bad: str) -> None:
    item = cfg["eliminations"][0]
    if bad in ("duplicate", "reuse"):
        cfg["eliminations"].append({**item, "id": "X1" if bad == "duplicate" else "X2"})
    elif bad == "self":
        item["receivable"] = {"book": "乙", "account": "现金"}
    elif bad == "swapped":
        item["receivable"], item["payable"] = item["payable"], item["receivable"]
    elif bad == "group":
        item["payable"]["account"] = "内部应付"
    else:
        item["payable"]["book"] = "丙"
    with pytest.raises(ValueError):
        consolidate(histories, B, B, cfg)


def test_split_across_two_counterparties() -> None:
    histories = {
        "甲": _history("甲", (B, "1", [("内部应收", "资产", 101), ("收入", "收入", -101)])),
        "乙": _history("乙", (B, "1", [("费用", "费用", 60), ("应付甲", "负债", -60)])),
        "丙": _history("丙", (B, "1", [("费用", "费用", 41), ("应付甲", "负债", -41)])),
    }
    cfg: Row = {
        "currency": "CNY",
        "books": {b: {"currency": "CNY", "rate_num": 1, "rate_den": 1} for b in histories},
        "eliminations": [
            {
                "id": b,
                "amount_fen": amount,
                "receivable": {"book": "甲", "account": "内部应收"},
                "payable": {"book": b, "account": "应付甲"},
            }
            for b, amount in (("乙", 60), ("丙", 41))
        ],
    }
    result = consolidate(histories, B, B, cfg)
    assert result["summary"]["eliminated_fen"] == 101
    assert result["summary"]["assets_fen"] == result["summary"]["liabilities_fen"] == 0
    cfg["eliminations"].reverse()
    assert result == consolidate(histories, B, B, cfg)
    cfg["eliminations"].pop()
    with pytest.raises(ValueError, match="余额"):
        consolidate(histories, B, B, cfg)


def test_half_fen_at_column_total() -> None:
    history = _history("子", (B, "1", [("在制", "成本", 1), ("应付", "负债", -1)]))
    cfg = {"currency": "CNY", "books": {"子": {"currency": "USD", "rate_num": 1, "rate_den": 2}}}
    plan = consolidate({"子": history}, B, B, cfg)
    assert plan["trial"]["debit_fen"] == plan["trial"]["credit_fen"] == 1
    assert plan["summary"]["assets_fen"] == plan["summary"]["liabilities_fen"] == 1
    assert plan["summary"]["unclosed_cost_fen"] == 1 and plan["summary"]["profit_fen"] == 0
