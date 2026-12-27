"""往来全量历史回放、核销校验和总账凭证兼容性。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from datetime import date, timedelta
from typing import Any

import pytest

from warden_agent.finance.journal_store import init_journal, post_voucher, vouchers
from warden_agent.finance.open_items import plan_trade

type Config = dict[str, Any]
AS_OF = "2026-09-30"


@pytest.fixture
def config() -> Config:
    return {
        "parties": [
            {"id": "C", "name": "客户甲", "side": "AR"},
            {"id": "D", "name": "客户乙", "side": "AR"},
            {"id": "S", "name": "供应商", "side": "AP"},
        ],
        "invoices": [
            {"id": "I", "party": "C", "day": "2026-09-01", "due": "2026-09-10", "amount": 100001},
            {"id": "J", "party": "C", "day": "2026-09-02", "due": "2026-09-11", "amount": 20000},
            {"id": "K", "party": "S", "day": "2026-09-03", "due": "2026-09-12", "amount": 30000},
        ],
        "payments": [
            {
                "id": "P1",
                "party": "C",
                "day": "2026-09-04",
                "amount": 50000,
                "allocations": [
                    {"invoice": "I", "amount": 40000},
                    {"invoice": "J", "amount": 10000},
                ],
            },
            {
                "id": "P2",
                "party": "C",
                "day": "2026-09-05",
                "amount": 30000,
                "allocations": [
                    {"invoice": "I", "amount": 20000},
                    {"invoice": "J", "amount": 10000},
                ],
            },
            {
                "id": "P3",
                "party": "S",
                "day": "2026-09-06",
                "amount": 15000,
                "allocations": [{"invoice": "K", "amount": 15000}],
            },
        ],
        "collections": [
            {"id": "N1", "day": "2026-09-13", "invoice": "I", "note": "跟进中"},
            {"id": "N2", "day": "2026-09-20", "invoice": "I", "note": "客户已核对"},
        ],
    }


def test_partial_multiple_allocations_and_local_collections(config: Config) -> None:
    before = deepcopy(config)
    data = plan_trade(config, AS_OF)
    assert config == before
    assert json.loads(json.dumps(data)) == data
    assert data["summary"] == {
        "AR": {"invoiced": 120001, "paid": 80000, "outstanding": 40001, "overdue": 40001},
        "AP": {"invoiced": 30000, "paid": 15000, "outstanding": 15000, "overdue": 15000},
    }
    assert [(p["id"], p["outstanding"]) for p in data["parties"]] == [
        ("C", 40001),
        ("D", 0),
        ("S", 15000),
    ]
    first, second, third = data["invoices"]
    assert (first["age_days"], first["overdue_days"], first["status"]) == (29, 20, "partial")
    assert (second["settled_on"], second["outstanding"], second["status"]) == (
        "2026-09-05",
        0,
        "closed",
    )
    assert third["overdue_days"] == 18
    assert data["aging"]["1–30天"] == {"AR": 40001, "AP": 15000}
    assert [r["action"] for r in data["reminders"]] == ["催收", "付款提醒"]
    assert data["reminders"][0]["last_collection"] == "2026-09-20"
    assert len(data["collections"]) == 2 and len(data["entries"]) == 6


def test_cutoff_keeps_original_as_of_balances(config: Config) -> None:
    early = plan_trade(config, "2026-08-31")
    assert not early["invoices"] and not early["payments"] and not early["entries"]
    cutoff = plan_trade(config, "2026-09-04")
    assert len(cutoff["entries"]) == 4
    assert cutoff["summary"]["AR"]["outstanding"] == 70001
    assert cutoff["summary"]["AP"]["outstanding"] == 30000
    assert not cutoff["collections"] and not cutoff["reminders"]
    assert cutoff["invoices"][1]["settled_on"] is None
    assert cutoff["aging"]["未逾期"] == {"AR": 70001, "AP": 30000}
    later = plan_trade(config, "2026-09-15")
    assert later["reminders"][0]["last_collection"] == "2026-09-13"
    assert later["entries"][:4] == cutoff["entries"]
    config["payments"][1]["amount"] = 1
    assert plan_trade(config, "2026-09-04") == cutoff
    with pytest.raises(ValueError, match="合计"):
        plan_trade(config, "2026-09-05")


def test_ar_and_ap_boundary_days(config: Config) -> None:
    limits = [-1, 0, 1, 30, 31, 60, 61, 90, 91, 180, 181]
    config["invoices"] = []
    del config["payments"], config["collections"]
    for n in limits:
        due = (date.fromisoformat(AS_OF) - timedelta(days=n)).isoformat()
        for party in ("C", "S"):
            config["invoices"].append(
                {"id": f"{party}{n}", "party": party, "day": "2026-01-01", "due": due, "amount": 1}
            )
    data = plan_trade(config, AS_OF)
    assert data["aging"] == {
        k: {"AR": 2, "AP": 2} for k in ("未逾期", "1–30天", "31–60天", "61–90天", "91–180天")
    } | {"超过180天": {"AR": 1, "AP": 1}}
    assert len(data["reminders"]) == 18
    assert data["summary"]["AP"]["overdue"] == data["summary"]["AR"]["overdue"] == 9


def test_stable_vouchers_idempotent_replay_and_balances(config: Config) -> None:
    data = plan_trade(config, AS_OF)
    for group in config.values():
        group.reverse()
    for payment in config["payments"]:
        payment["allocations"].reverse()
    assert plan_trade(config, AS_OF) == data
    entries = data["entries"]
    assert entries[0]["source"] == "trade:AR:invoice:I"
    assert entries[-1]["number"] == "AP-PAY-P3"
    with closing(sqlite3.connect(":memory:")) as db:
        init_journal(db)
        for fresh in (True, False):
            for entry in entries:
                assert entry["flow"] == "经营"
                _, added = post_voucher(
                    db, "演示", entry["day"], entry["number"], entry["lines"], entry["source"]
                )
                assert added is fresh
        posted = vouchers(db, "演示", "2026-09")
        assert len(posted) == 6
        balances: dict[str, int] = {}
        for voucher in posted:
            for line in voucher["lines"]:
                key = line["account"]
                balances[key] = balances.get(key, 0) + line["debit"] - line["credit"]
        assert balances == {
            "应收账款": 40001,
            "应付账款": -15000,
            "银行存款": 65000,
            "采购费用": 30000,
            "服务收入": -120001,
        }


@pytest.mark.parametrize("section", ["parties", "invoices", "payments", "collections"])
def test_duplicate_identifiers(config: Config, section: str) -> None:
    config[section].append(dict(config[section][0]))
    with pytest.raises(ValueError, match="编号重复"):
        plan_trade(config, AS_OF)


@pytest.mark.parametrize("value", [True, False, None, -1, 0, 2**63, 1.5, "100"])
def test_integer_cents_required(config: Config, value: object) -> None:
    config["invoices"][0]["amount"] = value
    with pytest.raises(ValueError, match="正整数分"):
        plan_trade(config, AS_OF)


@pytest.mark.parametrize(
    ("row", "reason"),
    [
        ({"party": "D"}, "跨往来"),
        ({"party": "S"}, "跨往来"),
        ({"party": "UNKNOWN"}, "往来单位"),
        ({"allocations": []}, "核销明细"),
        ({"allocations": [{"invoice": "missing", "amount": 50000}]}, "发票"),
        (
            {"allocations": [{"invoice": "I", "amount": 10000}, {"invoice": "I", "amount": 40000}]},
            "重复",
        ),
        ({"allocations": [{"invoice": "I", "amount": True}]}, "正整数分"),
        ({"amount": 49999}, "合计"),
        ({"day": "2026-08-31"}, "早于开票"),
        ({"amount": 100001, "allocations": [{"invoice": "I", "amount": 100001}]}, "超过"),
    ],
)
def test_no_overpayment_or_mismatched_allocations(config: Config, row: Config, reason: str) -> None:
    config["payments"][0].update(row)
    with pytest.raises(ValueError, match=reason):
        plan_trade(config, AS_OF)


@pytest.mark.parametrize(
    ("invoice", "when"),
    [("K", "2026-09-04"), ("J", "2026-09-06"), ("I", "2026-08-01"), ("unknown", AS_OF)],
)
def test_invalid_collection(config: Config, invoice: str, when: str) -> None:
    config["collections"][0].update(invoice=invoice, day=when)
    with pytest.raises(ValueError, match="催收|发票"):
        plan_trade(config, AS_OF)


def test_collection_on_final_payment_day(config: Config) -> None:
    config["payments"].append(
        {
            "id": "P4",
            "party": "C",
            "day": "2026-09-20",
            "amount": 40001,
            "allocations": [{"invoice": "I", "amount": 40001}],
        }
    )
    report = plan_trade(config, AS_OF)
    assert report["summary"]["AR"]["outstanding"] == 0
    assert [r["invoice"] for r in report["reminders"]] == ["K"]
    assert report["collections"][-1]["note"] == "客户已核对"


@pytest.mark.parametrize("cutoff", ["20260930", "2026-02-29", "2026-09", "not-a-date"])
def test_bad_date(config: Config, cutoff: str) -> None:
    with pytest.raises(ValueError, match="基准日"):
        plan_trade(config, cutoff)


def test_reject_mistyped_payment_field(config: Config) -> None:
    config["payment"] = config.pop("payments")
    with pytest.raises(ValueError, match="字段"):
        plan_trade(config, AS_OF)
