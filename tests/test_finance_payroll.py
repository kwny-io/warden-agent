"""用固定预期金额复核离线工资，特别检查总额相抵和半分边界。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from warden_agent import cli
from warden_agent.finance import build_finance_agent

HEADER = (
    "月份,工号,月基本工资,应计薪天数,实际计薪天数,加班小时,加班时薪,奖金,津贴,"
    "个人社保,个人公积金,代扣个税,其他扣款"
)
LINE = "2026-09,001,6600,22,20.5,2.5,60,300,100,480,330,25,15"


def _file(folder: Path, rows: str, paid: bool = False) -> Path:
    path = folder / "工资.csv"
    path.write_text(HEADER + (",已发金额" if paid else "") + "\n" + rows, encoding="utf-8-sig")
    return path


def _report(path: Path, question: str = "工资试算") -> dict:
    reply = build_finance_agent(payroll=path, as_json=True).chat(question)
    return json.loads(reply)["报告"]["工资试算"]


def test_cli_payroll_demo_catches_offsetting_errors(capsys):
    cli.main(["finance", "--demo", "--ask", "计算工资", "--json"])
    reports = json.loads(capsys.readouterr().out)["报告"]
    assert list(reports) == ["工资试算"]
    report = reports["工资试算"]
    summary = report["汇总"]
    assert summary["应发合计"] == "20900.00"
    assert summary["扣款合计"] == "2540.00"
    assert summary["试算实发合计"] == summary["已核对部分已发合计"] == "18360.00"
    assert summary["已发减试算（已核对部分）"] == "0.00"
    assert [row["试算实发"] for row in report["工资明细"]] == ["7910.00", "5850.00", "4600.00"]
    assert [
        (row["工号"], row["问题"], row["差额"], row["工资表行"]) for row in report["待复核"]
    ] == [
        ("E002", "疑似少发", "50.00", 3),
        ("E003", "疑似多发", "50.00", 4),
    ]


@pytest.mark.parametrize(
    "question",
    [
        "工资试算",
        "请帮我计算一下2026年9月的工资",
        "试算工资",
        "核算薪资",
        "应发和实发是多少",
    ],
)
def test_payroll_only_no_ledger_required(tmp_path, question):
    result = _report(_file(tmp_path, LINE), question)
    row = result["工资明细"][0]
    assert row["工号"] == "001"
    assert row["计薪基本工资"] == "6150.00"
    assert row["加班费"] == "150.00"
    assert row["扣款"] == "850.00"
    assert row["试算实发"] == "5850.00"
    assert row["已发"] == "未提供"
    assert result["汇总"]["已核对人次"] == 0
    assert not result["待复核"]


def test_payroll_round_each_component_once(tmp_path):
    # 基本工资 100.005 和加班费 0.005 各自进位，禁止先舍入日薪。
    data = _file(tmp_path, "2026-09,001,200.01,22,11,0.5,0.01,0,0,0,0,0,0")
    row = _report(data)["工资明细"][0]
    assert row["计薪基本工资"] == "100.01"
    assert row["加班费"] == "0.01"
    assert row["试算实发"] == "100.02"


def test_unreported_payment_differs_from_zero_and_month_isolation(tmp_path):
    lines = LINE + ",\n" + LINE.replace("2026-09", "2026-10") + ",0"
    data = _file(tmp_path, lines, paid=True)
    report = _report(data)
    assert report["汇总"]["计薪人次"] == 2
    assert report["汇总"]["未提供已发金额人次"] == report["汇总"]["已核对人次"] == 1
    assert report["汇总"]["已发减试算（已核对部分）"] == "-5850.00"
    assert report["待复核"][0]["工资表行"] == 3
    assert _report(data, "2026-09工资")["待复核"] == []
    assert _report(data, "2026-11工资")["汇总"]["状态"] == "本期无工资记录"


def test_negative_net_is_flagged_instead_of_offsetting(tmp_path):
    bad = "2026-09,002,5000,22,0,0,0,0,0,100,0,0,0"
    report = _report(_file(tmp_path, LINE + "\n" + bad))
    assert "暂停汇总" in report["汇总"]["试算实发合计"]
    assert report["待复核"][0]["超出"] == "100.00"


@pytest.mark.parametrize(
    ("source", "changed", "error"),
    [
        ("2026-09", "2026-13", "月份"),
        (",22,", ",0,", "计薪天数"),
        ("20.5", "23", "计薪天数"),
        ("20.5", "-0.5", "实际计薪天数"),
        ("2.5,60", "721,60", "加班小时"),
        ("2.5,60", "2.5,0", "加班时薪"),
        ("480,330", "480,", "个人公积金"),
        ("25,15", ",15", "代扣个税"),
        ("6600", "6600.001", "月基本工资"),
    ],
)
def test_unknown_or_bad_values_stop_with_line_number(tmp_path, source, changed, error):
    with pytest.raises(ValueError, match="第2行.*" + error):
        _report(_file(tmp_path, LINE.replace(source, changed)))


def test_duplicate_staff_month_and_no_demo_mixing(tmp_path):
    path = _file(tmp_path, LINE + "\n" + LINE)
    with pytest.raises(ValueError, match="第2、3行同月工号重复"):
        _report(path)
    with pytest.raises(ValueError, match="不可混用"):
        build_finance_agent(demo=True, payroll=path)


def test_cli_does_not_change_source(tmp_path, capsys):
    data = _file(tmp_path, LINE)
    original = data.read_bytes()
    cli.main(["finance", "--payroll", str(data), "--ask", "工资试算"])
    output = capsys.readouterr().out
    assert "5850.00" in output and "凭证核算" not in output
    assert data.read_bytes() == original
