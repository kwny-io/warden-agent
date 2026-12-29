"""模拟库存的仓批隔离、分币、跨月及业务单据校验。"""

import json
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance.inventory import inventory, inventory_example

type Data = dict[str, Any]
DAY = "2026-09-30"
A: Data = {"warehouse": "A", "sku": "M", "batch": "001", "day": DAY}
BUY: Data = {**A, "id": "P", "type": "purchase", "qty": 3, "amount": 1}
ISSUE: Data = {**A, "id": "I", "type": "issue", "qty": 3, "order": "W"}
FINISH: Data = {**A, "id": "F", "type": "finish", "qty": 1, "order": "W", "sku": "F"}
SALE: Data = {**A, "id": "S", "type": "sale", "qty": 3, "amount": 5}
RET: Data = {**A, "id": "R", "type": "return", "qty": 1, "source": "I"}


def run(*events: Data) -> Data:
    return inventory({"events": list(events)}, DAY)


def test_report_reconciles_to_movements_and_replays_without_mutation() -> None:
    cfg = inventory_example()
    original = deepcopy(cfg)
    result = inventory(cfg, DAY)
    assert result == json.loads(json.dumps(result, allow_nan=False))
    assert cfg == original == inventory_example()
    assert "entries" not in result
    assert result["summary"] == {
        "purchases": 1601,
        "purchase_returns": 100,
        "purchase_return_cost": 100,
        "purchase_variance": 0,
        "inventory": 1206,
        "wip": 0,
        "count_gain": 105,
        "count_loss": 100,
        "revenue": 500,
        "cogs": 300,
        "gross_profit": 200,
        "balanced": True,
        "difference": 0,
    }
    assert result["warehouses"] == [
        {"warehouse": "A", "cost": 901},
        {"warehouse": "B", "cost": 305},
    ]
    assert [(r["qty"], r["cost"]) for r in result["inventory"]] == [
        (1, 301),
        (3, 300),
        (3, 300),
        (3, 305),
    ]
    assert [(r["difference_qty"], r["difference_cost"]) for r in result["counts"]] == [
        (-1, -100),
        (1, 105),
    ]
    assert [r["cost"] for r in result["movements"] if r["id"] == "T"] == [-200, 200]
    assert result["orders"][0]["materials"] == {"M": 4, "P": 2}
    assert result["orders"][0]["finished_cost"] == 601
    assert sum(row["cost"] for row in result["movements"]) == 1206


def test_cutoff_and_month_opening() -> None:
    cfg = inventory_example()
    assert not inventory(cfg, "2026-08-31")["inventory"]
    partial = inventory(cfg, "2026-09-03")
    assert partial["summary"]["wip"] == 901
    assert partial["summary"]["inventory"] == 700
    assert not partial["sales"]
    assert inventory(cfg, "2026-09-04")["summary"]["wip"] == 601
    october = inventory(cfg, "2026-10-01")
    for row in october["inventory"]:
        assert (row["opening_qty"], row["opening_cost"]) == (row["qty"], row["cost"])
    assert inventory(cfg, DAY)["movements"][: len(partial["movements"])] == partial["movements"]


def test_partial_returns_resolve_cents_and_cannot_reuse_origin() -> None:
    returns = [{**RET, "id": str(i)} for i in range(3)]
    report = run(BUY, ISSUE, *returns)
    assert [r["cost"] for r in report["movements"][-3:]] == [0, 1, 0]
    assert report["summary"]["inventory"] == 1 and report["summary"]["wip"] == 0
    with pytest.raises(ValueError, match="超过"):
        run(BUY, ISSUE, *returns, RET)
    reversal = [{**r, "type": "sale_return", "source": "S"} for r in returns]
    report = run(BUY, SALE, *reversal)
    assert [(r["revenue"], r["cost"]) for r in report["sales"]] == [
        (5, 1),
        (-2, 0),
        (-1, -1),
        (-2, 0),
    ]
    assert report["summary"]["gross_profit"] == report["summary"]["cogs"] == 0
    with pytest.raises(ValueError, match="超过"):
        run(BUY, SALE, *reversal, {**reversal[0], "id": "extra"})


def test_price_variance_and_partial_purchase_refunds() -> None:
    mixed = {**BUY, "id": "P2", "amount": 11}
    refunds = [{**RET, "type": "purchase_return", "source": "P", "id": str(i)} for i in range(3)]
    result = run(BUY, mixed, *refunds)["summary"]
    assert result["inventory"] == 6 and result["purchase_returns"] == 1
    assert result["purchase_return_cost"] == 6 and result["purchase_variance"] == -5
    with pytest.raises(ValueError, match="超过"):
        run(BUY, mixed, *refunds, {**refunds[0], "id": "extra"})


def test_split_bom_and_actual_return_match_one_batch() -> None:
    cfg = inventory_example()
    events = cfg["events"][:4]
    events.insert(1, {**events[0], "batch": "M2", "id": "M2-IN", "qty": 2, "amount": 450})
    allocations = events[-1]["allocations"]
    allocations[0]["qty"] = 4
    allocations.append({"sku": "M", "batch": "M2", "qty": 2})
    cfg["events"] = [*events, {**cfg["events"][4], "batch": "M2"}]
    report = inventory(cfg, DAY)
    assert report["orders"][0]["returned"] == 450
    assert report["orders"][0]["materials"] == {"M": 4, "P": 3}
    cfg["events"][-1]["qty"] = 3
    with pytest.raises(ValueError, match="超过"):
        inventory(cfg, DAY)


def test_manual_order_and_total_stocktake_loss() -> None:
    result = run(BUY, ISSUE, FINISH)
    assert result["summary"]["inventory"] == 1 and result["orders"][0]["finished_qty"] == 1
    count = {**A, "id": "C", "type": "count", "qty": 0}
    result = run(BUY, count, {**count, "id": "C2"})
    assert result["summary"]["inventory"] == 0
    assert [r["difference_cost"] for r in result["counts"]] == [-1, 0]


@pytest.mark.parametrize(
    "events",
    [
        [BUY, BUY],
        [SALE],
        [BUY, {**SALE, "warehouse": "B"}],
        [BUY, {**SALE, "batch": "002"}],
        [BUY, {**BUY, "id": "P2", "day": "2026-09-01"}],
        [BUY, {**A, "id": "T", "type": "transfer", "qty": 1, "to_warehouse": "A"}],
        [BUY, ISSUE, {**RET, "source": "P"}],
        [BUY, ISSUE, {**RET, "source": "other"}],
        [BUY, ISSUE, {**RET, "sku": "other"}],
        [BUY, ISSUE, {**RET, "batch": "other"}],
        [BUY, ISSUE, {**RET, "warehouse": "other"}],
        [BUY, ISSUE, FINISH, RET],
        [BUY, ISSUE, FINISH, {**ISSUE, "id": "I2"}],
        [BUY, ISSUE, FINISH, {**FINISH, "id": "F2"}],
        [BUY, ISSUE, {**FINISH, "sku": "M"}],
        [FINISH],
        [BUY, ISSUE, {**RET, "qty": 3}, FINISH],
        [BUY, SALE, {**RET, "type": "purchase_return", "source": "P"}],
        [BUY, {**A, "id": "C", "type": "count", "qty": 2, "amount": 2}],
        [BUY, {**A, "id": "C", "type": "count", "qty": 4}],
        [{**BUY, "amount": 2**63 - 1}, {**BUY, "id": "P2"}],
    ],
)
def test_impossible_movements(events: list[Data]) -> None:
    with pytest.raises(ValueError):
        run(*events)


@pytest.mark.parametrize(
    "change",
    [
        {"amount": False},
        {"qty": 0},
        {"qty": 1.5},
        {"amount": -1},
        {"amount": 2**63},
        {"id": " "},
        {"warehouse": []},
        {"batch": "a" * 65},
        {"day": "2026-09-31"},
        {"sku": None},
        {"type": []},
        {"type": "unknown"},
        {"unexpected": 1},
    ],
)
def test_strict_input(change: Data) -> None:
    with pytest.raises(ValueError):
        run({**BUY, **change})


@pytest.mark.parametrize(
    "change",
    [
        {"bom": "missing"},
        {"qty": 2},
        {"allocations": []},
        {"allocations": [{}]},
        {"allocations": [{"sku": "M", "batch": "M1", "qty": 3}] * 2},
        {
            "allocations": [
                {"sku": "M", "batch": "X", "qty": 6},
                {"sku": "P", "batch": "P1", "qty": 3},
            ]
        },
    ],
)
def test_invalid_bom_issue(change: Data) -> None:
    cfg = inventory_example()
    cfg["events"][3].update(change)
    with pytest.raises(ValueError):
        inventory(cfg, DAY)


@pytest.mark.parametrize("change", [{"qty": 3}, {"sku": "P"}, {"order": "other"}])
def test_finish_matches_net_components(change: Data) -> None:
    cfg = inventory_example()
    cfg["events"][6].update(change)
    with pytest.raises(ValueError):
        inventory(cfg, DAY)


@pytest.mark.parametrize(
    "change",
    [
        {"events": None},
        {"events": [None]},
        {"boms": {}},
        {"boms": [{}]},
        {"boms": [{"id": "A", "product": "X", "components": [{"sku": "X", "qty": 1}]}]},
        {"boms": inventory_example()["boms"] * 2},
        {"extra": None},
    ],
)
def test_invalid_config(change: Data) -> None:
    with pytest.raises(ValueError):
        inventory({"events": [], **change}, DAY)
