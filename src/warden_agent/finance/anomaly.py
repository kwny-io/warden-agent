"""本地无监督孤立森林。训练和评分可用不同数据集，树只存在于内存。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
from math import ceil, log2
from random import Random
from typing import Any

from warden_agent.finance.data import Books
from warden_agent.finance.tables import money

_MIN_ROWS = 16
_TREES = 64
_THRESHOLD = 0.65
type Point = tuple[int, ...]


@lru_cache(maxsize=129)
def _adjust(n: int) -> float:
    # c(n) = 2 H(n-1) - 2(n-1)/n。叶内仍有多条同值记录时补足期望路径。
    return 2 * sum(1 / i for i in range(1, n)) - 2 * (n - 1) / n


@dataclass(frozen=True, slots=True)
class _Node:
    column: int
    pivot: int
    left: _Node | float
    right: _Node | float


def _fit(sample: list[Point], depth: int, limit: int, rng: Random) -> _Node | float:
    if len(sample) == 1 or depth >= limit:
        return depth + _adjust(len(sample))
    ranges = [(i, min(col), max(col)) for i, col in enumerate(zip(*sample, strict=True))]
    varying = [(i, a, b) for i, a, b in ranges if a < b]
    if not varying:
        return depth + _adjust(len(sample))
    i, low, high = rng.choice(varying)
    pivot = rng.randrange(low, high)
    left = [x for x in sample if x[i] <= pivot]
    right = [x for x in sample if x[i] > pivot]
    return _Node(i, pivot, _fit(left, depth + 1, limit, rng), _fit(right, depth + 1, limit, rng))


def _scores(points: list[Point], targets: list[Point] | None = None) -> dict[Point, float]:
    # 先排序再抽样，重排输入文件不改变相同样本的得分。资金计算不使用浮点数。
    rng = Random(202609)
    ordered = sorted(points)
    size = min(128, len(points))
    lengths = dict.fromkeys(ordered if targets is None else targets, 0.0)
    for _ in range(_TREES):
        tree = _fit(rng.sample(ordered, size), 0, ceil(log2(size)), rng)
        for point in lengths:
            node = tree
            while isinstance(node, _Node):
                node = node.left if point[node.column] <= node.pivot else node.right
            lengths[point] += node
    return {p: 2 ** (-length / (_TREES * _adjust(size))) for p, length in lengths.items()}


def anomaly_report(books: Books, month: str) -> dict[str, Any]:
    groups: dict[tuple[str, str], list[tuple[int, Point]]] = defaultdict(list)
    for e in books.entries:
        if e.kind == "费用" and e.debit and e.day.startswith(month):
            label = "收支表" if books.draft else "凭证表"
            groups[label, e.account].append((e.row, (e.debit,)))
    for m in books.bank:
        if m.day.startswith(month):
            groups["银行表", "流入" if m.amount > 0 else "流出"].append((m.row, (abs(m.amount),)))
    for c in books.claims:
        if c.day.startswith(month):
            groups["报销表", "/".join(c.key)].append((c.row, (c.amount, c.days)))
    for p in books.payroll:
        if p.month.startswith(month):
            groups["工资表", p.month].append((p.row, (p.base, p.overtime_hours, p.bonus)))

    details: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    screened = skipped = 0
    for (source, group), items in sorted(groups.items()):
        points = [point for _, point in items]
        label_row = {"来源": source, "组别": group, "样本数": len(items)}
        if len(items) < _MIN_ROWS or len(set(points)) == 1:
            skipped += len(items)
            why = "不足16行" if len(items) < _MIN_ROWS else "特征全相同"
            details.append({**label_row, "状态": f"跳过（{why}）"})
            continue
        scores = _scores(points)
        screened += len(items)
        count = 0
        for row, point in items:
            if scores[point] < _THRESHOLD:
                continue
            count += 1
            observation = {"基本工资" if source == "工资表" else "金额绝对值": money(point[0])}
            if source == "报销表":
                observation["计费天数"] = str(point[1])
            if source == "工资表":
                observation.update({"加班小时": money(point[1]), "奖金": money(point[2])})
            issues.append(
                {
                    "来源": source,
                    "组别": group,
                    "行号": row,
                    **observation,
                    "异常分": round(scores[point], 5),
                    "问题": "偏离同组分布，建议抽查",
                }
            )
        details.append({**label_row, "建议抽查": count})
    issues.sort(key=lambda r: -r["异常分"])
    return {
        "汇总": {
            "方法": "本地孤立森林，按组训练，分数并非违规概率",
            "抽查阈值": _THRESHOLD,
            "已评分行数": screened,
            "跳过行数": skipped,
            "建议抽查行数": len(issues),
            "状态": "完成筛查" if screened else "没有可评分的组",
        },
        "分组": details,
        "待复核": issues,
    }
