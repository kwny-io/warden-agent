"""单账套压力情景与滚动预算比较。沿用财务报表的读权限，调用方记录操作日志。"""

from collections import Counter
from typing import Any

from warden_agent.finance.journal_controls import authorize_journal
from warden_agent.finance.journal_store import _date, _hash
from warden_agent.finance.management import management_plan, snapshot_history
from warden_agent.finance.outlook import _DEFAULT_CASH, _ratio, outlook
from warden_agent.finance.verified_history import History, verified_history
from warden_agent.finance.workflow import Payroll

type Data = dict[str, Any]
type Dimension = tuple[str, str, str]
type Balances = dict[Dimension, Data]

_BASE = {"window", "season", "horizon", "contracts", "cash_accounts"}
_DEFAULTS = {"delay_months": 1, "delay_bps": 5000, "cost_bps": 1000, "reserve_fen": 0}
_COLLECTION_ACCOUNTS = {"应收账款", "应收票据", "预收账款", "合同负债"}
_BALANCE_FIELDS = {
    "预算": "budget_fen",
    "占用": "reserved_fen",
    "执行": "executed_fen",
    "可用": "available_fen",
    "执行差异": "variance_fen",
    "超额": "over_fen",
}


def _header(desk: Payroll, start: str, end: str) -> Data:
    authorize_journal(desk.role, "report")
    _date(start, monthly=True)
    _date(end, monthly=True)
    if start > end:
        raise ValueError("起始月份不得晚于截止月份")
    return {"账套": desk.book, "金额单位": "分", "起始月份": start, "截止月份": end}


def _assumptions(config: Data) -> dict[str, int]:
    if not isinstance(config, dict) or config.keys() - _BASE - _DEFAULTS.keys():
        raise ValueError("压力情景配置字段不正确")
    settings = {k: config.get(k, v) for k, v in _DEFAULTS.items()}
    if any(type(v) is not int or not 0 <= v < 2**63 for v in settings.values()):
        raise ValueError("延迟月数、比例基点和现金保有量应为非负整数")
    if settings["delay_bps"] > 10000:
        raise ValueError("延期回款比例不能超过 10000 基点")
    return settings


def _collections(history: History, cash: set[str]) -> Counter[str]:
    """同一凭证以资金净流入和客户收款对方科目贷方净额的较小值估计回款。"""
    result: Counter[str] = Counter()
    for month, items in history.items():
        for item in items:
            if item["source"].startswith(("opening:", "asset:", "adjust:period:", "adjust:year:")):
                continue
            inflow = received = 0
            for line in item["lines"]:
                net = line["debit"] - line["credit"]
                if line["account"] in cash:
                    inflow += net
                elif line["kind"] == "收入" or line["account"] in _COLLECTION_ACCOUNTS:
                    received -= net
            result[month] += max(0, min(inflow, received))
    return result


def _baseline(history: History, report: Data) -> tuple[list[Data], list[Data]]:
    """回款使用与 outlook 相同的训练窗口和季节参照，不在回测中叠加未来合同。"""
    actual = report["历史月度"]
    model = report["模型"]
    receipts = _collections(history, set(model["现金科目"]))
    extra: Counter[str] = Counter()
    for item in report["合同计划"]:
        extra[item["month"]] += item["collection"]
    prefix = [0]
    for row in actual:
        prefix.append(prefix[-1] + receipts[row["月份"]])

    def estimate(row: Data, n: int) -> int:
        count = min(n, model["移动窗口月数"])
        value = prefix[n] - prefix[n - count]
        peer = row["季节参照"]
        return _ratio(value + receipts[peer] * count, 2 * count) if peer else _ratio(value, count)

    future = [
        {**row, "回款": estimate(row, len(actual)) + extra[row["月份"]]}
        for row in report["预测月度"]
    ]
    tests = [
        {"月份": row["月份"], **row["基线"], "实际": row["实际"], "回款": estimate(row, n)}
        for n, row in enumerate(report["滚动回测"]["逐月"], 1)
    ]
    return future, tests


def _shock(rows: list[Data], delay: int, share: int, cost: int) -> list[Data]:
    """按原收款月顺延一次。只对正成本增加压力，当期支付增加额。"""
    delayed: dict[int, int] = {}
    result = []
    for index, row in enumerate(rows):
        postponed = _ratio(row["回款"] * share, 10000) if delay else 0
        if postponed:
            delayed[index + delay] = postponed
        recovered = delayed.pop(index, 0)
        increase = _ratio(max(row["成本"], 0) * cost, 10000)
        result.append(
            {
                "月份": row["月份"],
                "收入": row["收入"],
                "成本": row["成本"] + increase,
                "现金净流量": row["现金净流量"] + recovered - postponed - increase,
                "预计回款": row["回款"] + recovered - postponed,
                "本期延后": postponed,
                "前期到账": recovered,
                "新增成本": increase,
            }
        )
    return result


def _scenario(
    name: str,
    future: list[Data],
    tests: list[Data],
    opening: int,
    assumptions: dict[str, int],
    *,
    late: bool,
    expensive: bool,
) -> Data:
    delay = assumptions["delay_months"] if late else 0
    share = assumptions["delay_bps"]
    cost = assumptions["cost_bps"] if expensive else 0
    monthly = _shock(future, delay, share, cost)
    amount = opening
    pending = 0
    for base, row in zip(future, monthly, strict=True):
        amount += row["现金净流量"]
        pending += row["本期延后"] - row["前期到账"]
        row["期末现金"] = amount
        row["压力缺口"] = max(0, assumptions["reserve_fen"] - amount)
        row["较基准现金差额"] = amount - base["期末现金"]
    errors = []
    for source, pred in zip(tests, _shock(tests, delay, share, cost), strict=True):
        errors.append(
            {
                "月份": source["月份"],
                **{
                    key: abs(source["实际"][key] - pred[key])
                    for key in ("收入", "成本", "现金净流量")
                },
            }
        )

    def mae(key: str) -> int | None:
        return _ratio(sum(e[key] for e in errors), len(errors)) if errors else None

    return {
        "名称": name,
        "月度": monthly,
        "最低现金": min(r["期末现金"] for r in monthly),
        "最大缺口": max(r["压力缺口"] for r in monthly),
        "期末现金": amount,
        "窗口外回款": pending,
        "现金回测平均绝对误差": mae("现金净流量"),
        "成本回测平均绝对误差": mae("成本"),
        "收入回测平均绝对误差": mae("收入"),
        "逐月绝对误差": errors,
    }


def scenarios(desk: Payroll, start: str, end: str, config: Data) -> Data:
    """按月比较基准、回款顺延、成本上升及叠加压力。金额为分，比例为基点。"""
    result = _header(desk, start, end)
    assumptions = _assumptions(config)
    options = {k: v for k, v in config.items() if k in _BASE}
    result.update({"假设": assumptions, "情景": [], "回测月数": 0, "提示": []})
    history = verified_history(desk.db, desk.book, cutoff=end, archives_out={})
    if not any(
        not row["source"].startswith(("opening:", "adjust:period:", "adjust:year:"))
        for month, rows in history.items()
        if month >= start
        for row in rows
    ):
        return {**result, "提示": ["区间内没有业务凭证，无法生成压力情景。"]}
    if "cash_accounts" not in options and not any(
        line["account"] in _DEFAULT_CASH
        for rows in history.values()
        for row in rows
        for line in row["lines"]
    ):
        return {**result, "提示": ["未识别现金或银行科目，请指定 cash_accounts。"]}
    report = outlook(history, start, end, config=options)
    opening = report["历史月度"][-1]["期末现金"]
    future, tests = _baseline(history, report)
    cases = [
        _scenario(name, future, tests, opening, assumptions, late=late, expensive=expensive)
        for name, late, expensive in [
            ("基准", False, False),
            ("回款延迟", True, False),
            ("成本上升", False, True),
            ("叠加压力", True, True),
        ]
    ]
    return {
        **result,
        "假设": {**assumptions, "模型": report["模型"], "合同计划": report["合同计划"]},
        "情景": cases,
        "回测月数": len(tests),
        "期初现金": opening,
        "提示": report["提示"],
        "口径": "延期仅作用于按客户收款对方科目估计的现金流入及合同回款。超出窗口的回款单列。"
        "正成本增量当月支付。缺口为最低保有量减期末现金的正数部分。"
        "回测仅按当时可见的历史滚动估计，压力误差衡量假设相对实际的偏离，未计未来合同。",
    }


def _version(history: History, item: Data, start: str, end: str) -> Balances:
    saved = snapshot_history(history, item["last_id"])
    if _hash(saved) != item["history_digest"]:
        raise ValueError("预算归档时的凭证历史已变化")
    plan = management_plan("budget", item["config"], item["as_of"], saved)
    if _hash(plan) != item["plan_digest"]:
        raise ValueError("预算档案与重算结果不一致")
    return {
        (row["period"], row["department"], row["account"]): row
        for row in plan["balances"]
        if start <= row["period"] <= end
    }


def _difference(current: Data | None, previous: Data | None) -> Data:
    values = {
        label: current[key] if current is not None else None
        for label, key in _BALANCE_FIELDS.items()
    }
    for label in ("预算", "执行"):
        prior = previous[_BALANCE_FIELDS[label]] if previous is not None else None
        values["上版" + label] = prior
        values[label + "变动"] = (
            values[label] - prior if current is not None and prior is not None else None
        )
    return values


def _total(rows: Balances) -> Data | None:
    if not rows:
        return None
    return {key: sum(r[key] for r in rows.values()) for key in _BALANCE_FIELDS.values()}


def budget_compare(desk: Payroll, start: str, end: str) -> Data:
    """取截止月前（含）已归档的最近两版，按预算期间、部门、科目比较。"""
    header = _header(desk, start, end)
    records: dict[int, Data] = {}
    # 归档摘要包含当时全部凭证，重建快照时先按凭证序号截断，再按预算期间筛选。
    history = verified_history(desk.db, desk.book, archives_out=records)
    versions = [
        (seq, item)
        for seq, item in records.items()
        if item["kind"] == "budget" and item["as_of"][:7] <= end
    ]
    current = _version(history, versions[-1][1], start, end) if versions else {}
    previous = _version(history, versions[-2][1], start, end) if len(versions) > 1 else {}
    rows = []
    for key in sorted(current.keys() | previous.keys()):
        period, department, account = key
        rows.append(
            {
                "期间": period,
                "部门": department,
                "科目": account,
                **_difference(current.get(key), previous.get(key)),
            }
        )
    notes = []
    if not versions:
        notes.append("截至所选月份没有预算档案。")
    elif not rows:
        notes.append("已归档预算中没有所选期间的预算项目。")
    elif len(versions) == 1:
        notes.append("只有一版预算，暂无法比较版本变动。")
    return {
        **header,
        "版本数": len(versions),
        "本版序号": versions[-1][0] if versions else None,
        "上版序号": versions[-2][0] if len(versions) > 1 else None,
        "本版日期": versions[-1][1]["as_of"] if versions else None,
        "上版日期": versions[-2][1]["as_of"] if len(versions) > 1 else None,
        "汇总": _difference(_total(current), _total(previous)),
        "明细": rows,
        "提示": notes,
        "口径": "执行差异为预算减执行，可用额另扣占用。变动为本版减上版，缺少可比项目时为空。",
    }
