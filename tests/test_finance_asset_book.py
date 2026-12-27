"""固定资产按日截断、累计差、状态约束及真实凭证入账。"""

import sqlite3
from collections import Counter
from contextlib import closing
from typing import Any

import pytest

from warden_agent.finance.asset_book import plan_assets
from warden_agent.finance.journal_store import init_journal, post_voucher, vouchers

type Data = dict[str, Any]
_CARD: Data = {"id": "A1", "name": "生产设备", "day": "2026-01-02", "cost": 12000, "months": 12}
_INV: Data = {"id": "P1", "day": "2026-01-20", "asset": "A1", "type": "inventory", "found": False}
_LOSS: Data = {"id": "I1", "day": "2026-02-10", "asset": "A1", "type": "impair", "amount": 1100}
_SALE: Data = {"id": "D1", "day": "2026-03-20", "asset": "A1", "type": "dispose", "amount": 9500}


def test_history_inventory_and_stable_replay() -> None:
    other = {**_CARD, "id": "A2", "day": "2026-04-01"}
    found = {**_INV, "id": "P2", "day": "2026-02-12", "found": True}
    events = [_SALE, found, _LOSS, _INV]
    config = {"assets": [other, _CARD], "events": events}
    assert plan_assets(config, "2026-01-01")["cards"] == []
    count = plan_assets(config, "2026-01-20")
    assert count["summary"]["pending"] == 1
    assert count["inventories"] == [{**_INV, "net": 12000, "pending": True}]
    assert count["schedule"] == [] and len(count["entries"]) == 1
    feb = plan_assets(config, "2026-02-10")
    assert feb["summary"]["net"] == 9900
    assert feb["summary"]["impairment"] == 1100
    assert feb["summary"]["depreciation"] == 1000
    assert feb["summary"]["pending"] == 1
    fixed = plan_assets(config, "2026-02-12")
    assert fixed["summary"]["pending"] == 0
    assert fixed["entries"] == feb["entries"]
    end = plan_assets(config, "2026-03-31")
    assert [s["amount"] for s in end["schedule"]] == [1000, 900]
    assert end["entries"][:3] == feb["entries"]
    assert len(end["entries"]) == 5
    assert [e.get("flow") for e in end["entries"]] == ["投资", None, None, None, "投资"]
    assert end["summary"]["net"] == end["summary"]["cost"] == 0
    assert end["summary"]["gain"] == 500
    assert end["cards"][0]["disposal"]["net"] == 9000
    assert len(end["cards"]) == 1
    assert plan_assets({"assets": [_CARD], "events": events[::-1]}, "2026-03-31") == end
    mixed = plan_assets(config, "2026-04-30")
    assert mixed["summary"]["active"] == mixed["summary"]["disposed"] == 1
    assert mixed["summary"]["net"] == 11000


def test_leap_day_and_tail_rounding() -> None:
    card = {
        **_CARD,
        "day": "2023-12-11",
        "start": "2024-01",
        "cost": 101,
        "residual": 1,
        "months": 3,
    }
    cfg = {"assets": [card]}
    assert not plan_assets(cfg, "2023-12-31")["schedule"]
    assert plan_assets(cfg, "2024-02-28")["summary"]["depreciation"] == 33
    assert plan_assets(cfg, "2024-02-29")["summary"]["depreciation"] == 67
    result = plan_assets(cfg, "2026-12-31")
    assert [x["amount"] for x in result["schedule"]] == [33, 34, 33]
    assert result["cards"][0]["status"] == "depreciated"
    assert result["summary"]["net"] == 1


def test_small_amount_and_repeated_impairment() -> None:
    card = {**_CARD, "cost": 101, "months": 5, "residual": 1}
    later = {**_LOSS, "id": "I2", "day": "2026-03-31", "amount": 1}
    cfg = {"assets": [card], "events": [later, {**_LOSS, "amount": 5}]}
    result = plan_assets(cfg, "2026-05-31")
    assert [x["amount"] for x in result["schedule"]] == [20, 19, 18, 19, 18]
    assert result["summary"]["net"] == 1
    assert result["summary"]["impairment"] == 6
    tiny = plan_assets({"assets": [{**_CARD, "cost": 1, "months": 3}]}, "2026-05-31")
    assert [x["amount"] for x in tiny["schedule"]] == [0, 1, 0]
    assert len(tiny["entries"]) == 2 and tiny["summary"]["net"] == 0


def test_declining_below_residual_no_negative_depreciation() -> None:
    card = {**_CARD, "residual": 100, "months": 1}
    cfg = {"assets": [card], "events": [{**_LOSS, "amount": 50}]}
    result = plan_assets(cfg, "2030-12-31")
    assert result["summary"]["net"] == 50
    assert result["summary"]["depreciation"] == 11900
    assert len(result["entries"]) == 3
    cfg = {"assets": [card], "events": [{**_LOSS, "amount": 12000, "day": card["day"]}]}
    result = plan_assets(cfg, "2026-12-31")
    assert result["summary"]["net"] == result["summary"]["depreciation"] == 0
    assert len(result["entries"]) == 2


@pytest.mark.parametrize("amount", [0, 5000, 9000, 9500])
def test_entries_post_twice_and_balance_sold_asset(amount: int) -> None:
    cfg = {"assets": [_CARD], "events": [_LOSS, {**_SALE, "amount": amount}]}
    result = plan_assets(cfg, "2026-03-31")
    assert result["summary"]["gain"] == amount - 9000
    entries = result["entries"]
    assert len({row["number"] for row in entries}) == len(entries)
    assert len({row["source"] for row in entries}) == len(entries)
    assert ("flow" in entries[-1]) == bool(amount)
    with closing(sqlite3.connect(":memory:")) as db:
        init_journal(db)
        for new in [True, False]:
            with db:
                for entry in entries:
                    assert entry["number"].startswith("FA-") and entry["source"].startswith(
                        "asset:"
                    )
                    _, added = post_voucher(
                        db, "账套甲", entry["day"], entry["number"], entry["lines"], entry["source"]
                    )
                    assert added is new
        balances: Counter[str] = Counter()
        for month in ["2026-01", "2026-02", "2026-03"]:
            for voucher in vouchers(db, "账套甲", month):
                for line in voucher["lines"]:
                    balances[line["account"]] += line["debit"] - line["credit"]
        assert balances["固定资产"] == balances["固定资产减值准备"] == balances["累计折旧"] == 0
        assert balances["银行存款"] == amount - 12000
        assert balances["资产处置损失"] + balances["资产处置收益"] == 9000 - amount
        assert sum(balances.values()) == 0


def test_same_day_disposal_and_zero_net() -> None:
    config = {"assets": [_CARD], "events": [{**_SALE, "day": "2026-01-31"}]}
    assert plan_assets(config, "2026-01-31")["schedule"] == []
    config = {"assets": [_CARD], "events": [{**_SALE, "day": "2027-01-01", "amount": 0}]}
    result = plan_assets(config, "2027-01-01")
    assert result["summary"]["gain"] == 0
    assert len(result["entries"][-1]["lines"]) == 2


@pytest.mark.parametrize(
    "invalid",
    [
        {"id": " "},
        {"id": "a:b"},
        {"day": "2026-02-30"},
        {"start": "2025-12"},
        {"months": 0},
        {"months": True},
        {"cost": True},
        {"cost": 0},
        {"cost": 2**63},
        {"residual": -1},
        {"residual": 12001},
        {"name": " "},
        {"cost": 10.0},
        {"months": 120000},
        {"amount": 10},
    ],
)
def test_reject_invalid_card(invalid: Data) -> None:
    with pytest.raises(ValueError):
        plan_assets({"assets": [{**_CARD, **invalid}]}, "2026-04-30")


@pytest.mark.parametrize(
    "events",
    [
        [_LOSS, _LOSS],
        [{**_LOSS, "id": "I2"}, _LOSS],
        [_SALE, {**_SALE, "id": "D2", "day": "2026-03-21"}],
        [_SALE, {**_INV, "day": "2026-03-21"}],
        [_SALE, {**_LOSS, "day": "2026-03-21"}],
        [{**_INV, "found": 0}],
        [{**_INV, "asset": "missing"}],
        [{**_INV, "day": "2026-01-01"}],
        [{**_LOSS, "amount": 11001}],
        [{**_LOSS, "amount": True}],
        [{**_LOSS, "amount": 0}],
        [{**_SALE, "amount": -1}],
        [{**_SALE, "type": "refund"}],
        [{**_INV, "amount": 1}],
    ],
)
def test_reject_invalid_event(events: list[Data]) -> None:
    with pytest.raises(ValueError):
        plan_assets({"assets": [_CARD], "events": events}, "2026-12-31")


def test_bad_dates_duplicate_assets_and_cutoff() -> None:
    with pytest.raises(ValueError):
        plan_assets({"assets": [_CARD, _CARD]}, "2026-01-31")
    with pytest.raises(ValueError):
        plan_assets({"assets": [_CARD]}, "2026-02-29")
    only = {"assets": [_CARD]}
    future = {**only, "events": [{**_SALE, "amount": -1}]}
    assert plan_assets(future, "2026-03-19") == plan_assets(only, "2026-03-19")
