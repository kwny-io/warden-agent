"""工资试算对独立回单，包含总差额为零但逐笔有问题的场景。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance.data import load_books
from warden_agent.finance.payroll import payroll_report
from warden_agent.finance.payroll_bank import reconcile_payroll

MONTH = "2026-09"
HEADER = "月份,工号,流水号,金额\n"
EXAMPLE = Path(__file__).parents[1] / "src/warden_agent/finance/examples/payroll.csv"


def _bank(folder: Path, rows: str) -> Path:
    path = folder / "回单.csv"
    path.write_text(HEADER + rows, encoding="utf-8-sig")
    return path


def _wages(*amounts: str) -> dict[str, Any]:
    return {
        "工资明细": [
            {"月份": MONTH, "工号": f"{i:03}", "工资表行": i + 1, "试算实发": amount}
            for i, amount in enumerate(amounts, 1)
        ]
    }


def test_reconcile_real_report_ignores_self_reported_amounts(tmp_path: Path) -> None:
    report = payroll_report(load_books(payroll=EXAMPLE), MONTH)
    assert len(report["待复核"]) == 2
    before = json.dumps(report)
    path = _bank(tmp_path, "2026-09,E003,0003,4600\n2026-09,E001,0001,7910\n2026-09,E002,0002,5850")
    original = path.read_bytes()
    result = reconcile_payroll(report, MONTH, path)
    assert not result["待复核"]
    assert result["汇总"]["状态"] == "通过"
    assert result["汇总"]["试算实发合计"] == result["汇总"]["银行合计"] == "18360.00"
    assert result["流水号"] == ["0003", "0001", "0002"]
    row = result["对账明细"][1]
    assert row["工号"] == "E002" and row["工资表行"] == 3
    assert row["回单明细"] == [{"回单行": 4, "流水号": "0002", "金额": "5850.00"}]
    assert json.loads(json.dumps(result)) == result
    assert json.dumps(report) == before and path.read_bytes() == original


def test_offsetting_errors_even_if_payroll_claims_correct_payment(tmp_path: Path) -> None:
    report = _wages("100.00", "200.00")
    for row in report["工资明细"]:
        row["已发"] = row["试算实发"]
    path = _bank(tmp_path, "2026-09,001,A,99.99\n2026-09,002,B,200.01")
    result = reconcile_payroll(report, MONTH, path)
    assert result["汇总"]["银行减试算"] == "0.00"
    assert result["汇总"]["状态"] == "待复核"
    assert [(item["工号"], item["差额"], item["问题"]) for item in result["待复核"]] == [
        ("001", "-0.01", "疑似少发"),
        ("002", "0.01", "疑似多发"),
    ]


def test_unknown_and_missing_staff_do_not_match_on_amount(tmp_path: Path) -> None:
    path = _bank(tmp_path, "2026-09,1,A,10")
    result = reconcile_payroll(_wages("10.00"), MONTH, path)
    missing, extra = result["待复核"]
    assert missing["工号"] == "001" and missing["银行金额"] is None
    assert extra["工号"] == "1" and extra["试算实发"] is None
    assert extra["回单明细"][0]["回单行"] == 2


def test_large_amount_keeps_every_cent_with_reordered_columns(tmp_path: Path) -> None:
    path = tmp_path / "回单.csv"
    path.write_text("金额,流水号,月份,工号\n9007199254740992.01,0002,2026-09,001", encoding="utf-8")
    result = reconcile_payroll(_wages("9007199254740992.02"), MONTH, path)
    assert result["汇总"]["银行减试算"] == "-0.01"
    assert result["待复核"][0]["差额"] == "-0.01"


def test_split_payment_keeps_all_lines_even_if_exact(tmp_path: Path) -> None:
    path = _bank(tmp_path, "2026-09,001,A,1.1\n\n2026-09,001,B,2.22")
    result = reconcile_payroll(_wages("3.32"), MONTH, path)
    assert result["汇总"]["银行笔数"] == 2
    (issue,) = result["待复核"]
    assert issue["差额"] == "0.00" and "多笔" in issue["问题"]
    assert issue["回单明细"] == [
        {"回单行": 2, "流水号": "A", "金额": "1.10"},
        {"回单行": 4, "流水号": "B", "金额": "2.22"},
    ]


def test_reused_reference_flags_both_employees(tmp_path: Path) -> None:
    path = _bank(tmp_path, "2026-09,001,A,10\n2026-09,002, A ,20")
    result = reconcile_payroll(_wages("10", "20"), MONTH, path)
    assert result["流水号"] == ["A"]
    assert len(result["待复核"]) == 2
    assert all("重复流水号" in item["问题"] for item in result["待复核"])


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        ("2026-09,001, ,10", "缺少流水号"),
        ("2026-09,,A,10", "缺少工号"),
        ("2026-09,001,A,5\n2026-09,001,A,5", "重复流水号"),
        ("2026-10,001,A,10", "跨月"),
    ],
)
def test_non_unique_or_missing_identifiers(tmp_path: Path, line: str, reason: str) -> None:
    result = reconcile_payroll(_wages("10"), MONTH, _bank(tmp_path, line))
    assert result["汇总"]["状态"] == "待复核"
    assert any(reason in row["问题"] for row in result["待复核"])


def test_other_month_never_enters_current_totals_or_hides_duplicate(tmp_path: Path) -> None:
    path = _bank(tmp_path, "2026-09,001,A,10\n2026-10,001,A,20")
    report = _wages("10", "20")
    report["工资明细"][1].update({"月份": "2026-10", "工号": "001"})
    result = reconcile_payroll(report, MONTH, path)
    assert result["汇总"]["银行合计"] == result["汇总"]["试算实发合计"] == "10.00"
    assert len(result["待复核"]) == 2
    assert "重复流水号" in result["待复核"][0]["问题"]
    assert "跨月" in result["待复核"][1]["问题"]


def test_negative_salary_cannot_cancel_a_shortfall(tmp_path: Path) -> None:
    result = reconcile_payroll(_wages("-5", "100"), MONTH, _bank(tmp_path, "2026-09,002,B,95"))
    assert result["汇总"]["银行减试算"] == "0.00"
    assert "为负" in result["待复核"][0]["问题"]
    assert result["待复核"][1]["差额"] == "-5.00"


@pytest.mark.parametrize(
    ("nets", "rows"),
    [((), ""), (("0.00",), ""), ((), "2026-09,001,A,10")],
)
def test_empty_inputs_never_pass(tmp_path: Path, nets: tuple[str, ...], rows: str) -> None:
    result = reconcile_payroll(_wages(*nets), MONTH, _bank(tmp_path, rows))
    assert result["汇总"]["状态"] == "待复核" and result["待复核"]


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("", "表头"),
        ("月份,工号,金额", "表头"),
        ("月份,工号,金额,金额", "表头"),
        (HEADER + "2026-09,001,A,1,2", "第2行.*列数"),
        (HEADER + '2026-09,001,"A,1', "CSV"),
        (HEADER + '2026-09,001,"A\nB",1', "控制字符"),
        (HEADER + "2026-13,001,A,1", "第2行.*月份"),
        (HEADER + "2026-09,001,A,0", "第2行.*金额"),
        (HEADER + "2026-09,001,A,-1", "第2行.*金额"),
        (HEADER + "2026-09,001,A,1.001", "第2行.*金额"),
        (HEADER + "2026-09,001,A,1e0", "第2行.*金额"),
        (HEADER + "2026-09,001,A,NaN", "第2行.*金额"),
    ],
)
def test_bad_csv_raises_with_context(tmp_path: Path, text: str, reason: str) -> None:
    path = tmp_path / "回单.csv"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match=reason):
        reconcile_payroll(_wages("1"), MONTH, path)


def test_missing_or_unreadable_receipts_are_not_empty_payments(tmp_path: Path) -> None:
    path = tmp_path / "回单.csv"
    with pytest.raises(ValueError, match="无法读取银行回单"):
        reconcile_payroll(_wages("1"), MONTH, path)
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(ValueError, match="UTF-8"):
        reconcile_payroll(_wages("1"), MONTH, path)


def test_malformed_payroll_or_invalid_month_stops(tmp_path: Path) -> None:
    path = _bank(tmp_path, "2026-09,001,A,1")
    with pytest.raises(ValueError, match="月份"):
        reconcile_payroll(_wages("1"), "2026-9", path)
    with pytest.raises(ValueError, match="工资明细"):
        reconcile_payroll({}, MONTH, path)
    with pytest.raises(ValueError, match="试算实发"):
        reconcile_payroll(_wages("1.001"), MONTH, path)
    report = _wages("1", "1")
    report["工资明细"][1]["工号"] = "001"
    with pytest.raises(ValueError, match="工号重复"):
        reconcile_payroll(report, MONTH, path)
