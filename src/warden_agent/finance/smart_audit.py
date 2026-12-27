"""F904、F905 单账套离线筛查。输入凭证应先经 verified_history 核验。

context 的三个可选数组按字符串 id 标识各自的记录，日期取 YYYY-MM-DD。
parties: id、kind（customer/supplier/company）、name，可选脱敏的 owner 和 bank。
invoices: id、party、number、day、amount_fen。transfers: id、from、to、day、amount_fen。
金额为正整数分。非自然形成或人为定价的数据可传 benford_natural=False 禁用首位分析。
"""

from __future__ import annotations

import math
import unicodedata
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from itertools import pairwise
from typing import Any

from warden_agent.finance import journal_store as store
from warden_agent.finance.general_ledger import _validate

type Row = dict[str, Any]
type Point = tuple[str, int, int]  # 日期、凭证 ID、该借方科目在凭证中的合计分
type Groups = dict[str, list[Point]]

_K = 5
_MIN_LOF = 12
_WINDOW = 20
_MAX_ROWS = 100_000
_MAX_CONTEXT = 10_000
_MAX_FINDINGS = 10_000


class _Findings:
    def __init__(self) -> None:
        self.book = ""
        self.items: dict[str, Row] = {}

    def add(self, code: str, explanation: str, **evidence: Any) -> None:
        key = store._hash(["smart-audit-v1", self.book, code, evidence])
        self.items[key] = {
            "id": key,
            "code": code,
            "explanation": explanation,
            "evidence": evidence,
        }
        if len(self.items) > _MAX_FINDINGS:
            raise ValueError("发现项超过一万条，请缩小期间或拆分辅助数据")


def _vouchers(
    history: dict[str, list[Row]], start: str, end: str, flags: _Findings
) -> tuple[Groups, list[int]]:
    if not isinstance(history, dict):
        raise ValueError("凭证历史必须按月份分组")
    for month, rows in history.items():
        store._date(month, monthly=True)
        if not isinstance(rows, list):
            raise ValueError("每月凭证必须是列表")
    groups: Groups = defaultdict(list)
    totals: list[int] = []
    seen: set[int] = set()
    sources: set[str] = set()
    chart: dict[str, str] = {}
    lines = 0
    for month in sorted(m for m in history if start <= m <= end):
        if len(history[month]) + len(totals) > _MAX_ROWS:
            raise ValueError("单次筛查最多十万张凭证，请缩小期间")
        numbers: set[str] = set()
        same: dict[tuple[str, str], list[int]] = defaultdict(list)
        for row in history[month]:
            if isinstance(row, dict) and isinstance(row.get("lines"), list):
                lines += len(row["lines"])
                if lines > 500_000:
                    raise ValueError("单次筛查最多五十万条分录，请缩小期间")
            kinds = _validate(row, month)
            key, day = row["id"], row["day"]
            if flags.book and flags.book != row["book"]:
                raise ValueError("审计不能混用账套")
            flags.book = row["book"]
            if key in seen or row["source"] in sources or row["number"] in numbers:
                raise ValueError("凭证编号、来源或同月凭证号重复")
            seen.add(key)
            sources.add(row["source"])
            numbers.add(row["number"])
            for account, kind in kinds.items():
                if chart.setdefault(account, kind) != kind:
                    raise ValueError("同一科目的类别不一致")

            parts = sorted((r["account"], r["kind"], r["debit"], r["credit"]) for r in row["lines"])
            same[day, store._hash(parts)].append(key)
            debits: Counter[str] = Counter()
            credits: set[str] = set()
            for (name, _, debit, credit), count in Counter(parts).items():
                if count > 1:
                    flags.add(
                        "DUPLICATE_LINE",
                        "同张凭证中存在相同科目、方向和金额的分录。",
                        voucher_id=key,
                        account=name,
                        debit_fen=debit,
                        credit_fen=credit,
                        count=count,
                    )
                if debit:
                    debits[name] += debit * count
                else:
                    credits.add(name)
            for account, amount in debits.items():
                groups[account].append((day, key, amount))
                if account in credits:
                    flags.add(
                        "BOTH_SIDES",
                        "同一凭证的相同科目同时记借贷，需核对抵销依据。",
                        voucher_id=key,
                        account=account,
                        debit_fen=amount,
                        digest=row["digest"],
                    )
            totals.append(debits.total())
        for (day, digest), ids in same.items():
            if len(ids) > 1:
                flags.add(
                    "DUPLICATE_VOUCHER",
                    "同日多张凭证的完整分录组合相同。",
                    day=day,
                    voucher_ids=sorted(ids),
                    lines_digest=digest,
                )
    return groups, totals


def _lof(points: list[Point], account: str, flags: _Findings) -> int:
    """一维精确 LOF。相同金额合并计权，保留第 k 个邻居处的全部并列样本。"""
    amounts = sorted(p[2] for p in points)
    freq = Counter(amounts)
    values = list(freq)
    if len(amounts) < _MIN_LOF or len(values) == 1:
        return 0
    radius: dict[int, int] = {}
    for x in values:
        i = bisect_left(amounts, x)
        nearby = amounts[max(0, i - _K) : i + _K + 1]
        # 候选内含自身，所以取下标 k。每侧超过 k 个的点不会更近。
        radius[x] = sorted(abs(y - x) for y in nearby)[_K]

    def neighbors(x: int) -> list[tuple[int, int]]:
        lo, hi = bisect_left(values, x - radius[x]), bisect_right(values, x + radius[x])
        return [(y, freq[y] - int(x == y)) for y in values[lo:hi] if x != y or freq[y] > 1]

    density: dict[int, float] = {}
    for x in values:
        peers = neighbors(x)
        # 重复定额会产生零距离，以最小计量单位一分作为可达距离下限。
        distance = sum(weight * max(1, radius[y], abs(x - y)) for y, weight in peers)
        density[x] = sum(weight for _, weight in peers) / distance
    scores: dict[int, float] = {}
    for x in values:
        peers = neighbors(x)
        avg = math.fsum(density[y] * w for y, w in peers) / sum(w for _, w in peers)
        scores[x] = round(avg / density[x], 6)
    for day, key, x in points:
        if scores[x] >= 2.0:
            flags.add(
                "LOF",
                "该笔借方金额的局部密度显著低于同科目邻近金额，建议抽查。",
                voucher_id=key,
                account=account,
                day=day,
                amount_fen=x,
                score=scores[x],
                k=_K,
                threshold=2.0,
                radius_fen=radius[x],
                sample=len(points),
                neighbors=[{"amount_fen": y, "count": w} for y, w in neighbors(x)],
            )
    return len(points)


def _spc(points: list[Point], account: str, flags: _Findings) -> int:
    """用同科目前 20 笔的样本均值和三倍样本标准差划界，不用本笔和未来数据。"""
    n = _WINDOW
    if len(points) <= n:
        return 0
    total = sum(p[2] for p in points[:n])
    squares = sum(p[2] ** 2 for p in points[:n])
    for i in range(n, len(points)):
        day, key, x = points[i]
        # 计算 n 倍区间，使用整数平方根消除大金额作差的精度问题。
        span = math.isqrt(9 * n * (n * squares - total * total) // (n - 1))
        if abs(n * x - total) > span:
            flags.add(
                "SPC",
                "本笔金额超出同科目前 20 笔的三倍标准差控制界限。",
                voucher_id=key,
                account=account,
                day=day,
                amount_fen=x,
                lower_fen=max(0, (total - span + n - 1) // n),
                upper_fen=(total + span) // n,
                baseline_ids=[p[1] for p in points[i - n : i]],
            )
        old = points[i - n][2]
        total += x - old
        squares += x * x - old * old
    return len(points) - n


def _benford(totals: list[int], natural: bool, flags: _Findings) -> Row:
    """每张凭证仅取一次借方合计，首位 1 到 9 的平均绝对偏差只作筛查。"""
    n = len(totals)
    freq = Counter(totals)
    info: Row = {"sample": n, "distinct": len(freq), "applicable": False}
    if not natural:
        reason = "输入声明金额并非自然形成"
    elif n < 100:
        reason = "不足 100 张凭证"
    elif len(freq) < 20 or max(freq.values()) * 5 > n:
        reason = "不同金额过少或固定金额过于集中"
    elif max(freq) < min(freq) * 100:
        reason = "金额跨度小于 100 倍"
    elif len({b - a for a, b in pairwise(sorted(freq))}) == 1:
        reason = "金额呈等差排列，可能是人为定值"
    else:
        first = Counter(int(str(value)[0]) for value in totals)
        counts = [first[i] for i in range(1, 10)]
        expected = [math.log10(1 + 1 / i) for i in range(1, 10)]
        mad = round(math.fsum(abs(c / n - p) for c, p in zip(counts, expected, strict=True)) / 9, 8)
        info.update(
            applicable=True,
            counts=counts,
            expected=[round(p, 8) for p in expected],
            mad=mad,
            threshold=0.015,
        )
        if mad >= 0.015:
            flags.add(
                "BENFORD",
                "凭证合计首位分布偏离参考值，需先确认金额形成机制和样本代表性。",
                **info,
            )
        return info
    return {**info, "reason": reason}


def _input(
    context: Row, name: str, required: set[str], optional: tuple[str, ...] = ()
) -> list[Row]:
    rows = context.get(name, [])
    if not isinstance(rows, list) or len(rows) > _MAX_CONTEXT:
        raise ValueError(f"{name} 必须是最多一万条的列表")
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not required <= row.keys() <= required.union(optional):
            raise ValueError(f"{name} 字段缺失或含未知字段")
        for field, value in row.items():
            if field == "amount_fen":
                if type(value) is not int or not 0 < value < 2**63:
                    raise ValueError("辅助数据金额必须是正整数分")
            elif field == "day":
                store._date(value)
            else:
                store._text(value, field)
                if len(value) > 128:
                    raise ValueError(f"{field} 最多 128 个字符")
        if row["id"] in seen:
            raise ValueError(f"{name} 编号重复")
        seen.add(row["id"])
    return sorted(rows, key=lambda row: row["id"])


def _normalize(text: str) -> str:
    token = "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())
    if not 1 <= len(token) <= 128:
        raise ValueError("往来单位名称或发票号规范化后须为 1 至 128 个字母、汉字或数字")
    return token


def _one_edit(a: str, b: str) -> bool:
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 1 or len(b) < 4:
        return False
    i = next((j for j, c in enumerate(a) if c != b[j]), len(a))
    if len(a) != len(b):
        return a[i:] == b[i + 1 :]
    return a[i + 1 :] == b[i + 1 :] or (
        a[i : i + 2] == b[i : i + 2][::-1] and a[i + 2 :] == b[i + 2 :]
    )


def _fuzzy(rows: list[Row], invoice: bool, flags: _Findings) -> None:
    # 等额发票才互相比对。相差一次编辑的字符串删去至多一字后有共同签名。
    names: dict[tuple[int, str], list[str]] = defaultdict(list)
    for row in rows:
        token = _normalize(row["number"] if invoice else row["name"])
        names[row.get("amount_fen", 0), token].append(row["id"])
    index: dict[tuple[int, str], list[str]] = defaultdict(list)
    pairs = 0
    entity = "INVOICE" if invoice else "SUPPLIER"
    label = "同额发票号码" if invoice else "供应商名称"
    for (amount, token), ids in sorted(names.items()):
        detail = {"amount_fen": amount} if invoice else {}
        if len(ids) > 1:
            flags.add("DUPLICATE_" + entity, label + "规范化后相同。", ids=ids, **detail)
        if len(token) < 3:
            continue
        keys = {(amount, token)}
        if len(token) >= 4:
            keys.update((amount, token[:i] + token[i + 1 :]) for i in range(len(token)))
        if len(index) + len(keys) > 400_000:
            raise ValueError("相似匹配索引过大，请缩小范围")
        pairs += sum(len(index[k]) for k in keys)
        if pairs > 200_000:
            raise ValueError("相似名称或票号候选过多，请按业务范围分批筛查")
        for other in sorted({candidate for key in keys for candidate in index[key]}):
            if _one_edit(token, other):
                flags.add(
                    "FUZZY_" + entity,
                    label + "仅有一次增删、替换或相邻换位差异。",
                    ids=sorted([ids[0], names[amount, other][0]]),
                    edits=1,
                    **detail,
                )
        for key in keys:
            index[key].append(token)


def _clusters(parties: dict[str, Row], metrics: dict[str, list[int]]) -> list[Row]:
    """客户与供应商分开聚类。四项特征缩放到万分位，最远点初始化，固定平局顺序。"""
    result: list[Row] = []
    for kind in ("customer", "supplier"):
        ids = sorted(p for p in parties if parties[p]["kind"] == kind)
        if not ids:
            continue
        fields = ("invoice_count", "invoice_fen", "received_fen", "sent_fen")
        columns = list(zip(*(metrics[p] for p in ids), strict=True))
        limits = [(min(col), max(col) - min(col)) for col in columns]
        points = {
            p: tuple(
                (v - lo) * 10_000 // max(1, span)
                for v, (lo, span) in zip(metrics[p], limits, strict=True)
            )
            for p in ids
        }
        unique = sorted(set(points.values()))
        centers = [unique[0]]
        k = min(3, math.isqrt(len(ids)), len(unique))
        while len(centers) < k:
            centers.append(max((min(_distance(x, c) for c in centers), x) for x in unique)[1])
        for _ in range(25):
            members: list[list[str]] = [[] for _ in centers]
            for p in ids:
                best = min((_distance(points[p], c), i) for i, c in enumerate(centers))[1]
                members[best].append(p)
            updated = [
                tuple(
                    sum(col) // len(group) for col in zip(*(points[p] for p in group), strict=True)
                )
                if group
                else center
                for group, center in zip(members, centers, strict=True)
            ]
            if updated == centers:
                break
            centers = updated
        for group in members:
            if group:
                result.append(
                    {
                        "kind": kind,
                        "members": group,
                        "totals": {
                            f: sum(metrics[p][i] for p in group) for i, f in enumerate(fields)
                        },
                    }
                )
    return result


def _distance(x: tuple[int, ...], y: tuple[int, ...]) -> int:
    return sum((a - b) ** 2 for a, b in zip(x, y, strict=True))


def _components(nodes: list[str], edges: list[Row]) -> list[list[str]]:
    """非递归双向遍历找强连通分量，不展开可能指数增长的全部环路径。"""
    forward: dict[str, list[str]] = defaultdict(list)
    reverse: dict[str, list[str]] = defaultdict(list)
    for edge in edges:
        a, b = edge["from"], edge["to"]
        forward[a].append(b)
        reverse[b].append(a)
    seen: set[str] = set()
    order: list[str] = []
    for root in nodes:
        stack = [(root, False)]
        while stack:
            p, done = stack.pop()
            if done:
                order.append(p)
            elif p not in seen:
                seen.add(p)
                stack.append((p, True))
                stack.extend((q, False) for q in forward[p] if q not in seen)
    seen.clear()
    components = []
    for root in reversed(order):
        if root in seen:
            continue
        pending, group = [root], []
        while pending:
            p = pending.pop()
            if p not in seen:
                seen.add(p)
                group.append(p)
                pending.extend(reverse[p])
        if len(group) > 1:
            components.append(sorted(group))
    return sorted(components)


def _graph(parties: dict[str, Row], flows: list[Row], flags: _Findings) -> Row:
    for key in ("owner", "bank"):
        linked: dict[str, list[str]] = defaultdict(list)
        for p, party in parties.items():
            if key in party:
                linked[party[key]].append(p)
        for group in linked.values():
            if len(group) > 1:
                label = "控制人" if key == "owner" else "结算账户"
                flags.add(
                    "SHARED_" + key.upper(), "多个往来单位共用" + label + "标识。", parties=group
                )
    grouped: dict[tuple[str, str], list[Row]] = defaultdict(list)
    for flow in flows:
        grouped[flow["from"], flow["to"]].append(flow)
    edges = []
    for (a, b), rows in sorted(grouped.items()):
        edge = {
            "from": a,
            "to": b,
            "amount_fen": sum(r["amount_fen"] for r in rows),
            "transfer_ids": [r["id"] for r in rows],
        }
        edges.append(edge)
        links = [
            key
            for key in ("owner", "bank")
            if key in parties[a] and parties[a][key] == parties[b].get(key)
        ]
        if a == b:
            flags.add("SELF_TRANSFER", "同一往来单位为收付双方，需核对内部划转。", **edge)
        elif links:
            flags.add("RELATED_TRANSFER", "收付双方共享控制人或账户标识。", links=links, **edge)
    nodes = sorted(parties)
    cycles = _components(nodes, edges)
    membership = {p: i for i, group in enumerate(cycles) for p in group}
    internal: dict[int, list[str]] = defaultdict(list)
    for row in flows:
        group_no = membership.get(row["from"])
        if group_no is not None and group_no == membership.get(row["to"]):
            internal[group_no].append(row["id"])
    for i, group in enumerate(cycles):
        flags.add(
            "FUND_CYCLE",
            "资金关系存在有向闭环，尚需核对先后顺序和资金来源。",
            parties=group,
            transfer_ids=internal[i],
        )
    return {"nodes": nodes, "edges": edges, "cycles": cycles}


def smart_audit(
    history: dict[str, list[Row]], start: str, end: str, *, context: Row | None = None
) -> Row:
    """筛查闭区间内凭证及辅助交易。只给出复核线索，不生成审批或记账结论。"""
    store._date(start, monthly=True)
    store._date(end, monthly=True)
    if start > end:
        raise ValueError("起始月份不能晚于截止月份")
    ctx = {} if context is None else context
    if not isinstance(ctx, dict) or not ctx.keys() <= {
        "parties",
        "invoices",
        "transfers",
        "benford_natural",
    }:
        raise ValueError("审计辅助数据必须是已知字段组成的对象")
    natural = ctx.get("benford_natural", True)
    if type(natural) is not bool:
        raise ValueError("benford_natural 必须是布尔值")
    parties = {}
    for p in _input(ctx, "parties", {"id", "kind", "name"}, ("owner", "bank")):
        if p["kind"] not in ("supplier", "customer", "company"):
            raise ValueError("往来单位类型须为 supplier、customer 或 company")
        _normalize(p["name"])
        parties[p["id"]] = p

    metrics = {key: [0, 0, 0, 0] for key in parties}
    invoices, flows = [], []
    for row in _input(ctx, "invoices", {"id", "party", "number", "day", "amount_fen"}):
        if row["party"] not in parties:
            raise ValueError("发票关联的往来单位不存在")
        _normalize(row["number"])
        if start <= row["day"][:7] <= end:
            invoices.append(row)
            metrics[row["party"]][0] += 1
            metrics[row["party"]][1] += row["amount_fen"]
    for row in _input(ctx, "transfers", {"id", "from", "to", "day", "amount_fen"}):
        if row["from"] not in parties or row["to"] not in parties:
            raise ValueError("资金关系的收付单位不存在")
        if start <= row["day"][:7] <= end:
            flows.append(row)
            metrics[row["to"]][2] += row["amount_fen"]
            metrics[row["from"]][3] += row["amount_fen"]

    flags = _Findings()
    groups, totals = _vouchers(history, start, end, flags)
    scored = monitored = observations = 0
    for account, points in groups.items():
        points.sort()
        observations += len(points)
        scored += _lof(points, account, flags)
        monitored += _spc(points, account, flags)
    benford = _benford(totals, natural, flags)
    _fuzzy([p for p in parties.values() if p["kind"] == "supplier"], False, flags)
    _fuzzy(invoices, True, flags)
    graph = _graph(parties, flows, flags)
    findings = sorted(flags.items.values(), key=lambda f: (f["code"], f["id"]))
    return {
        "start": start,
        "end": end,
        "summary": {
            "book": flags.book,
            "vouchers": len(totals),
            "observations": observations,
            "parties": len(parties),
            "invoices": len(invoices),
            "transfers": len(flows),
            "finding_count": len(findings),
            "notice": "结果仅供人工复核，不能直接认定舞弊或据此记账。",
        },
        "lof": {
            "k": _K,
            "min_sample": _MIN_LOF,
            "threshold": 2.0,
            "scored": scored,
            "skipped_small_or_constant": observations - scored,
        },
        "spc": {"window": _WINDOW, "sigma": 3, "scored": monitored},
        "benford": benford,
        "clusters": _clusters(parties, metrics),
        "graph": graph,
        "findings": findings,
    }
