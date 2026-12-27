"""经营分析与本地学习回归，含真实 XLSX 工作簿的禁网导入。"""

from __future__ import annotations

import json
import socket
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from warden_agent import cli
from warden_agent.finance import build_finance_agent
from warden_agent.finance.tables import _sheet

EXAMPLES = Path(__file__).resolve().parents[1] / "src/warden_agent/finance/examples"
BOOK = EXAMPLES / "finance.xlsx"


def _table(tmp_path, name, *rows):
    header = (EXAMPLES / f"{name}.csv").read_text(encoding="utf-8").splitlines()[0]
    path = tmp_path / f"{name}.csv"
    path.write_text("\n".join([header, *rows]), encoding="utf-8-sig")
    return path


def _report(question, **kwargs):
    result = json.loads(build_finance_agent(as_json=True, **kwargs).chat(question))
    assert len(result["报告"]) == 1
    return next(iter(result["报告"].values()))


def test_excel_and_csv_match_without_network(monkeypatch, capsys):
    def blocked(*args, **kwargs):
        pytest.fail("离线财务流程尝试连接网络")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    monkeypatch.setattr(cli, "_client", blocked)
    before = BOOK.read_bytes()
    cli.main(["finance", "--excel", str(BOOK), "--json"])
    result = json.loads(capsys.readouterr().out)
    assert len(result["工作表"]) == 10
    assert len(result["报告"]) == 9
    assert "工资表" in result["工作表"][4]
    assert (
        result["报告"]
        == json.loads(build_finance_agent(demo=True, as_json=True).chat("完整报告"))["报告"]
    )
    assert BOOK.read_bytes() == before


def _mock_sheet(rows):
    def cell(v):
        return SimpleNamespace(
            value=v, data_type="f" if v == "=1" else "s", coordinate="C3", number_format="00000"
        )

    return SimpleNamespace(
        title="数据",
        reset_dimensions=lambda: None,
        iter_rows=lambda: ([cell(x) for x in r] for r in rows),
    )


def test_header_identification_aliases_offset_and_dates():
    kind, table = _sheet(
        _mock_sheet(
            [
                ["导出清单"],
                [None, "交易流水号", "交易金额（元）", "交易日期"],
                [None, 123, -12.5, date(2026, 9, 20)],
            ]
        )
    )
    assert kind == "bank" and table.line == 2
    assert table.header == ["流水号", "金额", "日期"]
    assert table.rows == [(3, ["00123", "-12.5", "2026-09-20"])]


@pytest.mark.parametrize(
    ("rows", "error"),
    [
        ([["日期", "金额"], ["2026-09-01", "=1"]], "公式"),
        ([["日期", "金额"], ["2026-09-01", 2, 10]], "范围外"),
        ([["日期", "金额", "交易金额"], ["2026-09-01", 2, 2]], "重复"),
        ([["日期", "单价"], ["2026-09-01", 2]], "无法识别"),
        ([["标题"]] * 10 + [["日期", "金额"]], "前10行"),
        ([["日期", "金额"]], "缺少"),
    ],
)
def test_excel_rejects_incomplete_or_ambiguous_data(rows, error):
    with pytest.raises(ValueError, match=error):
        _sheet(_mock_sheet(rows))


def test_no_mixing_duplicate_sources(tmp_path):
    with pytest.raises(ValueError, match="重复提供"):
        build_finance_agent(excel=BOOK, payroll=EXAMPLES / "payroll.csv")
    with pytest.raises(ValueError, match="不可混用"):
        build_finance_agent(excel=BOOK, demo=True)
    broken = tmp_path / "bad.xlsx"
    broken.write_bytes(b"not-a-workbook")
    with pytest.raises(ValueError, match="损坏"):
        build_finance_agent(excel=broken)


def test_aging_boundaries_do_not_net_payables(tmp_path):
    cutoff = date(2026, 9, 30)
    rows = [
        f"{cutoff},应收,R{i},A,2025-01-01,{cutoff - timedelta(days=d)},10.01"
        for i, d in enumerate([-1, 0, 1, 30, 31, 60, 61, 90, 91, 180, 181])
    ]
    path = _table(tmp_path, "aging", *rows, "2026-09-30,应付,P,A,2025-08-01,2026-09-29,110.11")
    report = _report("应收应付账龄分析", aging=path)
    assert report["汇总"]["应收未结"] == report["汇总"]["应付未结"] == "110.11"
    assert report["汇总"]["应收逾期"] == "90.09"
    assert [b["应收"] for b in report["按逾期天数分组"]] == ["20.02"] * 5 + ["10.01"]
    assert report["未结明细"][1]["逾期天数"] == 0
    assert "不能推算" in _report("2026年8月账龄", aging=path)["汇总"]["状态"]


@pytest.mark.parametrize(
    ("item", "error"),
    [
        ("2026-09-30,应收,R,A,2025-09-01,2026-09-29,1", "单据号重复"),
        ("2026-09-29,应收,S,A,2025-09-01,2026-09-29,1", "基准日"),
        ("2026-09-30,应收,S,A,2026-10-01,2026-10-01,1", "发生日期"),
    ],
)
def test_bad_snapshot(tmp_path, item, error):
    path = _table(tmp_path, "aging", "2026-09-30,应收,R,A,2025-09-01,2026-09-29,1", item)
    with pytest.raises(ValueError, match=error):
        build_finance_agent(aging=path)


def test_depreciation_all_months_and_stop(tmp_path):
    assets = _table(
        tmp_path,
        "assets",
        "2026-01,F,设备,2025-12,101,1,3,",
        "2026-01,G,车,2025-12,101,1,3,2026-01",
    )
    agent = build_finance_agent(assets=assets, as_json=True)
    months = ["2025-11", "2025-12", "2026-01", "2026-02", "2026-03"]
    rows = [json.loads(agent.chat(m + "折旧"))["报告"]["固定资产折旧"]["折旧明细"] for m in months]
    assert [r[0]["本月折旧"] for r in rows] == ["0.00", "33.33", "33.34", "33.33", "0.00"]
    assert rows[-1][0]["折旧后净值"] == "1.00"
    assert rows[2][1]["状态"] == "已停止"
    assert rows[-1][1]["累计折旧"] == "33.33"


@pytest.mark.parametrize(
    ("line", "error"),
    [
        ("2026-01,F,设备,2025-12,101,102,3,", "残值"),
        ("2026-01,F,设备,2025-12,101,1,0,", "月数"),
        ("2026-01,F,设备,2025-12,101,1,3,2025-11", "停止"),
    ],
)
def test_bad_depreciation(tmp_path, line, error):
    with pytest.raises(ValueError, match=error):
        build_finance_agent(assets=_table(tmp_path, "assets", line))


def test_cost_allocation_exact_deterministic_and_per_month(tmp_path):
    rows = [f"2026-01,{key},零件,3,1.02,2,0.25,0.02" for key in "CAB"]
    rows.append("2026-02,A,零件,3,1.02,2,0,0")
    for order in [rows, rows[::-1]]:
        path = _table(tmp_path, "costs", *order)
        report = _report("2026年1月成本核算", costs=path)
        assert report["汇总"]["完工总成本"] == "9.08"
        assert {b["批次号"]: b["分摊制造费用"] for b in report["批次明细"]} == {
            "A": "0.01",
            "B": "0.01",
            "C": "0.00",
        }
        assert _report("成本核算", costs=path)["汇总"]["完工总成本"] == "12.10"


@pytest.mark.parametrize(
    ("rows", "error"),
    [
        (["2026-01,A,零件,3,1,2,0,0.01"], "分配工时"),
        (["2026-01,A,零件,0,1,2,1,2"], "完工数量"),
        (["2026-01,A,零件,3,1,2,1,2", "2026-01,B,零件,3,1,2,1,1"], "不一致"),
        (["2026-01,A,零件,3,1,2,1,2"] * 2, "重复"),
    ],
)
def test_cost_bad_inputs(tmp_path, rows, error):
    with pytest.raises(ValueError, match=error):
        build_finance_agent(costs=_table(tmp_path, "costs", *rows))


def test_forecast_cutoff_rollover_and_no_future_leak(tmp_path):
    path = _table(
        tmp_path,
        "cashflow",
        "2026-12,16,20,2",
        "2026-10,10,20,12",
        "2026-11,14,20,6",
        "2027-01,90000,1,90001",
    )
    report = _report("2026-12现金流预测", cashflow=path)
    first = report["未来三个月"][0]
    assert first["预测月"] == "2027-01" and first["流入"] == "14.33"
    assert first["期末"] == "-3.67" and report["待复核"][0]["缺口"] == "3.67"
    assert report["汇总"]["逐月回测次数"] == 0
    assert _report("现金流预测", cashflow=path)["汇总"]["逐月回测次数"] == 1
    for m in report["未来三个月"]:
        assert Decimal(m["期初"]) + Decimal(m["净流量"]) == Decimal(m["期末"])


@pytest.mark.parametrize("tail", [[], ["2026-04,1,1,1"], ["2026-03,1,1,2"]])
def test_bad_history_withholds_projection(tmp_path, tail):
    path = _table(tmp_path, "cashflow", "2026-01,1,1,1", "2026-02,1,1,1", *tail)
    report = _report("预测现金流", cashflow=path)
    assert report["待复核"] and not report["未来三个月"]


def test_isolation_forest_is_local_stable_and_does_not_force_outliers(tmp_path):
    values = [100 + i % 5 for i in range(130)] + [9999]
    rows = [f"2026-09-20,{v},X{i}," for i, v in enumerate(values)]
    scores = []
    for order in [rows, rows[::-1]]:
        report = _report("本地机器学习异常检测", bank=_table(tmp_path, "bank", *order))
        assert report["汇总"]["已评分行数"] == 131
        assert report["待复核"][0]["金额绝对值"] == "9999.00"
        scores.append(report["待复核"][0]["异常分"])
    assert scores[0] == scores[1] and scores[0] > 0.65
    for small in [rows[:15], [rows[0]] * 32]:
        r = _report("异常检测", bank=_table(tmp_path, "bank", *small))
        assert not r["待复核"] and r["汇总"]["已评分行数"] == 0
        assert r["汇总"]["跳过行数"] == len(small)
