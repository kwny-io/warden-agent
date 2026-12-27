"""经营分析所用的来源记录及跨行校验。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from warden_agent.finance.tables import Row, Source, read


def ordinal(month: str) -> int:
    return int(month[:4]) * 12 + int(month[5:]) - 1


@dataclass(frozen=True)
class Balance:
    row: int
    as_of: date
    side: str
    reference: str
    party: str
    opened: date
    due: date
    amount: int

    @classmethod
    def parse(cls, r: Row) -> Balance:
        side = r.require("方向")
        if side not in ("应收", "应付"):
            raise ValueError("方向须为应收或应付")
        opened = date.fromisoformat(r.day("发生日期"))
        due = date.fromisoformat(r.day("到期日"))
        as_of = date.fromisoformat(r.day("基准日"))
        if opened > due or opened > as_of:
            raise ValueError("发生日期不能晚于到期日或基准日")
        return cls(
            r.number,
            as_of,
            side,
            r.require("单据号"),
            r.require("往来单位"),
            opened,
            due,
            r.amount("未结金额"),
        )


@dataclass(frozen=True)
class Asset:
    row: int
    month: str
    code: str
    name: str
    start: int
    stop: int | None
    cost: int
    residual: int
    life: int

    @classmethod
    def parse(cls, r: Row) -> Asset:
        start = ordinal(r.month("开始折旧月"))
        stop = ordinal(r.month("停止折旧月")) if r.get("停止折旧月") else None
        if stop is not None and stop < start:
            raise ValueError("停止折旧月早于开始折旧月")
        cost, residual, life = r.nonzero("原值"), r.amount("预计净残值"), r.count("折旧月数")
        if residual > cost or not life:
            raise ValueError("预计净残值不能超过原值，折旧月数须大于零")
        return cls(
            r.number,
            r.month("基准月"),
            r.require("资产编号"),
            r.require("资产名称"),
            start,
            stop,
            cost,
            residual,
            life,
        )


@dataclass(frozen=True)
class Batch:
    row: int
    month: str
    code: str
    product: str
    quantity: int
    materials: int
    labor: int
    hours: int
    pool: int

    @classmethod
    def parse(cls, r: Row) -> Batch:
        qty = r.count("完工数量")
        if not qty:
            raise ValueError("完工数量须大于零")
        return cls(
            r.number,
            r.month(),
            r.require("批次号"),
            r.require("产品"),
            qty,
            r.amount("直接材料"),
            r.amount("直接人工"),
            r.hundredths("分配工时"),
            r.amount("当月制造费用"),
        )


@dataclass(frozen=True)
class CashMonth:
    row: int
    month: str
    incoming: int
    outgoing: int
    closing: int

    @classmethod
    def parse(cls, r: Row) -> CashMonth:
        return cls(
            r.number,
            r.month(),
            r.amount("现金流入"),
            r.amount("现金流出"),
            r.amount("期末现金", signed=True),
        )


def read_schedules(
    sources: dict[str, Source],
) -> tuple[tuple[Balance, ...], tuple[Asset, ...], tuple[Batch, ...], tuple[CashMonth, ...]]:
    aging = read(sources["aging"], "aging", Balance.parse) if "aging" in sources else ()
    if len({x.as_of for x in aging}) > 1:
        raise ValueError("往来表只能使用一个基准日，避免重复累计不同日期的余额")
    if len({(x.side, x.party, x.reference) for x in aging}) != len(aging):
        raise ValueError("往来表同方向同单位的单据号重复")
    assets = read(sources["assets"], "assets", Asset.parse) if "assets" in sources else ()
    if len({a.code for a in assets}) != len(assets) or len({a.month for a in assets}) > 1:
        raise ValueError("资产表的资产编号须唯一，基准月须一致")
    batches = read(sources["costs"], "costs", Batch.parse) if "costs" in sources else ()
    if len({(b.month, b.code) for b in batches}) != len(batches):
        raise ValueError("成本表同月批次号重复")
    pools: dict[str, int] = {}
    hours: dict[str, int] = {}
    for b in batches:
        if pools.setdefault(b.month, b.pool) != b.pool:
            raise ValueError(f"成本表第{b.row}行的当月制造费用与同月其他行不一致")
        hours[b.month] = hours.get(b.month, 0) + b.hours
    for m, total in pools.items():
        if total and not hours[m]:
            raise ValueError(f"{m} 制造费用非零，分配工时合计不能为零")
    cash = read(sources["cashflow"], "cashflow", CashMonth.parse) if "cashflow" in sources else ()
    if len({c.month for c in cash}) != len(cash):
        raise ValueError("现金流表月份重复")
    return aging, assets, batches, tuple(sorted(cash, key=lambda c: c.month))
