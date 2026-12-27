"""F807 固定资产卡片、月末折旧及按日事件。金额均为整数分。

购入默认银行付款，origin 可选 credit（赊购，需 supplier）或 surplus（盘盈）。
赊购后用 payment 分笔结算。estimate 调整剩余月数或净残值，shortage 须先盘亏。
start 指定首个折旧月（缺省为购入月），处置当月停止折旧。
同一天先处理付款和盘点，再调整估计、减值、处置，最后计提月末折旧。
"""

from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from warden_agent.finance.journal_store import _date, _kinds, _text
from warden_agent.finance.records import ordinal
from warden_agent.finance.tables import rounded

type Data = dict[str, Any]

_ORDER = {"payment": 0, "inventory": 1, "estimate": 2, "impair": 3, "dispose": 4, "shortage": 5}


def _amount(value: Any, label: str, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError(f"{label}须为不小于 {minimum} 的整数，且不超过有符号 64 位上限")
    return value


def _visible(records: Any, cutoff: str) -> list[Data]:
    if not isinstance(records, list):
        raise ValueError("资产清单和事件必须为列表")
    result, seen = [], set()
    for row in records:
        if not isinstance(row, dict):
            raise ValueError("资产卡片和事件必须为对象")
        _date(row.get("day", ""))
        if row["day"] > cutoff:
            continue
        code = row.get("id", "")
        _text(code, "资产或事件编号")
        if len(code) > 64 or ":" in code:
            raise ValueError("编号不能包含冒号或超过 64 个字符")
        if code in seen:
            raise ValueError("资产编号或事件编号重复")
        seen.add(code)
        result.append(row)
    return result


def _events(records: Any, assets: dict[str, Data], cutoff: str) -> dict[str, list[Data]]:
    grouped: dict[str, list[Data]] = defaultdict(list)
    seen = set()
    for event in _visible(records, cutoff):
        code, kind, day = event.get("asset"), event.get("type"), event["day"]
        if not isinstance(code, str) or code not in assets or day < assets[code]["day"]:
            raise ValueError("事件关联的资产不存在或尚未购入")
        if not isinstance(kind, str) or kind not in _ORDER:
            raise ValueError("未知资产事件")
        fields = event.keys() - {"id", "asset", "day", "type"}
        if kind == "estimate":
            if not fields or fields - {"remaining_months", "residual"}:
                raise ValueError("估计变更须指定新残值或剩余月数")
        elif fields != {"inventory": {"found"}, "shortage": set()}.get(kind, {"amount"}):
            raise ValueError("资产事件字段不符")
        key = (code, day, kind)
        if key in seen and kind != "payment":
            raise ValueError("同一资产同日同类事件重复")
        seen.add(key)
        grouped[code].append(event)
    for items in grouped.values():
        items.sort(key=lambda e: (e["day"], _ORDER[e["type"]], e["id"]))
    return grouped


def _entry(day: str, kind: str, ref: str, *amounts: tuple[str, str, int]) -> Data:
    """正数借方，负数贷方。稳定来源保留在重跑、截点变化和输入重排后。"""
    lines = [
        {"account": account, "kind": category, "debit": max(value, 0), "credit": max(-value, 0)}
        for account, category, value in amounts
        if value
    ]
    _kinds(lines)
    result: Data = {
        "day": day,
        "number": f"FA-{kind}-{ref.replace(':', '-')}",
        "source": f"asset:{kind}:{ref}",
        "lines": lines,
    }
    if any(row["account"] == "银行存款" for row in lines):
        result["flow"] = "投资"
    return result


def _month_end(index: int) -> str:
    year, zero = divmod(index, 12)
    month = zero + 1
    return f"{year:04}-{month:02}-{monthrange(year, month)[1]:02}"


@dataclass
class _Plan:
    entries: list[Data]
    schedule: list[Data]
    inventories: list[Data]

    def card(self, asset: Data, events: list[Data], cutoff: str) -> Data:
        if asset.keys() - {
            "id",
            "name",
            "day",
            "cost",
            "residual",
            "months",
            "start",
            "origin",
            "supplier",
        }:
            raise ValueError("未知资产卡片字段")
        code, day = asset["id"], asset["day"]
        _text(asset.get("name", ""), "资产名称")
        cost = _amount(asset.get("cost"), "原值", minimum=1)
        residual = _amount(asset.get("residual", 0), "预计净残值")
        months = _amount(asset.get("months"), "折旧月数", minimum=1)
        start = asset.get("start", day[:7])
        _date(start, monthly=True)
        first = ordinal(start)
        end = first + months
        if start < day[:7] or end - 1 > ordinal("9999-12") or residual > cost:
            raise ValueError("资产折旧期间或预计净残值无效")

        origin = asset.get("origin", "cash")
        if origin not in ("cash", "credit", "surplus"):
            raise ValueError("资产来源须为 cash、credit 或 surplus")
        if origin == "credit":
            _text(asset.get("supplier", ""), "赊购供应商")
        elif "supplier" in asset:
            raise ValueError("只有赊购卡片允许指定应付供应商")
        counter = {
            "cash": ("银行存款", "资产"),
            "credit": ("应付设备款", "负债"),
            "surplus": ("盘盈收益", "收入"),
        }[origin]
        self.entries.append(
            _entry(
                day,
                "1" if origin == "cash" else origin,
                code,
                ("固定资产", "资产", cost),
                (*counter, -cost),
            )
        )
        payable = cost if origin == "credit" else 0
        extra: Data = {}
        if origin == "credit":
            extra["payments"] = []
        estimates: list[Data] = []
        depreciation = impairment = 0
        cursor = segment = first
        base = cost - residual
        pending = False
        disposal: Data | None = None

        def accrue(until: int) -> None:
            # 按累计额四舍五入后取差。减值时锁定已计提的历史，剩余年限重新分摊。
            nonlocal cursor, depreciation
            while cursor < min(until, end):
                at = _month_end(cursor)
                elapsed = cursor - segment
                life = end - segment
                amount = rounded(base * (elapsed + 1), life) - rounded(base * elapsed, life)
                depreciation += amount
                self.schedule.append(
                    {
                        "asset": code,
                        "day": at,
                        "amount": amount,
                        "depreciation": depreciation,
                        "net": cost - depreciation - impairment,
                    }
                )
                if amount:
                    self.entries.append(
                        _entry(
                            at,
                            "4",
                            f"{code}:{at[:7]}",
                            ("折旧费用", "费用", amount),
                            ("累计折旧", "资产", -amount),
                        )
                    )
                cursor += 1

        for event in events:
            at = event["day"]
            # 处置不自动解除既有设备应付债务。
            if event["type"] == "payment":
                paid = _amount(event["amount"], "设备付款", minimum=1)
                if paid > payable:
                    raise ValueError("设备付款超过未付赊购余额")
                payable -= paid
                extra["payments"].append({**event, "payable": payable})
                self.entries.append(
                    _entry(
                        at,
                        "payment",
                        event["id"],
                        ("应付设备款", "负债", paid),
                        ("银行存款", "资产", -paid),
                    )
                )
                continue
            if disposal is not None:
                raise ValueError("资产处置后不能再登记事件")
            accrue(ordinal(at[:7]))
            net = cost - depreciation - impairment
            if event["type"] == "inventory":
                if type(event["found"]) is not bool:
                    raise ValueError("盘点 found 须为布尔值")
                pending = not event["found"]
                self.inventories.append({**event, "net": net, "pending": pending})
            elif event["type"] == "estimate":
                remaining = _amount(
                    event.get("remaining_months", end - cursor), "剩余折旧月数", minimum=1
                )
                revised = _amount(event.get("residual", residual), "新残值")
                if cursor >= end or cursor + remaining - 1 > ordinal("9999-12") or revised > net:
                    raise ValueError("已提足或新剩余期间、净残值无效")
                if remaining == end - cursor and revised == residual:
                    raise ValueError("估计未发生变化")
                estimates.append(
                    {
                        **event,
                        "net": net,
                        "previous_residual": residual,
                        "previous_months": end - cursor,
                    }
                )
                residual = revised
                segment = cursor
                end = cursor + remaining
                base = net - residual
            elif event["type"] == "shortage":
                if not pending:
                    raise ValueError("处理盘亏前须有未解决的盘点缺失记录")
                pending = False
                disposal = {
                    "id": event["id"],
                    "day": at,
                    "amount": 0,
                    "net": net,
                    "gain": -net,
                    "type": "shortage",
                }
                self.entries.append(
                    _entry(
                        at,
                        "shortage",
                        event["id"],
                        ("累计折旧", "资产", depreciation),
                        ("固定资产减值准备", "资产", impairment),
                        ("盘亏损失", "费用", net),
                        ("固定资产", "资产", -cost),
                    )
                )
            elif event["type"] == "impair":
                amount = _amount(event["amount"], "减值金额", minimum=1)
                if amount > net:
                    raise ValueError("资产减值金额超过当时账面净值")
                impairment += amount
                segment = cursor
                base = max(0, net - amount - residual)
                self.entries.append(
                    _entry(
                        at,
                        "2",
                        event["id"],
                        ("资产减值损失", "费用", amount),
                        ("固定资产减值准备", "资产", -amount),
                    )
                )
            else:
                proceeds = _amount(event["amount"], "处置收款")
                gain = proceeds - net
                disposal = {
                    "id": event["id"],
                    "day": at,
                    "amount": proceeds,
                    "net": net,
                    "gain": gain,
                }
                self.entries.append(
                    _entry(
                        at,
                        "3",
                        code,
                        ("银行存款", "资产", proceeds),
                        ("累计折旧", "资产", depreciation),
                        ("固定资产减值准备", "资产", impairment),
                        ("资产处置损失", "费用", max(-gain, 0)),
                        ("固定资产", "资产", -cost),
                        ("资产处置收益", "收入", -max(gain, 0)),
                    )
                )

        if disposal is None:
            index = ordinal(cutoff[:7])
            accrue(index + int(cutoff == _month_end(index)))
        if origin == "credit":
            extra["payable"] = payable
        if estimates:
            extra.update(estimates=estimates, remaining_months=0 if disposal else end - cursor)
        return {
            **asset,
            **extra,
            "start": start,
            "residual": residual,
            "depreciation": depreciation,
            "impairment": impairment,
            "net": 0 if disposal else cost - depreciation - impairment,
            "status": "disposed" if disposal else "depreciated" if cursor == end else "active",
            "disposal": disposal,
            "pending": pending,
            "elapsed": cursor - first,
        }


def plan_assets(config: Data, as_of: str) -> Data:
    """返回截至当日的卡片、盘点、实际月末折旧计划、凭证及在册余额。"""
    _date(as_of)
    if not isinstance(config, dict) or config.keys() - {"assets", "events"}:
        raise ValueError("资产配置仅接受 assets 和 events")
    assets = {item["id"]: item for item in _visible(config.get("assets"), as_of)}
    grouped = _events(config.get("events", []), assets, as_of)
    plan = _Plan([], [], [])
    cards = [plan.card(assets[key], grouped.get(key, []), as_of) for key in sorted(assets)]
    active = [card for card in cards if card["disposal"] is None]
    summary = {
        field: sum(item[field] for item in active)
        for field in ("cost", "depreciation", "impairment", "net")
    }
    summary.update(
        active=len(active),
        disposed=len(cards) - len(active),
        gain=sum(c["disposal"]["gain"] for c in cards if c["disposal"]),
        pending=sum(c["pending"] for c in cards),
    )
    if any("payable" in card for card in cards):
        summary["payable"] = sum(card.get("payable", 0) for card in cards)
    return {
        "as_of": as_of,
        "cards": cards,
        "summary": summary,
        "entries": sorted(plan.entries, key=lambda x: (x["day"], x["number"])),
        "schedule": sorted(plan.schedule, key=lambda x: (x["day"], x["asset"])),
        "inventories": sorted(plan.inventories, key=lambda x: (x["day"], x["asset"])),
    }
