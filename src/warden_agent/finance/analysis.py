"""离线经营分析。账龄按快照，折旧按累计差，成本按最大余数法，预测只看截点前数据。"""

from __future__ import annotations

from collections import defaultdict
from itertools import pairwise
from typing import Any

from warden_agent.finance.data import Books
from warden_agent.finance.records import Batch, ordinal
from warden_agent.finance.tables import money, rounded


def aging_report(books: Books, month: str) -> dict[str, Any]:
    cutoff = books.aging[0].as_of.isoformat()
    if month and month != cutoff[:7]:
        return {"汇总": {"状态": f"仅有 {cutoff} 余额快照，不能推算所选月份"}, "待复核": []}
    names = ["未逾期", "1–30天", "31–60天", "61–90天", "91–180天", "超过180天"]
    buckets = {k: [0] * len(names) for k in ("应收", "应付")}
    details, issues = [], []
    for item in books.aging:
        if not item.amount:
            continue
        age = (item.as_of - item.opened).days
        days = max(0, (item.as_of - item.due).days)
        index = sum(days > limit for limit in (0, 30, 60, 90, 180))
        buckets[item.side][index] += item.amount
        details.append(
            {
                "往来表行": item.row,
                "方向": item.side,
                "往来单位": item.party,
                "单据号": item.reference,
                "未结金额": money(item.amount),
                "账龄天数": age,
                "到期日": item.due.isoformat(),
                "逾期天数": days,
                "区间": names[index],
            }
        )
        if days:
            issues.append(
                {
                    "往来表行": item.row,
                    "问题": f"{item.side}逾期",
                    "天数": days,
                    "金额": money(item.amount),
                }
            )
    summary = {"余额基准日": cutoff}
    for side, values in buckets.items():
        summary[side + "未结"] = money(sum(values))
        summary[side + "逾期"] = money(sum(values[1:]))
    return {
        "汇总": summary,
        "按逾期天数分组": [
            {"区间": name, **{k: money(v[i]) for k, v in buckets.items()}}
            for i, name in enumerate(names)
        ],
        "未结明细": details,
        "待复核": issues,
    }


def depreciation_report(books: Books, month: str) -> dict[str, Any]:
    period = month or books.assets[0].month
    at = ordinal(period)
    details = []
    total = accumulated = charges = 0
    for a in books.assets:
        # 停止月份起不计提。逐月累计舍入取差，避免每月独立舍入形成尾差。
        end = min(a.start + a.life, a.stop if a.stop is not None else a.start + a.life)
        elapsed = max(0, min(at + 1, end) - a.start)
        depreciable = a.cost - a.residual
        accrued = rounded(depreciable * elapsed, a.life)
        current = 0
        if at < a.start:
            state = "未开始"
        elif at >= end:
            state = "已提足" if elapsed == a.life else "已停止"
        else:
            current = accrued - rounded(depreciable * (elapsed - 1), a.life)
            state = "本月提足" if elapsed == a.life else "计提中"
        total += a.cost
        accumulated += accrued
        charges += current
        details.append(
            {
                "资产表行": a.row,
                "资产编号": a.code,
                "名称": a.name,
                "状态": state,
                "已提月数": elapsed,
                "原值": money(a.cost),
                "本月折旧": money(current),
                "累计折旧": money(accrued),
                "折旧后净值": money(a.cost - accrued),
            }
        )
    return {
        "汇总": {
            "计提月": period,
            "方法": "按月直线法，停止当月不提",
            "本月折旧": money(charges),
            "累计折旧": money(accumulated),
            "清单净值（含未开始及停提项）": money(total - accumulated),
        },
        "折旧明细": details,
        "待复核": [],
    }


def _allocate(batches: list[Batch]) -> list[int]:
    pool = batches[0].pool
    if not pool:
        return [0] * len(batches)
    hours = sum(b.hours for b in batches)
    shares = [divmod(b.hours * pool, hours) for b in batches]
    result = [share for share, _ in shares]
    order = sorted(range(len(batches)), key=lambda i: (-shares[i][1], batches[i].code))
    for i in order[: pool - sum(result)]:
        result[i] += 1
    return result


def cost_report(books: Books, month: str) -> dict[str, Any]:
    groups: dict[str, list[Batch]] = defaultdict(list)
    for b in books.costs:
        if not month or month == b.month:
            groups[b.month].append(b)
    details = []
    materials = labor = overhead = 0
    for _, batches in sorted(groups.items()):
        overhead += batches[0].pool
        for b, allocated in zip(batches, _allocate(batches), strict=True):
            cost = b.materials + b.labor + allocated
            materials += b.materials
            labor += b.labor
            details.append(
                {
                    "成本表行": b.row,
                    "月份": b.month,
                    "批次号": b.code,
                    "产品": b.product,
                    "完工数量": b.quantity,
                    "直接材料": money(b.materials),
                    "直接人工": money(b.labor),
                    "分摊制造费用": money(allocated),
                    "批次成本": money(cost),
                    "单位成本": money(rounded(cost, b.quantity)),
                }
            )
    return {
        "汇总": {
            "批次数": len(details),
            "直接材料": money(materials),
            "直接人工": money(labor),
            "制造费用": money(overhead),
            "完工总成本": money(materials + labor + overhead),
            "口径": "按当月工时分摊" if details else "本期无完工数据",
        },
        "批次明细": details,
        "待复核": [],
    }


def _weighted(values: list[int]) -> int:
    a, b, c = values[-3:]
    return rounded(a + 2 * b + 3 * c, 6)


def forecast_report(books: Books, month: str) -> dict[str, Any]:
    history = [m for m in books.cashflow if not month or m.month <= month]
    cutoff = month or history[-1].month
    summary: dict[str, Any] = {"历史截止月": cutoff, "已导入月数": len(history)}
    issues: list[dict[str, Any]] = []
    projections: list[dict[str, Any]] = []
    result = {"汇总": summary, "未来三个月": projections, "待复核": issues}
    if len(history) < 3 or history[-1].month != cutoff:
        issues.append({"问题": "需要截至指定月份的至少三个月连续实绩"})
    if ordinal(cutoff) + 3 > ordinal("9999-12"):
        issues.append({"问题": "预测月份超出日期范围"})
    for before, after in pairwise(history):
        if ordinal(after.month) != ordinal(before.month) + 1:
            issues.append({"问题": "历史月份不连续", "相邻月份": [before.month, after.month]})
        elif before.closing + after.incoming - after.outgoing != after.closing:
            issues.append({"问题": "期末现金与上月余额和本月净流量不符", "现金流表行": after.row})
    if issues:
        summary["状态"] = "数据待核，暂停预测"
        return result

    summary["方法"] = "最近三个月流入与流出分别按1、2、3加权，逐月滚动估算"
    incoming: list[int] = []
    outgoing: list[int] = []
    errors = []
    for m in history:
        if len(incoming) >= 3:
            estimate = _weighted(incoming) - _weighted(outgoing)
            errors.append(abs(estimate - (m.incoming - m.outgoing)))
        incoming.append(m.incoming)
        outgoing.append(m.outgoing)
    summary["逐月回测次数"] = len(errors)
    summary["净流量平均绝对误差"] = (
        money(rounded(sum(errors), len(errors))) if errors else "无回测月份"
    )
    balance = history[-1].closing
    for step in range(1, 4):
        year, index = divmod(ordinal(cutoff) + step, 12)
        period = f"{year:04d}-{index + 1:02d}"
        inc, out = _weighted(incoming), _weighted(outgoing)
        incoming.append(inc)
        outgoing.append(out)
        opening = balance
        balance += inc - out
        projections.append(
            {
                "预测月": period,
                "期初": money(opening),
                "流入": money(inc),
                "流出": money(out),
                "净流量": money(inc - out),
                "期末": money(balance),
            }
        )
        if balance < 0:
            issues.append({"问题": "预计月末资金缺口", "月份": period, "缺口": money(-balance)})
    return result
