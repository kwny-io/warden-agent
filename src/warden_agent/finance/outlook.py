"""F906。以核验后的月度凭证为样本，滚动回测基线，再叠加新增合同计划。

单次预测只使用截至 end 的数据。合同按确认收入、结转成本、收款、付款分别填写，
可跨月分期。回测只评估历史基线，避免把现在才知道的合同用于过去的预测。
"""

from typing import Any

from warden_agent.finance import journal_store as store
from warden_agent.finance.general_ledger import general_ledger
from warden_agent.finance.statements import _options
from warden_agent.finance.verified_history import History

type Data = dict[str, Any]

_METRICS = ("收入", "成本", "现金净流量", "在产成本净变动")
_AMOUNTS = ("revenue", "cost", "collection", "payment")
_DEFAULT_CASH = ("银行存款", "库存现金", "现金")


def _month_index(month: str) -> int:
    return (int(month[:4]) - 1) * 12 + int(month[5:]) - 1


def _month(index: int) -> str:
    year, m = divmod(index, 12)
    if year >= 9999:
        raise ValueError("预测结果超出支持的日历范围")
    return f"{year + 1:04d}-{m + 1:02d}"


def _ratio(total: int, count: int) -> int:
    """四舍五入，半分向远离零方向舍入，保持整数精度。"""
    result = (2 * abs(total) + count) // (2 * count)
    return -result if total < 0 else result


def _cash_names(ledger: Data, config: Data) -> set[str]:
    chart = ledger["科目表"]
    names = config.get("cash_accounts", [name for name in _DEFAULT_CASH if name in chart])
    cash = _options(names, None)
    if any(chart.get(name) != "资产" for name in cash):
        raise ValueError("现金科目必须是截至期末已有的资产科目")
    return cash


def _actuals(ledger: Data, cash: set[str]) -> list[Data]:
    first = _month_index(ledger["起始月份"])
    stop = _month_index(ledger["截止月份"]) + 1
    rows: list[Data] = [
        {"月份": _month(i), "业务凭证数": 0, "建账现金": 0, **dict.fromkeys(_METRICS, 0)}
        for i in range(first, stop)
    ]
    for line in ledger["明细账"]:
        source = line["来源"]
        if source.startswith(("adjust:period:", "adjust:year:")):
            continue
        row = rows[_month_index(line["日期"][:7]) - first]
        delta = line["借方"] - line["贷方"]
        if source.startswith("opening:"):
            if line["科目"] in cash:
                row["建账现金"] += delta
            continue
        if line["分录序号"] == 1:
            row["业务凭证数"] += 1
        if line["类别"] == "收入":
            row["收入"] -= delta
        elif line["类别"] == "费用":
            row["成本"] += delta
        elif line["类别"] == "成本":
            row["在产成本净变动"] += delta
        if line["科目"] in cash:
            row["现金净流量"] += delta

    if not any(row["业务凭证数"] for row in rows):
        raise ValueError("预测区间内没有可用的业务凭证")
    balances = [r for r in ledger["总账"] if r["科目"] in cash]
    amount = sum(r["期初余额"] for r in balances)
    for row in rows:
        amount += row["建账现金"] + row["现金净流量"]
        row["期末现金"] = amount
    if amount != sum(r["期末余额"] for r in balances):
        raise ValueError("历史现金净流量和总账期末余额不一致")
    return rows


def _contracts(items: object, months: list[str]) -> list[Data]:
    if not isinstance(items, list):
        raise ValueError("合同计划必须为列表")
    seen = set()
    rows = []
    required = {"id", "month"}
    for item in items:
        if (
            not isinstance(item, dict)
            or not required <= item.keys()
            or item.keys() - required - set(_AMOUNTS)
        ):
            raise ValueError("合同字段不正确")
        key, month = item["id"], item["month"]
        store._text(key, "合同编号")
        store._date(month, monthly=True)
        if month not in months or (key, month) in seen:
            raise ValueError("合同月份超出预测窗口或合同同月重复")
        seen.add((key, month))
        amounts = {name: item.get(name, 0) for name in _AMOUNTS}
        if any(type(x) is not int or not 0 <= x < 2**63 for x in amounts.values()) or not any(
            amounts.values()
        ):
            raise ValueError("合同金额须为非负整数分，且至少有一项非零")
        rows.append({"id": key, "month": month, **amounts})
    return sorted(rows, key=lambda row: (row["month"], row["id"]))


def _baseline(rows: list[Data], n: int, window: int, season: int, offset: int = 0) -> Data:
    """仅取 rows[:n]。多步预测固定训练截止日，季节项循环引用最近一个实测周期。"""
    recent = rows[max(n - window, 0) : n]
    peer = rows[n - season + offset % season] if season and n >= season else None
    count = len(recent)
    estimates = {}
    for name in _METRICS:
        total = sum(row[name] for row in recent)
        estimates[name] = (
            _ratio(total + peer[name] * count, 2 * count) if peer else _ratio(total, count)
        )
    return {
        "训练截至": rows[n - 1]["月份"],
        "季节参照": peer["月份"] if peer else None,
        "基线": estimates,
    }


def _backtest(rows: list[Data], window: int, season: int) -> Data:
    trials = []
    for index in range(1, len(rows)):
        forecast = _baseline(rows, index, window, season)
        actual = {k: rows[index][k] for k in _METRICS}
        errors = {k: abs(forecast["基线"][k] - actual[k]) for k in _METRICS}
        trials.append({"月份": rows[index]["月份"], **forecast, "实际": actual, "绝对误差": errors})
    scores = {}
    for name in _METRICS:
        error = sum(row["绝对误差"][name] for row in trials)
        denominator = sum(abs(row["实际"][name]) for row in trials)
        scores[name] = {
            "平均绝对误差": _ratio(error, len(trials)) if trials else None,
            "加权绝对百分比误差基点": _ratio(error * 10000, denominator) if denominator else None,
        }
    return {"回测月数": len(trials), "指标": scores, "逐月": trials}


def _project(
    rows: list[Data], months: list[str], contracts: list[Data], window: int, season: int
) -> list[Data]:
    changes = {m: dict.fromkeys(_METRICS, 0) for m in months}
    for item in contracts:
        change = changes[item["month"]]
        change["收入"] += item["revenue"]
        change["成本"] += item["cost"]
        change["现金净流量"] += item["collection"] - item["payment"]
    result = []
    cash = rows[-1]["期末现金"]
    for offset, month in enumerate(months):
        forecast = _baseline(rows, len(rows), window, season, offset)
        values = {key: forecast["基线"][key] + changes[month][key] for key in _METRICS}
        cash += values["现金净流量"]
        result.append(
            {"月份": month, **forecast, "合同增量": changes[month], **values, "期末现金": cash}
        )
    return result


def outlook(history: History, start: str, end: str, *, config: Data | None = None) -> Data:
    """历史按自然月闭区间，预测从下月起。season 为 0 时关闭季节项。"""
    if config is None:
        config = {}
    if not isinstance(config, dict) or config.keys() - {
        "window",
        "horizon",
        "season",
        "contracts",
        "cash_accounts",
    }:
        raise ValueError("预测配置字段不正确")
    window, horizon, season = (
        config.get("window", 3),
        config.get("horizon", 3),
        config.get("season", 12),
    )
    if (
        any(type(x) is not int for x in (window, horizon, season))
        or min(window, horizon) < 1
        or season < 0
    ):
        raise ValueError("移动窗口、预测月数应为正整数，季节周期应为非负整数")
    ledger = general_ledger(history, start, end)
    index = _month_index(end)
    _month(index + horizon)
    months = [_month(index + i + 1) for i in range(horizon)]
    contracts = _contracts(config.get("contracts", []), months)
    cash = _cash_names(ledger, config)
    rows = _actuals(ledger, cash)
    notes = []
    if any(not row["业务凭证数"] for row in rows):
        notes.append("无业务凭证的月份按零发生额计入，请确认没有漏录。")
    if len(rows) < window:
        notes.append("历史短于移动窗口，使用已有月份均值。")
    if season > len(rows):
        notes.append("不足一个季节周期，暂用移动均值。")
    if len(rows) < 2:
        notes.append("样本不足两个月，无法滚动回测。")
    if contracts:
        notes.append("合同仅填基线以外的新增业务，收入成本与收付款分别计入，合同不参与回测。")
    forecast = _project(rows, months, contracts, window, season)
    if any(row["期末现金"] < 0 for row in forecast):
        notes.append("预计出现月末现金缺口，请复核收付计划。")
    return {
        "账套": ledger["账套"],
        "金额单位": "分",
        "起始月份": start,
        "截止月份": end,
        "模型": {
            "移动窗口月数": window,
            "预测月数": horizon,
            "季节周期月数": season,
            "现金科目": sorted(cash),
            "方法": "移动均值与同季实绩各占一半。无季节项时用均值。逐月前推一步回测。",
            "口径": "收入贷方净额，成本为费用借方净额（含主营业务成本）。成本类净变动单列。"
            "现金按现金科目借方净额，建账余额单列，剔除损益及年度结转。",
        },
        "历史月度": rows,
        "预测月度": forecast,
        "合同计划": contracts,
        "滚动回测": _backtest(rows, window, season),
        "提示": notes,
    }
