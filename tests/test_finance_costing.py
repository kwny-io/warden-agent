"""F901。仅使用模拟成本事件和内存账套。"""

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance import journal_controls as controls
from warden_agent.finance import journal_store as store
from warden_agent.finance.costing import plan_cost
from warden_agent.finance.general_ledger import general_ledger
from warden_agent.finance.verified_history import verified_history

type Data = dict[str, Any]
DEC = "2025-12-31"
JAN = "2026-01-01"


def _event(key: str, kind: str, day: str = DEC, **fields: Any) -> Data:
    return {"id": key, "day": day, "type": kind, **fields}


def _plan(*events: Data, day: str = JAN) -> Data:
    return plan_cost({"events": list(events)}, day)


def _sample() -> list[Data]:
    return [
        _event("P", "purchase", sku="M", qty=10, amount=1001),
        _event("I", "issue", sku="M", qty=6, order="A"),
        _event("L", "pool", pool="人工", amount=101),
        _event("A", "allocate", pool="人工", targets={"order:A": 2, "order:B": 1}),
        _event("F", "finish", JAN, order="A", sku="F", qty=2),
        _event("S", "sale", JAN, sku="F", qty=1, amount=500),
    ]


def test_cross_year_and_journal() -> None:
    events = _sample()
    before = deepcopy(events)
    report = _plan(*events)
    assert before == events
    assert json.loads(json.dumps(report, allow_nan=False)) == report
    assert report["summary"] == {
        "purchases": 1001,
        "pool_cost": 101,
        "raw_materials": 400,
        "finished_goods": 334,
        "inventory": 734,
        "wip": 34,
        "pools": 0,
        "revenue": 500,
        "cogs": 334,
        "gross_profit": 166,
        "difference": 0,
        "balanced": True,
    }
    assert report["wip"] == [
        {"order": "A", "opening": 668, "added": 0, "transferred": 668, "amount": 0},
        {"order": "B", "opening": 34, "added": 0, "transferred": 0, "amount": 34},
    ]
    assert [r["cost"] for r in report["movements"]] == [1001, 601, 668, 334]
    assert report["sales"][0]["gross_profit"] == 166
    assert len(report["entries"]) == len(events)

    with closing(sqlite3.connect(":memory:")) as db:
        store.init_journal(db)
        controls.init_journal_controls(db)
        for event, entry in zip(events, report["entries"], strict=True):
            assert entry.keys() == {"day", "number", "source", "lines", "flow"}
            assert entry["number"] == f"COST-{event['id']}"
            assert entry["source"] == f"cost:{event['id']}"
            assert entry["flow"] == "经营" and entry["day"] == event["day"]
            assert not (store._kinds(entry["lines"]).keys() & {"工资费用", "应付职工薪酬"})
            args = ("测试", entry["day"], entry["number"], entry["lines"], entry["source"])
            key, created = store.post_voucher(db, *args)
            assert created and store.post_voucher(db, *args) == (key, False)
        for month in ("2025-12", "2026-01"):
            digest = store._hash(store.vouchers(db, "测试", month))
            controls.record_journal(db, "测试", month, digest, "甲", "maker", "post")
        result = general_ledger(verified_history(db, "测试"), "2026-01", "2026-01")
    rows = {r["科目"]: r for r in result["总账"]}
    assert result["试算平衡"]["平衡"]
    assert rows["银行存款"]["期末余额"] == -602
    assert rows["生产成本"]["期初余额"] == 702
    assert rows["生产成本"]["期末余额"] == 34
    assert rows["主营业务成本"]["借方发生"] == 334
    assert rows["主营业务收入"]["贷方发生"] == 500
    assert rows["主营业务成本"]["类别"] == "费用"


def test_history_prefix_and_append_same_day() -> None:
    events = _sample()
    earlier = _plan(*events, day=DEC)
    assert earlier == _plan(*events[:4], day=DEC)
    assert earlier["summary"]["wip"] == 702
    assert earlier["entries"] == _plan(*events)["entries"][:4]
    extra = _event("000", "sale", JAN, sku="F", qty=1, amount=300)
    after = _plan(*events, extra)
    assert after["entries"][:-1] == _plan(*events)["entries"]
    assert after["summary"]["finished_goods"] == 0
    assert after["sales"][-1]["gross_profit"] == -34
    assert not _plan(*events, day="2025-12-30")["entries"]
    # 未来业务的库存校验不污染历史报表。
    too_many = _event("more", "sale", JAN, sku="F", qty=2, amount=10)
    assert _plan(*events, too_many, day=DEC) == earlier
    with pytest.raises(ValueError, match="库存"):
        _plan(*events, too_many)


def test_multiple_pools_largest_remainders_and_stable_ties() -> None:
    events = [
        _event("1", "pool", pool="制造费用", amount=101),
        _event("2", "allocate", pool="制造费用", targets={"pool:人工": 2, "order:A": 1}),
        _event("3", "pool", pool="人工", amount=34),
        _event(
            "4",
            "allocate",
            JAN,
            pool="人工",
            amount=100,
            targets={"order:C": 1, "order:B": 1, "order:A": 1},
        ),
        _event("5", "allocate", JAN, pool="人工", targets={"order:C": 1, "order:B": 1}),
    ]
    partial = _plan(*events[:-1])
    assert partial["summary"]["pools"] == 1
    assert partial["summary"]["pool_cost"] == 135
    report = _plan(*events)
    assert report["summary"]["wip"] == 135
    assert report["summary"]["pools"] == 0
    assert {r["order"]: r["amount"] for r in report["wip"]} == {"A": 68, "B": 34, "C": 33}
    labor = next(r for r in report["pools"] if r["pool"] == "人工")
    assert labor["opening"] == labor["transferred"] == 101
    shares = report["allocations"]
    assert [r["amount"] for r in shares] == [34, 67, 34, 33, 33, 1, 0]
    assert [r["extra"] for r in shares] == [1, 0, 1, 0, 0, 1, 0]
    for event in events:
        if "targets" in event:
            event["targets"] = dict(reversed(event["targets"].items()))
    assert _plan(*events) == report


def test_weighted_average_partial_finish_and_next_stage() -> None:
    events = [
        _event("1", "purchase", sku="M", qty=3, amount=100),
        _event("2", "issue", sku="M", qty=1, order="A"),
        _event("3", "purchase", sku="M", qty=1, amount=34),
        _event("4", "issue", sku="M", qty=2, order="A"),
        _event("5", "finish", sku="半成品", qty=1, order="A", amount=30),
        _event("6", "finish", sku="半成品", qty=2, order="A"),
        _event("7", "issue", sku="半成品", qty=2, order="B"),
        _event("8", "finish", sku="成品", qty=1, order="B"),
        _event("9", "sale", sku="成品", qty=1, amount=80),
    ]
    report = _plan(*events)
    assert [m["cost"] for m in report["movements"]] == [100, 33, 34, 67, 30, 70, 67, 67, 67]
    assert report["summary"]["gross_profit"] == 13
    assert report["summary"]["wip"] == 0
    stocks = {i["sku"]: (i["qty"], i["cost"]) for i in report["inventory"]}
    assert stocks == {"M": (1, 34), "半成品": (1, 33), "成品": (0, 0)}
    assert _plan(*events[:5])["summary"]["wip"] == 70


def test_sub_cent_issues_and_clearance() -> None:
    report = _plan(
        _event("1", "purchase", sku="M", qty=4, amount=1),
        _event("2", "issue", sku="M", qty=1, order="A"),
        _event("3", "sale", sku="M", qty=2, amount=2),
        _event("4", "sale", sku="M", qty=1, amount=1),
    )
    assert [m["cost"] for m in report["movements"]] == [1, 0, 1, 0]
    assert [e["number"] for e in report["entries"]] == ["COST-1", "COST-3", "COST-4"]
    assert len(report["entries"][-1]["lines"]) == 2
    assert report["inventory"][0]["qty"] == report["inventory"][0]["cost"] == 0
    assert report["summary"]["cogs"] == 1


def test_large_integer_arithmetic_and_half_up() -> None:
    limit = 2**63 - 1
    report = _plan(
        _event("p", "purchase", sku="M", qty=2, amount=limit),
        _event("s", "sale", sku="M", qty=1, amount=limit),
    )
    assert report["summary"]["cogs"] == 2**62
    assert report["summary"]["inventory"] == 2**62 - 1


@pytest.mark.parametrize("value", [None, False, True, 1.0, "1", -1, 0, 2**63])
@pytest.mark.parametrize("field", ["amount", "qty", "weight"])
def test_reject_invalid_numbers(value: Any, field: str) -> None:
    events = _sample()
    if field == "weight":
        events[3]["targets"]["order:A"] = value
    else:
        events[0][field] = value
    with pytest.raises(ValueError, match="正整数"):
        _plan(*events)


@pytest.mark.parametrize(
    "event",
    [
        _event("P", "purchase", JAN, sku="M", qty=1, amount=1),
        _event("x", "issue", JAN, sku="M", qty=5, order="A"),
        _event("x", "issue", JAN, sku="N", qty=1, order="A"),
        _event("x", "sale", JAN, sku="F", qty=2, amount=11),
        _event("x", "finish", JAN, sku="F", qty=1, order="B", amount=35),
        _event("x", "finish", JAN, sku="M", qty=1, order="B"),
        _event("x", "finish", JAN, sku="F", qty=1, order="A"),
        _event("x", "allocate", JAN, pool="人工", targets={"order:A": 1}),
        _event("x", "pool", DEC, pool="人工", amount=8),
    ],
)
def test_reject_invalid_transfers_and_retroactive_append(event: Data) -> None:
    with pytest.raises(ValueError):
        _plan(*_sample(), event)


@pytest.mark.parametrize(
    "target",
    [{}, [], None, {"pool:人工": 1}, {"foo": 1}, {"order:": 2}, {"order:a:b": 1}, {1: 1}],
)
def test_reject_invalid_targets(target: Any) -> None:
    events = _sample()
    events[3]["targets"] = target
    with pytest.raises(ValueError):
        _plan(*events)


def test_reject_pool_overdraft_and_bad_cutoff() -> None:
    events = _sample()
    events[3]["amount"] = 102
    with pytest.raises(ValueError, match="余额不足"):
        _plan(*events)
    with pytest.raises(ValueError, match="日期"):
        _plan(day="2026-02-29")


@pytest.mark.parametrize(
    "config",
    [
        {},
        None,
        {"events": None},
        {"events": [], "unknown": 1},
        {"events": [[]]},
        {"events": [{"id": "A"}]},
        {"events": [_event("a", "other")]},
        {"events": [_event("a", "pool", amount=3)]},
        {"events": [_event(" a", "pool", pool="人工", amount=3)]},
        {"events": [_event("a", "pool", pool="人工", amount=3, extra=True)]},
        {"events": [_event("a", "pool", "2026-02-29", pool="人工", amount=3)]},
    ],
)
def test_reject_invalid_config(config: Any) -> None:
    with pytest.raises(ValueError):
        plan_cost(config, JAN)
