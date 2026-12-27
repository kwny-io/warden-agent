"""模拟部门预算及已入账费用。只核验预算重放，不替代外部复核。"""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance import journal_controls as controls
from warden_agent.finance import journal_store as store
from warden_agent.finance.budget import plan_budget
from warden_agent.finance.rule_engine import evaluate_rules, example_policy
from warden_agent.finance.verified_history import verified_history

type Row = dict[str, Any]
DEC = "2026-12"
JAN = "2027-01"
DAY = DEC + "-01"
END = JAN + "-31"


def _event(code: str, action: str, amount: int, **extra: Any) -> Row:
    return {
        "id": code,
        "type": action,
        "day": DAY,
        "department": "研发部",
        "account": "差旅费",
        "period": DEC,
        "amount_fen": amount,
        **extra,
    }


def _run(*items: Row) -> Row:
    return plan_budget({"events": list(items)}, END)


def _set(**extra: Any) -> Row:
    return _event("B", "set", 10000, **extra)


def _execute(**extra: Any) -> Row:
    return _event("E", "execute", 3000, **{"voucher": DEC + "/记/1", **extra})


def test_partial_settlement_transfer_and_history() -> None:
    events = [
        _set(),
        _event("B2", "set", 0, period=JAN),
        _event("R", "reserve", 8000),
        _execute(reservation_id="R", day=DEC + "-02"),
        _event("F", "release", 1500, reservation_id="R", day=DEC + "-03"),
        _event("A", "adjust", 3500, day=DEC + "-04", to_period=JAN),
        _event("E2", "execute", 3500, day=DEC + "-05", voucher=DEC + "/2", reservation_id="R"),
        _event("E3", "execute", 3500, period=JAN, day=END, voucher=JAN + "/2"),
    ]
    config = {"events": events}
    original = deepcopy(config)
    report = plan_budget(config, END)
    assert config == original and not report["entries"] and not report["approvals"]
    assert report == _run(*reversed(events))
    assert json.loads(json.dumps(report, ensure_ascii=False, allow_nan=False)) == report
    a, b = report["balances"]
    assert a["budget_fen"] == a["executed_fen"] == 6500
    assert b["budget_fen"] == b["executed_fen"] == 3500
    assert a["out_fen"] == b["in_fen"] == 3500
    assert report["summary"]["budget_fen"] == report["summary"]["spent_fen"] == 10000
    assert report["summary"]["available_fen"] == report["summary"]["variance_fen"] == 0
    hold = report["reservations"][0]
    assert hold["remaining_fen"] == 0 and hold["executed_fen"] == 6500
    assert hold["released_fen"] == 1500
    trace = {r["id"]: r for r in report["trace"]}
    assert trace["E"]["remaining_fen"] == 5000
    assert trace["E"]["after"]["available_fen"] == trace["E"]["before"]["available_fen"] == 2000
    assert trace["A"]["before"]["available_fen"] == 3500
    assert trace["A"]["after"]["available_fen"] == 0
    assert trace["A"]["target_before"]["budget_fen"] == 0
    assert trace["A"]["target_after"]["budget_fen"] == 3500
    cut = plan_budget(config, DEC + "-03")
    assert cut == _run_at(events[:5], DEC + "-03")
    assert cut["summary"]["reserved_fen"] == 3500
    assert cut["summary"]["variance_fen"] == 7000


def _run_at(events: list[Row], day: str) -> Row:
    return plan_budget({"events": events}, day)


def test_approval_trace_and_no_offset_across_departments() -> None:
    items = [
        _set(),
        _event("B2", "set", 80000, department="后勤部"),
        _event("R", "reserve", 7001),
        _execute(),
        _event("E2", "execute", 1, day=DEC + "-02", voucher=DEC + "/2", reservation_id="R"),
    ]
    result = _run(*items)
    assert result["summary"]["available_fen"] == 79999
    assert result["summary"]["over_fen"] == result["summary"]["over_count"] == 1
    assert [r["id"] for r in result["approvals"]] == ["E", "E2"]
    for item in result["approvals"]:
        assert item["budget_fen"] == 10000 and item["spent_fen"] == 10001
        assert item["department"] == "研发部" and item["account"] == "差旅费"
        rule = evaluate_rules(example_policy(), item, as_of=item["day"])
        assert rule["action"] == "review"
    later = _run(*items, _event("F", "release", 7000, reservation_id="R", day=DEC + "-03"))
    assert later["summary"]["over_fen"] == 0
    assert later["approvals"] == result["approvals"]


def test_direct_over_budget_and_zero_limit() -> None:
    for e in (_event("R", "reserve", 3000), _execute()):
        report = _run(_event("B", "set", 0), e)
        assert report["approvals"][0]["over_fen"] == 3000
        assert report["trace"][-1]["needs_approval"]
        assert report["summary"]["approval_count"] == 1
        assert "approved" not in report["approvals"][0]


def test_bind_verified_expense_once_per_account() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        store.init_journal(db)
        controls.init_journal_controls(db)
        lines: list[Row] = [
            {"account": "差旅费", "kind": "费用", "debit": 2000, "credit": 0},
            {"account": "差旅费", "kind": "费用", "debit": 1000, "credit": 0},
            {"account": "交通费", "kind": "费用", "debit": 800, "credit": 0},
            {"account": "银行存款", "kind": "资产", "debit": 0, "credit": 3800},
        ]
        store.post_voucher(db, "模拟", DAY, "记/1", lines, "模拟单据")
        digest = store._hash(store.vouchers(db, "模拟", DEC))
        controls.record_journal(db, "模拟", DEC, digest, "甲", "maker", "post")
        history = verified_history(db, "模拟")
    items = [
        _set(),
        _event("B2", "set", 800, account="交通费"),
        _execute(),
        _event("E2", "execute", 800, account="交通费", voucher=DEC + "/记/1"),
    ]
    result = _run(*items)
    assert not result["entries"] and result["summary"]["executed_fen"] == 3800
    for record in result["trace"]:
        if record["type"] == "execute":
            row = history[DEC][0]
            assert record["day"] == row["day"]
            assert record["voucher"] == f"{DEC}/{row['number']}"
            assert (
                sum(line["debit"] for line in row["lines"] if line["account"] == record["account"])
                == record["amount_fen"]
            )
    with pytest.raises(ValueError, match="凭证"):
        _run(
            *items,
            _event("B3", "set", 8000, department="后勤部"),
            _event("E3", "execute", 3000, department="后勤部", voucher=DEC + "/记/1"),
        )


@pytest.mark.parametrize(
    "extra", [{"account": "交通费"}, {"department": "后勤部"}, {"period": JAN}]
)
def test_forbid_cross_scope(extra: Row) -> None:
    with pytest.raises(ValueError, match="占用"):
        _run(
            _set(),
            _event("B2", "set", 10000, **extra),
            _event("R", "reserve", 4500),
            _event("F", "release", 1, reservation_id="R", **extra),
        )


def test_reservation_not_reusable() -> None:
    base = [_set(), _event("R", "reserve", 3000)]
    for end in [
        [_event("F", "release", 3001, reservation_id="R")],
        [_event("F", "release", 1, reservation_id="R"), _execute(reservation_id="R")],
        [
            _execute(reservation_id="R"),
            _event("F", "release", 1, day=DEC + "-02", reservation_id="R"),
        ],
        [_execute(reservation_id="missing")],
        [
            _execute(reservation_id="R"),
            _event("X", "execute", 1, reservation_id="R", voucher=DEC + "/X"),
        ],
    ]:
        with pytest.raises(ValueError, match="占用"):
            _run(*base, *end)


def test_adjustment_cannot_spend_earmarked_money() -> None:
    items = [_set(), _event("R", "reserve", 7000), _event("B2", "set", 0, period=JAN)]
    for target, amount in [(DEC, 1), (JAN, 3001), ("2027-02", 1)]:
        with pytest.raises(ValueError):
            _run(*items, _event("A", "adjust", amount, day=DEC + "-02", to_period=target))


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.0, "1", None, 2**63])
def test_invalid_amounts(value: Any) -> None:
    with pytest.raises(ValueError):
        _run(_set(), _event("R", "reserve", value))


@pytest.mark.parametrize(
    "bad",
    [
        {"approved": True},
        {"approved": False},
        {"voucher": JAN + "/记1"},
        {"voucher": DEC + "/"},
        {"voucher": None},
        {"voucher": "错误"},
        {"voucher": DEC + "/ 1"},
        {"day": JAN + "-01"},
        {"day": "2026-02-29"},
        {"period": "2026-13"},
        {"period": "2026-1"},
        {"type": []},
        {"id": False},
        {"department": " 研发部"},
        {"account": 1},
        {"reservation_id": None},
    ],
)
def test_invalid_fields(bad: Row) -> None:
    with pytest.raises(ValueError):
        _run(_set(), {**_execute(), **bad})


def test_bad_config_history_and_order() -> None:
    for config in ({}, {"events": None}, {"events": [1]}, {"events": [], "approved": True}):
        with pytest.raises(ValueError):
            plan_budget(config, END)
    with pytest.raises(ValueError):
        plan_budget({"events": []}, "2026-13-01")
    assert plan_budget({"events": []}, END)["summary"]["event_count"] == 0
    with pytest.raises(ValueError, match="重复"):
        _run(_set(), _event("B", "reserve", 1))
    with pytest.raises(ValueError, match="重复"):
        _run(_set(), _event("B2", "set", 1))
    with pytest.raises(ValueError):
        _run(_execute(), _set(day=DEC + "-02"))
    with pytest.raises(ValueError):
        _run(_set(), _event("R", "reserve", 4000, day=DEC + "-02"), _execute(reservation_id="R"))


def test_large_integer_limit() -> None:
    limit = 2**63 - 1
    items = [_event("B", "set", limit), _event("R", "reserve", limit)]
    assert _run(*items)["summary"]["available_fen"] == 0
    with pytest.raises(ValueError, match="64"):
        _run(*items, _execute())
    with pytest.raises(ValueError, match="64"):
        _run(
            _event("B", "set", 1),
            _event("B2", "set", limit, period=JAN),
            _event("A", "adjust", 1, to_period=JAN),
        )
