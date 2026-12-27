"""已核验的单账套凭证。历史模型仅使用筛查月之前的记录。"""

from __future__ import annotations

from collections import Counter, defaultdict
from itertools import pairwise
from typing import Any

from warden_agent.finance import anomaly
from warden_agent.finance.analysis import _weighted
from warden_agent.finance.journal_store import _date, _kinds, _text
from warden_agent.finance.records import ordinal
from warden_agent.finance.tables import money, rounded

type Record = dict[str, Any]
type History = dict[str, list[Record]]
type Signature = tuple[tuple[str, str, int, int], ...]


def _months(history: History, cutoff: str) -> list[str]:
    _date(cutoff, monthly=True)
    if not isinstance(history, dict):
        raise ValueError("凭证历史须按月份分组")
    months = []
    books: set[str] = set()
    for month, rows in history.items():
        _date(month, monthly=True)
        if month > cutoff:
            continue
        if not isinstance(rows, list):
            raise ValueError("每月凭证须为列表")
        months.append(month)
        seen: set[int] = set()
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("凭证格式无效")
            key = row.get("id")
            if type(key) is not int or key <= 0 or key in seen:
                raise ValueError("凭证编号无效或重复")
            seen.add(key)
            _date(row.get("day", ""))
            if row["day"][:7] != month:
                raise ValueError("凭证日期与分组月份不符")
            _kinds(row.get("lines", []))
            if "book" in row:
                _text(row["book"], "账套")
                books.add(row["book"])
    if len(books) > 1:
        raise ValueError("分析不能混用账套")
    return sorted(months)


def _scores(past: list[int], current: dict[int, int]) -> dict[int, float]:
    scores = anomaly._scores([(v,) for v in past], [(v,) for v in current.values()])
    return {point[0]: score for point, score in scores.items()}


def screen(history: History, cutoff: str) -> Record:
    """整张凭证比较同日分录多重集。模型按每张凭证的同科目借方合计评分。"""
    past: dict[str, list[int]] = defaultdict(list)
    current: dict[str, dict[int, int]] = defaultdict(dict)
    same: dict[tuple[str, Signature], list[int]] = defaultdict(list)
    issues: list[Record] = []
    groups: list[Record] = []

    def flag(code: str, key: int, name: str, reason: str, **evidence: Any) -> None:
        issues.append(
            {"code": code, "voucher_id": key, "account": name, "问题": reason, **evidence}
        )

    for month in _months(history, cutoff):
        for voucher in history[month]:
            key = voucher["id"]
            expenses: Counter[str] = Counter()
            for line in voucher["lines"]:
                if line["kind"] == "费用" and line["debit"]:
                    expenses[line["account"]] += line["debit"]
            for name, amount in expenses.items():
                if month == cutoff:
                    current[name][key] = amount
                else:
                    past[name].append(amount)
            if month != cutoff:
                continue
            signature = tuple(
                sorted((r["account"], r["kind"], r["debit"], r["credit"]) for r in voucher["lines"])
            )
            same[voucher["day"], signature].append(key)
            repeated: Counter[str] = Counter()
            for item, count in Counter(signature).items():
                if count > 1:
                    repeated[item[0]] += count - 1
            for name, count in repeated.items():
                flag(
                    "DUPLICATE_LINE",
                    key,
                    name,
                    "同凭证存在相同方向和金额的重复分录，建议核对",
                    重复行数=count,
                )

    for (day, _), ids in same.items():
        if len(ids) > 1:
            ids.sort()
            for key in ids:
                other = ids[1] if key == ids[0] else ids[0]
                flag(
                    "DUPLICATE_VOUCHER",
                    key,
                    "整张凭证",
                    "同日分录组合完全相同，建议核对",
                    日期=day,
                    关联凭证=other,
                    同组张数=len(ids),
                )

    scored = 0
    for name, items in sorted(current.items()):
        past_values = past[name]
        info: Record = {"科目": name, "历史样本数": len(past_values), "本月凭证数": len(items)}
        groups.append(info)
        if len(past_values) < anomaly._MIN_ROWS:
            info["状态"] = f"历史样本不足{anomaly._MIN_ROWS}张，跳过模型"
            continue
        lo, hi = min(past_values), max(past_values)
        info.update({"历史最低": money(lo), "历史最高": money(hi)})
        if lo == hi:
            info["状态"] = "历史金额完全相同，采用定额偏离规则"
            for key, amount in items.items():
                if amount != lo:
                    flag(
                        "FLAT_SHIFT",
                        key,
                        name,
                        "偏离历史固定金额，建议复核",
                        金额=money(amount),
                        历史样本数=len(past_values),
                        历史定额=money(lo),
                    )
            continue
        scores = _scores(past_values, items)
        scored += len(items)
        info["状态"] = "已用历史孤立森林评分"
        for key, amount in items.items():
            score = scores[amount]
            # 树的边界外样本与边界点可能落在同一叶子，另用跨度规则解释极端偏离。
            if score >= anomaly._THRESHOLD:
                code, reason = "ISOLATION_FOREST", "历史模型异常分达到阈值，建议抽查"
            elif max(amount - hi, lo - amount) > hi - lo:
                code, reason = "OUTSIDE_RANGE", "超出历史区间一整个历史跨度，建议复核"
            else:
                continue
            flag(
                code,
                key,
                name,
                reason,
                金额=money(amount),
                异常分=round(score, 5),
                历史样本数=len(past_values),
                历史区间=[money(lo), money(hi)],
            )

    issues.sort(key=lambda r: (r["voucher_id"], r["account"], r["code"]))
    return {
        "汇总": {
            "筛查月": cutoff,
            "本月凭证数": len(history.get(cutoff, [])),
            "方法": "同科目历史凭证训练，按本月借方合计评分，异常分不代表违规概率",
            "已评分数": scored,
            "抽查阈值": anomaly._THRESHOLD,
            "待复核项数": len(issues),
            "状态": "已筛查" if history.get(cutoff) else "本月无凭证",
        },
        "分组": groups,
        "待复核": issues,
    }


def forecast(history: History, cutoff: str, account: str, closing_cents: int) -> Record:
    """按资产科目借贷发生额预测。压力情景逐月调整基准流量，不重复叠加冲击。"""
    _text(account, "银行科目")
    if type(closing_cents) is not int:
        raise ValueError("截止月实际期末余额须为整数分")
    months = _months(history, cutoff)
    summary: Record = {
        "历史截止月": cutoff,
        "科目": account,
        "实际期末": money(closing_cents),
        "历史月数": len(months),
        "状态": "数据待核，暂停预测",
        "逐月回测次数": 0,
        "净流量平均绝对误差": "无回测月份",
    }
    issues: list[Record] = []
    result: Record = {"汇总": summary, "基准": [], "压力": [], "待复核": issues}
    if len(months) < 3 or months[-1] != cutoff:
        issues.append({"问题": "需要截至指定月份至少三个月的连续记录"})
    if any(ordinal(b) != ordinal(a) + 1 for a, b in pairwise(months)):
        issues.append({"问题": "历史月份不连续"})
    if ordinal(cutoff) + 3 > ordinal("9999-12"):
        issues.append({"问题": "预测月份超出日期范围"})
    incoming: list[int] = []
    outgoing: list[int] = []
    for month in months:
        inc = out = 0
        for voucher in history[month]:
            for line in voucher["lines"]:
                if line["account"] == account:
                    if line["kind"] != "资产":
                        raise ValueError("所选银行科目必须为资产类")
                    inc += line["debit"]
                    out += line["credit"]
        if not inc and not out:
            issues.append({"问题": "所选科目当月缺少记录，不能假定为零", "月份": month})
        incoming.append(inc)
        outgoing.append(out)
    if issues:
        return result

    errors = []
    for i in range(3, len(months)):
        estimate = _weighted(incoming[i - 3 : i]) - _weighted(outgoing[i - 3 : i])
        errors.append(abs(estimate - (incoming[i] - outgoing[i])))
    summary["逐月回测次数"] = len(errors)
    if errors:
        summary["净流量平均绝对误差"] = money(rounded(sum(errors), len(errors)))
    summary["状态"] = "已预测"
    summary["方法"] = "近三月按1、2、3加权滚动，压力流入减少10%、流出增加10%"
    balances = {"基准": closing_cents, "压力": closing_cents}
    for step in range(1, 4):
        year, index = divmod(ordinal(cutoff) + step, 12)
        period = f"{year:04d}-{index + 1:02d}"
        inc, out = _weighted(incoming), _weighted(outgoing)
        incoming.append(inc)
        outgoing.append(out)
        for scenario, a, b in (
            ("基准", inc, out),
            ("压力", rounded(inc * 9, 10), rounded(out * 11, 10)),
        ):
            balances[scenario] += a - b
            balance = balances[scenario]
            result[scenario].append(
                {
                    "预测月": period,
                    "流入": money(a),
                    "流出": money(b),
                    "期末": money(balance),
                }
            )
            if balance < 0:
                issues.append(
                    {
                        "问题": "预计月末资金缺口",
                        "情景": scenario,
                        "月份": period,
                        "缺口": money(-balance),
                    }
                )
    return result
