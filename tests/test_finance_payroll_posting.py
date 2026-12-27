"""工资历史快照和凭证模板均用内存中的模拟数据验证。"""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, replace
from typing import Any

import pytest

from warden_agent.finance.data import Books, PayRow
from warden_agent.finance.payroll import payroll_report
from warden_agent.finance.payroll_posting import build_snapshot, payroll_vouchers, replay_payroll

MONTH = "2026-09"
A = PayRow(
    2, MONTH, "E001", 800000, 2200, 2200, 400, 7500, 50000, 20000, 60000, 40000, 9000, 0, None
)
B = PayRow(
    3, MONTH, "E002", 660000, 2200, 2050, 250, 6000, 30000, 10000, 48000, 33000, 2500, 1500, None
)
C = PayRow(4, MONTH, "E003", 1000000, 2200, 1100, 0, 0, 0, 20000, 35000, 25000, 0, 0, None)
CENT = PayRow(2, MONTH, "001", 1, 2200, 2200, 0, 0, 0, 0, 0, 0, 0, 0, None)


def _books(*rows: PayRow) -> Books:
    return Books((), False, (), (), "银行存款", (), {}, payroll=rows)


def _snapshot(*rows: PayRow) -> dict[str, Any]:
    # 按历史格式组装，避免只用新函数验证自身。
    return {
        "算法版本": "payroll-v1",
        "规则版本": 0,
        "上限分": None,
        "来源行": [asdict(row) for row in rows],
        "工资试算": payroll_report(_books(*rows), MONTH),
    }


def test_legacy_replay_and_balanced_aggregate_vouchers() -> None:
    original = _snapshot(A, B, C)
    assert build_snapshot(_books(A, B, C), MONTH, 0, None) == original
    payload = json.loads(json.dumps(original, sort_keys=True))
    report = replay_payroll(payload, MONTH)
    assert report == original["工资试算"] and report is not payload["工资试算"]
    assert report["汇总"]["应发合计"] == "20900.00"
    assert report["汇总"]["扣款合计"] == "2540.00"
    assert report["汇总"]["试算实发合计"] == "18360.00"
    vouchers = payroll_vouchers(payload, MONTH)
    assert len(vouchers) == 2
    assert [
        (line["account"], line["kind"], line["debit"], line["credit"])
        for voucher in vouchers
        for line in voucher
    ] == [
        ("工资费用", "费用", 2090000, 0),
        ("应付职工薪酬", "负债", 0, 2090000),
        ("应付职工薪酬", "负债", 2090000, 0),
        ("银行存款", "资产", 0, 1836000),
        ("代扣个税", "负债", 0, 11500),
        ("个人社保", "负债", 0, 143000),
        ("个人公积金", "负债", 0, 98000),
        ("其他扣款", "负债", 0, 1500),
    ]
    for voucher in vouchers:
        assert sum(line["debit"] - line["credit"] for line in voucher) == 0
        for line in voucher:
            assert set(line) == {"account", "kind", "debit", "credit"}
            assert type(line["debit"]) is int and type(line["credit"]) is int
    assert payload == original


def test_one_cent_no_deductions_and_half_cent_rounding() -> None:
    accrual, payment = payroll_vouchers(_snapshot(CENT), MONTH)
    assert len(accrual) == len(payment) == 2
    assert accrual[0]["debit"] == payment[1]["credit"] == 1
    row = replace(CENT, base=20001, paid_days=1100, overtime_hours=50, overtime_rate=1)
    assert payroll_vouchers(_snapshot(row), MONTH)[1][1]["credit"] == 10002


def test_historical_cap_boundary_and_removed_warning() -> None:
    payload = _snapshot(A)
    payload.update({"规则版本": 4, "上限分": 790999})
    payload["工资试算"]["待复核"].append(
        {"工号": "E001", "工资表行": 2, "问题": "试算实发超过账套上限", "上限": "7909.99"}
    )
    assert build_snapshot(_books(A), MONTH, 4, 790999) == payload
    assert replay_payroll(payload, MONTH) == payload["工资试算"]
    with pytest.raises(ValueError, match="待复核"):
        payroll_vouchers(payload, MONTH)
    payload["工资试算"]["待复核"].clear()
    with pytest.raises(ValueError, match="不一致"):
        replay_payroll(payload, MONTH)
    payload["上限分"] = 791000
    assert not replay_payroll(payload, MONTH)["待复核"]


@pytest.mark.parametrize("row", [replace(CENT, paid=0), replace(CENT, tax=2), replace(CENT, tax=1)])
def test_paid_mismatch_negative_or_zero_blocks_posting(row: PayRow) -> None:
    payload = _snapshot(row)
    assert replay_payroll(payload, MONTH) == payload["工资试算"]
    with pytest.raises(ValueError, match="待复核|净额"):
        payroll_vouchers(payload, MONTH)


def test_report_mismatch_including_numeric_type() -> None:
    original = _snapshot(A)
    for key, value in (("应发合计", "9000.01"), ("计薪人次", True), ("计薪人次", 1.0)):
        payload = deepcopy(original)
        payload["工资试算"]["汇总"][key] = value
        with pytest.raises(ValueError, match="不一致"):
            payroll_vouchers(payload, MONTH)
    original["来源行"][0]["base"] += 1
    with pytest.raises(ValueError, match="不一致"):
        replay_payroll(original, MONTH)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("month", "2026-10"),
        ("row", 1),
        ("employee", " "),
        ("scheduled", 0),
        ("scheduled", 3101),
        ("paid_days", 2201),
        ("overtime_hours", 72001),
        ("overtime_rate", 0),
        ("paid", False),
        ("tax", -1),
        ("other", 0.0),
        ("bonus", 10**20),
        ("base", "800000"),
        ("extra", 0),
    ],
)
def test_invalid_source(field: str, value: object) -> None:
    payload = _snapshot(A)
    payload["来源行"][0][field] = value
    with pytest.raises(ValueError, match="来源|指定月"):
        replay_payroll(payload, MONTH)


def test_missing_source_fields_duplicate_or_wrong_period() -> None:
    payload = _snapshot(A)
    del payload["来源行"][0]["paid"]
    with pytest.raises(ValueError, match="来源"):
        replay_payroll(payload, MONTH)
    for row in (replace(B, employee=A.employee), replace(B, row=A.row)):
        with pytest.raises(ValueError, match="重复"):
            replay_payroll(_snapshot(A, row), MONTH)
    for month in ("2026-9", "2026-13", "0000-09", "2026-08"):
        with pytest.raises(ValueError, match="月"):
            replay_payroll(_snapshot(A), month)


@pytest.mark.parametrize(
    "changes",
    [
        {"算法版本": "payroll-v2"},
        {"规则版本": True},
        {"上限分": 1},
        {"规则版本": 1},
        {"规则版本": 2, "上限分": False},
        {"规则版本": 2, "上限分": 0},
        {"来源行": []},
        {"来源行": ["坏数据"]},
        {"未知": None},
        {"工资试算": {}},
    ],
)
def test_invalid_metadata_or_report(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        replay_payroll(_snapshot(A) | changes, MONTH)
