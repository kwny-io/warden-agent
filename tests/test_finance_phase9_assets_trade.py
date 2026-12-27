"""第九阶段往来与固定资产扩展的回放、总账和跨期核验。"""

import sqlite3
from collections import Counter
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance.asset_book import plan_assets
from warden_agent.finance.books_service import BooksService
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.journal_store import _hash, init_journal, post_voucher, vouchers
from warden_agent.finance.open_items import plan_trade
from warden_agent.finance.workflow import init_book, open_payroll

type Data = dict[str, Any]
OLD_ASSET: Data = {
    "assets": [{"id": "A1", "name": "设备", "day": "2026-01-02", "cost": 12000, "months": 12}],
    "events": [
        {"id": "P1", "asset": "A1", "day": "2026-01-20", "type": "inventory", "found": True},
        {"id": "I1", "asset": "A1", "day": "2026-02-10", "type": "impair", "amount": 1100},
        {"id": "D1", "asset": "A1", "day": "2026-03-20", "type": "dispose", "amount": 9500},
    ],
}
OLD_TRADE: Data = {
    "parties": [
        {"id": "C", "side": "AR", "name": "客户甲"},
        {"id": "S", "side": "AP", "name": "供应商乙"},
    ],
    "invoices": [
        {"id": "I", "day": "2026-09-02", "due": "2026-09-30", "party": "C", "amount": 11300},
        {"id": "J", "day": "2026-09-02", "due": "2026-09-30", "party": "S", "amount": 12000},
    ],
    "payments": [
        {
            "id": "p",
            "day": "2026-09-23",
            "party": "C",
            "amount": 5000,
            "allocations": [{"invoice": "I", "amount": 5000}],
        }
    ],
    "collections": [{"id": "n", "day": "2026-10-03", "invoice": "I", "note": "电话跟进"}],
}

SEP = "2026-09-30"
OCT = "2026-10-31"
CREDIT: Data = {
    "id": "A",
    "day": "2026-09-01",
    "name": "设备",
    "cost": 12000,
    "months": 12,
    "origin": "credit",
    "supplier": "供应商甲",
}
PAY: Data = {"id": "P", "asset": "A", "day": "2026-10-01", "type": "payment", "amount": 8000}
ESTIMATE: Data = {
    "id": "E",
    "asset": "A",
    "day": "2026-10-01",
    "type": "estimate",
    "residual": 1000,
    "remaining_months": 3,
}


def test_phase8_complete_outputs_match_original_digests() -> None:
    # 修改算法前记录的两份完整计划（含每张凭证、明细、状态、汇总和排序）。
    assert (
        _hash(plan_assets(OLD_ASSET, "2026-12-31"))
        == "4f01c8bcb4c8f154ac5f7809357f93e6edd705ab6c8918706dec727c57f73ae5"
    )
    assert (
        _hash(plan_trade(OLD_TRADE, "2026-12-31"))
        == "a9f40201761339dcacbbbbb5c5726171a09968c09b0efa2abb447da2e7a35fcc"
    )


def _post(plan: Data) -> Counter[str]:
    totals: Counter[str] = Counter()
    with closing(sqlite3.connect(":memory:")) as db:
        init_journal(db)
        for new in (True, False):
            with db:
                for e in plan["entries"]:
                    _, added = post_voucher(
                        db, "甲", e["day"], e["number"], e["lines"], e["source"]
                    )
                    assert added is new
        for month in {e["day"][:7] for e in plan["entries"]}:
            for voucher in vouchers(db, "甲", month):
                for line in voucher["lines"]:
                    totals[line["account"]] += line["debit"] - line["credit"]
    assert sum(totals.values()) == 0
    return totals


def _trade(side: str = "AR") -> Data:
    return {
        "parties": [{"id": "C", "side": side, "name": "甲"}],
        "invoices": [
            {"id": "I", "day": "2026-09-02", "due": SEP, "party": "C", "amount": 11300, "tax": 1300}
        ],
        "advances": [{"id": "A", "day": "2026-09-01", "party": "C", "amount": 6000}],
        "applications": [
            {"id": "L", "day": "2026-10-01", "advance": "A", "invoice": "I", "amount": 5000}
        ],
    }


@pytest.mark.parametrize("side", ["AR", "AP"])
def test_reverse_tax_and_advance_clear_without_second_cash(side: str) -> None:
    cfg = _trade(side)
    cfg["returns"] = [{"id": "R", "day": "2026-10-02", "invoice": "I", "amount": 1130}]
    if side == "AR":
        cfg["writeoffs"] = [{"id": "W", "day": "2026-11-01", "invoice": "I", "amount": 200}]
    original = deepcopy(cfg)
    sep = plan_trade(cfg, SEP)
    assert sep["advances"][0]["unapplied"] == 6000
    assert sep["invoices"][0]["outstanding"] == 11300
    plan = plan_trade(cfg, "2026-11-30")
    assert plan["entries"][:2] == sep["entries"]
    assert plan["entries"][2]["source"] == f"trade:{side}:apply:L"
    assert cfg == original
    row = plan["summary"][side]
    assert row["returned_tax"] == 130 and row["tax"] == 1300
    assert row["paid"] == 5000 and row["unapplied"] == 1000
    assert row["outstanding"] == row["overdue"] == plan["reminders"][0]["outstanding"]
    totals = _post(plan)
    if side == "AR":
        assert totals == Counter(
            {
                "银行存款": 6000,
                "预收账款": -1000,
                "应收账款": 4970,
                "服务收入": -9000,
                "应交税费-销项税额": -1170,
                "坏账损失": 200,
            }
        )
        assert row["outstanding"] == 4970 and row["written_off"] == 200
    else:
        assert totals == Counter(
            {
                "银行存款": -6000,
                "预付账款": 1000,
                "应付账款": -5170,
                "采购费用": 9000,
                "应交税费-进项税额": 1170,
            }
        )
        assert row["outstanding"] == 5170


@pytest.mark.parametrize("side", ["AR", "AP"])
def test_returns_split_to_one_cent_and_explicit_refund(side: str) -> None:
    cfg = _trade(side)
    cfg["invoices"][0].update(amount=3, tax=1)
    cfg["advances"][0]["amount"] = cfg["applications"][0]["amount"] = 1
    cfg["returns"] = [
        {"id": str(i), "day": f"2026-10-0{i}", "invoice": "I", "amount": 1} for i in (2, 3, 4)
    ]
    with pytest.raises(ValueError, match="退款"):
        plan_trade(cfg, OCT)
    cfg["returns"][-1]["refund"] = 1
    result = plan_trade(cfg, OCT)
    assert [row["tax"] for row in result["returns"]] == [0, 1, 0]
    assert result["invoices"][0]["settled_on"] == "2026-10-03"
    assert result["summary"][side]["refunded"] == 1
    assert _post(result) == Counter()


def test_one_advance_split_across_invoices_and_refund() -> None:
    cfg = _trade()
    cfg["invoices"].append({**cfg["invoices"][0], "id": "J"})
    cfg["applications"].append(
        {**cfg["applications"][0], "id": "M", "invoice": "J", "amount": 1000}
    )
    cfg["returns"] = [{"id": "R", "day": OCT, "invoice": "I", "amount": 8000, "refund": 1700}]
    result = plan_trade(cfg, OCT)
    assert result["advances"][0]["unapplied"] == 0
    assert result["invoices"][0]["outstanding"] == 0
    assert result["invoices"][1]["outstanding"] == 10300
    assert _post(result)["银行存款"] == 4300


@pytest.mark.parametrize(
    ("name", "change"),
    [
        ("applications", {"amount": 6001}),
        ("applications", {"day": "2026-09-01"}),
        ("applications", {"advance": "missing"}),
        ("applications", {"amount": False}),
        ("advances", {"day": "2026-10-02"}),
        ("advances", {"amount": 0}),
        ("invoices", {"tax": True}),
        ("invoices", {"tax": -1}),
        ("invoices", {"tax": 11300}),
    ],
)
def test_reject_invalid_trade_value(name: str, change: Data) -> None:
    cfg = _trade()
    cfg[name][0].update(change)
    with pytest.raises(ValueError):
        plan_trade(cfg, OCT)


def test_reject_cross_party_duplicate_and_ineligible_adjustments() -> None:
    cfg = _trade("AP")
    cfg["parties"].append({"id": "D", "name": "乙", "side": "AP"})
    cfg["advances"][0]["party"] = "D"
    with pytest.raises(ValueError, match="跨往来"):
        plan_trade(cfg, OCT)
    cfg = _trade()
    cfg["applications"] *= 2
    with pytest.raises(ValueError, match="重复"):
        plan_trade(cfg, OCT)
    change = {"id": "W", "invoice": "I", "day": OCT, "amount": 6301}
    for side, name, row in [
        ("AR", "writeoffs", change),
        ("AP", "writeoffs", {**change, "amount": 100}),
        ("AP", "returns", {**change, "amount": 11301, "refund": 5001}),
        ("AR", "returns", {**change, "refund": 2}),
    ]:
        with pytest.raises(ValueError):
            plan_trade({**_trade(side), name: [row]}, OCT)


def test_estimate_is_prospective_and_exact_to_cent() -> None:
    cfg = {"assets": [CREDIT], "events": [ESTIMATE, PAY]}
    original = deepcopy(cfg)
    sep = plan_assets(cfg, SEP)
    revised = plan_assets(cfg, "2026-12-31")
    assert original == cfg
    assert revised["entries"][:2] == sep["entries"]
    assert [row["amount"] for row in revised["schedule"]] == [1000, 3333, 3334, 3333]
    card = revised["cards"][0]
    assert card["estimates"][0]["previous_months"] == 11
    assert card["remaining_months"] == 0 and card["net"] == 1000
    assert revised["summary"]["payable"] == 4000
    assert _post(revised) == Counter(
        {
            "固定资产": 12000,
            "应付设备款": -4000,
            "银行存款": -8000,
            "累计折旧": -11000,
            "折旧费用": 11000,
        }
    )


def test_surplus_shortage_with_impairment_and_later_vendor_payment() -> None:
    surplus = {k: v for k, v in CREDIT.items() if k != "supplier"}
    surplus.update(origin="surplus", id="B", cost=1200)
    missing = {"id": "M", "type": "inventory", "asset": "B", "day": "2026-10-01", "found": False}
    loss = {"id": "S", "type": "shortage", "asset": "B", "day": "2026-10-02"}
    sale = {"id": "D", "type": "dispose", "asset": "A", "day": "2026-10-01", "amount": 11000}
    impair = {"id": "I", "type": "impair", "asset": "B", "day": "2026-10-01", "amount": 100}
    cfg = {
        "assets": [CREDIT, surplus],
        "events": [loss, missing, impair, sale, {**PAY, "day": OCT}],
    }
    count = plan_assets(cfg, "2026-10-01")
    assert count["summary"]["pending"] == 1 and count["summary"]["payable"] == 12000
    result = plan_assets(cfg, OCT)
    assert result["summary"]["pending"] == 0 and result["summary"]["payable"] == 4000
    assert result["summary"]["gain"] == -1000 and result["summary"]["net"] == 0
    assert _post(result) == Counter(
        {
            "盘盈收益": -1200,
            "应付设备款": -4000,
            "银行存款": 3000,
            "折旧费用": 1100,
            "资产减值损失": 100,
            "盘亏损失": 1000,
        }
    )
    found = {**missing, "id": "F", "day": loss["day"], "found": True}
    with pytest.raises(ValueError, match="未解决"):
        plan_assets({"assets": [surplus], "events": [missing, found, loss]}, OCT)


@pytest.mark.parametrize(
    "change",
    [
        {"remaining_months": 0},
        {"remaining_months": True},
        {"remaining_months": 2**63 - 1},
        {"residual": 11001},
        {"residual": 1000, "day": "2027-10-01"},
        {"residual": 0, "remaining_months": 11},
    ],
)
def test_reject_impossible_or_redundant_estimate(change: Data) -> None:
    with pytest.raises(ValueError):
        plan_assets({"assets": [CREDIT], "events": [{**ESTIMATE, **change}]}, "2027-12-31")


def test_reject_bad_asset_settlements() -> None:
    for card, events in [
        (CREDIT, [PAY, {**PAY, "id": "P2"}]),
        ({**CREDIT, "supplier": ""}, []),
        ({**CREDIT, "origin": "invalid"}, []),
        (OLD_ASSET["assets"][0], [{**PAY, "asset": "A1"}]),
    ]:
        with pytest.raises(ValueError):
            plan_assets({"assets": [card], "events": events}, OCT)


def test_month_close_then_advance_and_credit_settlements(tmp_path: Path) -> None:
    db = tmp_path / "db"
    init_book(db, "甲", tmp_path / "keys", "制单甲", "复核乙", "审计丙")
    maker = tmp_path / "keys" / "maker.key"
    reviewer = tmp_path / "keys" / "reviewer.key"

    def commit(kind: str, cfg: Data, day: str) -> Data:
        with open_payroll(db, "甲", maker) as desk:
            service = BooksService(desk)
            digest = service.transact(kind, cfg, day, "preview")["摘要"]
            return service.transact(kind, cfg, day, "confirm", expected=digest)

    first = commit("trade", {k: v for k, v in _trade().items() if k != "applications"}, SEP)
    assert first["新增凭证数"] == 2
    assert commit("asset", {"assets": [CREDIT]}, SEP)["新增凭证数"] == 2
    with open_payroll(db, "甲", maker) as desk:
        digest = Journal(desk).period("2026-09", "request_close")["凭证集摘要"]
    with open_payroll(db, "甲", reviewer) as desk:
        Journal(desk).period("2026-09", "close", expected=digest)
        previous = vouchers(desk.db, "甲", "2026-09")
    later = commit("trade", _trade(), OCT)
    assert later["新增凭证数"] == 1
    assert commit("asset", {"assets": [CREDIT], "events": [PAY]}, OCT)["新增凭证数"] == 2
    with open_payroll(db, "甲", reviewer) as desk:
        assert vouchers(desk.db, "甲", "2026-09") == previous
        service = BooksService(desk)
        for archive, balance in [(first, 6000), (later, 1000)]:
            replay = service.replay(archive["档案序号"])
            assert replay["历史校验"] == "重算一致"
            assert replay["结果"]["summary"]["AR"]["unapplied"] == balance
    backdated = _trade()
    backdated["applications"].append(
        {**backdated["applications"][0], "id": "L2", "day": SEP, "amount": 1}
    )
    with pytest.raises(ValueError, match="锁定"):
        commit("trade", backdated, OCT)
