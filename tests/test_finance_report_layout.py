"""用模拟凭证经三表模块生成真实输入，检验模板分组、现金拆分及拒报。"""

import json
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance import journal_store as store
from warden_agent.finance.report_layout import render_layout
from warden_agent.finance.statements import statements

type Row = dict[str, Any]
type History = dict[str, list[Row]]
A, B = "2025-12", "2026-01"
CHART = {
    "银行存款": "资产",
    "库存现金": "资产",
    "设备": "资产",
    "应收": "资产",
    "借款": "负债",
    "资本": "权益",
    "本年利润": "权益",
    "销售": "收入",
    "服务": "收入",
    "手续费": "费用",
    "在制": "成本",
}
CASH = ["银行存款", "库存现金"]
LABELS = {
    f"{A}/1": "筹资",
    f"{A}/2": "经营",
    f"{B}/3": "经营",
    f"{B}/4": "投资",
    f"{B}/5": "筹资",
    f"{B}/6": "经营",
}


def _voucher(month: str, key: int, amounts: dict[str, int], *, closing: bool = False) -> Row:
    day = f"{month}-31"
    number = f"ADJ-P-{month}" if closing else str(key)
    lines = [
        {"account": name, "kind": CHART[name], "debit": max(value, 0), "credit": max(-value, 0)}
        for name, value in amounts.items()
    ]
    source = f"adjust:period:{month}" if closing else f"manual:{key}"
    return {
        "book": "模拟",
        "id": key,
        "day": day,
        "number": number,
        "lines": lines,
        "source": source,
        "digest": store._hash(["模拟", day, number, lines, source]),
    }


@pytest.fixture
def history() -> History:
    return {
        A: [
            _voucher(A, 1, {"银行存款": 1000, "库存现金": 100, "资本": -1100}),
            _voucher(A, 2, {"银行存款": 80, "销售": -80}),
        ],
        B: [
            _voucher(B, 3, {"银行存款": 150, "销售": -100, "服务": -50}),
            _voucher(B, 4, {"银行存款": -20, "设备": 20}),
            _voucher(B, 5, {"银行存款": 230, "借款": -230}),
            _voucher(B, 6, {"银行存款": -35, "库存现金": 30, "手续费": 5}),
            _voucher(B, 7, {"应收": 60, "销售": -60}),
            _voucher(B, 8, {"销售": 160, "服务": 50, "手续费": -5, "本年利润": -205}, closing=True),
            _voucher(B, 9, {"在制": 13, "应收": -13}),
        ],
    }


def _cash(name: str, activity: str, side: str, account: str) -> Row:
    return {"name": name, "activity": activity, "direction": side, "accounts": [account]}


@pytest.fixture
def config(history: History) -> Row:
    return {
        "rows": [
            {"name": "货币资金", "accounts": CASH.copy()},
            {"name": "其他资产", "accounts": ["设备", "应收"]},
            {"name": "融资负债", "accounts": ["借款"]},
            {"name": "所有者权益科目", "accounts": ["资本", "本年利润"]},
            {"name": "产品成本", "accounts": ["在制"]},
            {"name": "营业收入", "accounts": ["销售", "服务"]},
            {"name": "财务费用", "accounts": ["手续费"]},
        ],
        "cash_rows": [
            _cash("销售收款", "经营", "流入", "销售"),
            _cash("服务收款", "经营", "流入", "服务"),
            _cash("手续费支出", "经营", "流出", "手续费"),
            _cash("设备购置", "投资", "流出", "设备"),
            _cash("借款到账", "筹资", "流入", "借款"),
            _cash("出资到账", "筹资", "流入", "资本"),
        ],
        "compare": statements(history, A, A, cash_accounts=CASH, classifications=LABELS),
    }


@pytest.fixture
def report(history: History) -> Row:
    return statements(history, B, B, cash_accounts=CASH, classifications=LABELS)


def test_sample_config() -> None:
    base = statements(
        {B: [_voucher(B, 1, {"银行存款": 2**60 + 1, "销售": -(2**60 + 1)})]},
        B,
        B,
        cash_accounts=["银行存款"],
        classifications={f"{B}/1": "经营"},
    )
    base["台账核对"] = {"核对状态": "无已启用台账"}
    layout: Row = {
        "rows": [
            {"name": "货币资金", "accounts": ["银行存款"]},
            {"name": "营业收入", "accounts": ["销售"]},
        ],
        "cash_rows": [_cash("销售收款", "经营", "流入", "销售")],
    }
    result = render_layout(base, layout)
    assert result["现金流量表"]["明细"][0]["本期"] == 2**60 + 1
    assert "比较期" not in result["利润表"]["明细"][0]
    assert "未经审定" in result["口径"]


def test_group_compare_and_trace(report: Row, config: Row) -> None:
    original = deepcopy((report, config))
    result = render_layout(report, config)
    assert (report, config) == original
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    assert all(c["通过"] and c["差额"] == 0 for c in result["勾稽"])
    assert any(c["项目"] == "期末资产等于负债和权益" for c in result["勾稽"])
    assert {c["期间"] for c in result["勾稽"]} == {"本期", "比较期"}
    assert result["汇总"]["比较期"]["截止月份"] == A
    assets = result["资产负债表"]
    assert assets["期末"]["未结转成本"] == 13
    bank = assets["明细"][0]
    assert (bank["期初"], bank["本期"], bank["比较期"], bank["增减"]) == (1180, 1535, 1180, 355)
    assert bank["期初凭证"] == [f"{A}/1", f"{A}/2"]
    profit = result["利润表"]
    assert profit["净利润"] == 205 and profit["比较期"]["净利润"] == 80
    income = profit["明细"][0]
    assert (income["本期"], income["比较期"], income["增减"]) == (210, 80, 130)
    assert income["结转净额"] == -210
    assert income["本期凭证"].count(f"{B}/3") == 1
    assert income["比较期凭证"] == [f"{A}/2"]
    assert result["凭证追溯"][f"{B}/3"]["voucher_id"] == 3
    assert result["凭证追溯"] == report["凭证追溯"]
    assert "manual:" not in json.dumps(result)
    reversed_trace = dict(reversed(list(report["凭证追溯"].items())))
    assert render_layout({**report, "凭证追溯": reversed_trace}, config) == result


def test_internal_transfer_kept_out_of_cash_rows() -> None:
    entry = _voucher(B, 1, {"银行存款": -12, "库存现金": 12})
    base = statements({B: [entry]}, B, B, cash_accounts=CASH)
    config = {"rows": [{"name": "货币资金", "accounts": CASH}], "cash_rows": []}
    result = render_layout(base, config)
    assert result["现金流量表"]["明细"] == []
    assert result["现金流量表"]["现金净增加额"] == 0
    assert result["补充资料"]["内部互转"] == [{"凭证": f"{B}/1", "金额": 12}]
    assert result["资产负债表"]["明细"][0]["本期凭证"] == [f"{B}/1"]


def test_cash_split_and_profit_bridge(report: Row, config: Row) -> None:
    result = render_layout(report, config)
    cash = result["现金流量表"]
    assert cash["现金净增加额"] == 355
    assert [r["本期"] for r in cash["明细"]] == [100, 50, 5, 20, 230, 0]
    assert [r["比较期"] for r in cash["明细"]] == [80, 0, 0, 0, 0, 1100]
    assert cash["明细"][0]["拆分"] == [{"凭证": f"{B}/3", "金额": 100}]
    assert cash["明细"][1]["拆分"] == [{"凭证": f"{B}/3", "金额": 50}]
    assert cash["明细"][0]["比较期拆分"] == [{"凭证": f"{A}/2", "金额": 80}]
    assert cash["经营"]["净额"] == 145
    assert cash["投资"]["净额"] == -20
    assert cash["筹资"]["净额"] == 230
    bridge = result["补充资料"]
    assert bridge["内部互转"] == [{"凭证": f"{B}/6", "金额": 30}]
    assert bridge["差异明细"] == [
        {"凭证": f"{B}/7", "损益影响": 60, "经营净流量": 0, "差额": -60},
    ]
    assert bridge["调整合计"] == -60 and bridge["比较期"]["调整合计"] == 0


def test_ambiguous_cash_is_not_prorated(history: History, config: Row) -> None:
    history[B][0] = _voucher(B, 3, {"银行存款": 140, "应收": 10, "销售": -100, "服务": -50})
    base = statements(history, B, B, cash_accounts=CASH, classifications=LABELS)
    with pytest.raises(ValueError, match="无法唯一拆分"):
        render_layout(base, config)
    config["cash_rows"][0]["accounts"].append("服务")
    config["cash_rows"].pop(1)
    assert render_layout(base, config)["现金流量表"]["明细"][0]["本期"] == 140


@pytest.mark.parametrize(
    ("table", "key", "value"),
    [
        ("汇总", "本期凭证数", 7.0),
        ("汇总", "全部通过", 1),
        ("利润表", "收入", 210.0),
        ("利润表", "净利润", 204),
        ("现金流量表", "待拆分双向金额", False),
        ("现金流量表", "流出", None),
        ("资产负债表", "期初", {}),
        ("凭证追溯", f"{B}/3", {}),
    ],
)
def test_reject_malformed(report: Row, config: Row, table: str, key: str, value: Any) -> None:
    report[table][key] = value
    with pytest.raises(ValueError):
        render_layout(report, config)


def test_reject_unchecked_or_tampered(history: History, report: Row, config: Row) -> None:
    pending = statements(history, B, B, cash_accounts=CASH)
    with pytest.raises(ValueError, match="复核"):
        render_layout(pending, config)
    with pytest.raises(ValueError, match="台账"):
        render_layout({**report, "台账核对": {"核对状态": "有差异"}}, config)
    with pytest.raises(ValueError, match="勾稽"):
        render_layout({**report, "勾稽": []}, config)
    broken = deepcopy(report)
    broken["利润表"]["明细"][0]["本期凭证"] = []
    with pytest.raises(ValueError, match="利润表"):
        render_layout(broken, config)
    report["凭证追溯"][f"{B}/3"]["voucher_id"] = 1
    with pytest.raises(ValueError, match="重复"):
        render_layout(report, config)


def test_reject_bad_comparison(report: Row, config: Row) -> None:
    with pytest.raises(ValueError, match="早于"):
        render_layout(report, {**config, "compare": report})
    old = config["compare"]
    old["汇总"]["账套"] = "其他"
    with pytest.raises(ValueError, match="同账套"):
        render_layout(report, config)
    old["汇总"]["账套"] = "模拟"
    old["凭证追溯"][f"{A}/2"]["凭证摘要"] = "0" * 64
    with pytest.raises(ValueError, match="历史不一致"):
        render_layout(report, config)


@pytest.mark.parametrize("field", ["rows", "cash_rows"])
def test_mapping_must_be_complete_and_exclusive(report: Row, config: Row, field: str) -> None:
    rows = config[field]
    missing = rows.pop()
    with pytest.raises(ValueError, match="未映射"):
        render_layout(report, config)
    rows.extend([missing, {**missing, "name": "新的行"}])
    with pytest.raises(ValueError, match="重复映射"):
        render_layout(report, config)
    rows[-1] = missing
    with pytest.raises(ValueError, match="行名重复"):
        render_layout(report, config)


def test_reject_invalid_template(report: Row, config: Row) -> None:
    with pytest.raises(ValueError, match="未知字段"):
        render_layout({**report, "外加字段": 42}, config)
    with pytest.raises(ValueError):
        render_layout(report, {**config, "法定审定": True})
    config["cash_rows"][0]["direction"] = "净额"
    with pytest.raises(ValueError, match="现金细分"):
        render_layout(report, config)
    config["rows"][0]["accounts"].append("销售")
    with pytest.raises(ValueError, match="跨科目"):
        render_layout(report, config)
