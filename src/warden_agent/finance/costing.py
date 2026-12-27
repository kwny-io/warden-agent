"""F901。按日期和同日录入顺序重放成本事件，金额为整数分，数量按最小计量单位。

purchase(sku, qty, amount) 购料，issue(sku, qty, order) 领料或领用上道工序的产品。
pool(pool, amount) 归集已支付的人工、制造费用等，allocate(pool, targets[, amount])
按正整数权重分配给 order:订单 或 pool:下级池。finish(order, sku, qty[, amount])
完工入库。分配和完工未指定金额时转出全部余额。sale(sku, qty, amount) 销售收款。
每项都有 id、day 和 type。金额均为该笔总额，购销即收付，不拆税，不生成工资凭证。
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

from warden_agent.finance.journal_store import _date, _kinds, _text
from warden_agent.finance.tables import rounded

type Data = dict[str, Any]
type Posting = tuple[str, str, int]

_FIELDS = {
    "purchase": {"sku", "qty", "amount"},
    "issue": {"sku", "qty", "order"},
    "pool": {"pool", "amount"},
    "allocate": {"pool", "targets"},
    "finish": {"order", "sku", "qty"},
    "sale": {"sku", "qty", "amount"},
}
_RAW = "原材料"
_GOODS = "库存商品"
_WIP = "生产成本"
_BANK = "银行存款"
_COGS = "主营业务成本"
_SALES = "主营业务收入"


def _key(value: str, field: str) -> None:
    _text(value, field)
    if ":" in value or len(value) > 64:
        raise ValueError(f"{field}不能含冒号或超过 64 个字符")


def _positive(value: object, field: str) -> None:
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError(f"{field}须为正整数且不超过有符号 64 位上限")


def _validate(event: Data) -> None:
    if not isinstance(event, dict):
        raise ValueError("成本事件必须是对象")
    kind = event.get("type")
    if not isinstance(kind, str) or kind not in _FIELDS:
        raise ValueError("未知成本事件类型")
    fields = _FIELDS[kind] | {"id", "type", "day"}
    if kind in {"allocate", "finish"} and "amount" in event:
        fields.add("amount")
    if event.keys() != fields:
        raise ValueError(f"{kind} 事件字段缺失或多余")
    _date(event["day"])
    for field in ("id", "sku", "order", "pool"):
        if field in event:
            _key(event[field], field)
    if "amount" in event:
        _positive(event["amount"], "金额（分）")
    if "qty" in event:
        _positive(event["qty"], "数量")
    if kind == "allocate":
        targets = event["targets"]
        if not isinstance(targets, dict) or not targets:
            raise ValueError("分配目标须为非空权重表")
        for target, weight in targets.items():
            _text(target, "分配目标")
            tag, _, name = target.partition(":")
            if tag not in {"order", "pool"}:
                raise ValueError("分配目标须为 order:订单 或 pool:下级池")
            _key(name, "目标编号")
            if tag == "pool" and name == event["pool"]:
                raise ValueError("成本池不能向自身分配")
            _positive(weight, "分配权重")


@dataclass
class _Stock:
    account: str
    qty: int = 0
    cost: int = 0

    def remove(self, qty: int) -> int:
        if qty > self.qty:
            raise ValueError("库存不足，禁止负库存")
        # 直接按当前总成本与总数量计算，整批出清时自然带走全部尾差。
        cost = rounded(self.cost * qty, self.qty)
        self.qty -= qty
        self.cost -= cost
        return cost


@dataclass
class _Balance:
    opening: int = 0
    added: int = 0
    transferred: int = 0

    @property
    def amount(self) -> int:
        return self.opening + self.added - self.transferred

    def change(self, delta: int, prior: bool) -> None:
        if prior:
            self.opening += delta
        elif delta < 0:
            self.transferred -= delta
        else:
            self.added += delta

    def transfer(self, event: Data, prior: bool) -> int:
        amount = event.get("amount", self.amount)
        if not self.amount or amount > self.amount:
            raise ValueError("在产品或成本池余额不足，禁止超额转出")
        self.change(-amount, prior)
        return int(amount)

    def row(self) -> Data:
        return {
            "opening": self.opening,
            "added": self.added,
            "transferred": self.transferred,
            "amount": self.amount,
        }


def _pool(name: str) -> str:
    return f"成本池-{name}"


class _Plan:
    def __init__(self, as_of: str) -> None:
        self.as_of = as_of
        self.stock: dict[str, _Stock] = {}
        self.wip: dict[str, _Balance] = defaultdict(_Balance)
        self.pools: dict[str, _Balance] = defaultdict(_Balance)
        self.entries: list[Data] = []
        self.movements: list[Data] = []
        self.allocations: list[Data] = []
        self.sales: list[Data] = []
        self.purchases = self.pool_cost = 0

    def entry(self, event: Data, *postings: Posting) -> None:
        lines = [
            {"account": name, "kind": kind, "debit": max(0, value), "credit": max(0, -value)}
            for name, kind, value in postings
            if value
        ]
        # 小批领料可能舍入为零分。保留实物流水，不伪造零金额分录。
        if not lines:
            return
        _kinds(lines)
        self.entries.append(
            {
                "day": event["day"],
                "number": f"COST-{event['id']}",
                "source": f"cost:{event['id']}",
                "lines": lines,
                "flow": "经营",
            }
        )

    def allocate(self, event: Data, prior: bool) -> None:
        pool = event["pool"]
        amount = self.pools[pool].transfer(event, prior)
        targets: dict[str, int] = event["targets"]
        denominator = sum(targets.values())
        parts = {k: divmod(amount * w, denominator) for k, w in targets.items()}
        tail = amount - sum(whole for whole, _ in parts.values())
        winners = set(sorted(parts, key=lambda k: (-parts[k][1], k))[:tail])
        debits: Counter[str] = Counter()
        for target in sorted(parts):
            tag, name = target.split(":")
            whole, remainder = parts[target]
            extra = int(target in winners)
            share = whole + extra
            balance = self.wip[name] if tag == "order" else self.pools[name]
            balance.change(share, prior)
            debits[_WIP if tag == "order" else _pool(name)] += share
            self.allocations.append(
                {
                    "id": event["id"],
                    "day": event["day"],
                    "pool": pool,
                    "target": target,
                    "weight": targets[target],
                    "denominator": denominator,
                    "remainder": remainder,
                    "extra": extra,
                    "amount": share,
                }
            )
        self.entry(
            event,
            *((account, "成本", value) for account, value in sorted(debits.items())),
            (_pool(pool), "成本", -amount),
        )

    def apply(self, event: Data) -> None:
        kind = event["type"]
        prior = event["day"][:7] < self.as_of[:7]
        if kind == "pool":
            pool, amount = event["pool"], event["amount"]
            self.pools[pool].change(amount, prior)
            self.pool_cost += amount
            self.entry(event, (_pool(pool), "成本", amount), (_BANK, "资产", -amount))
            return
        if kind == "allocate":
            self.allocate(event, prior)
            return

        sku, qty = event["sku"], event["qty"]
        if kind in {"purchase", "finish"}:
            account = _RAW if kind == "purchase" else _GOODS
            item = self.stock.setdefault(sku, _Stock(account))
            if item.account != account:
                raise ValueError("同一存货编号不能混用原材料和产成品")
            if kind == "purchase":
                cost = event["amount"]
                self.purchases += cost
                self.entry(event, (_RAW, "资产", cost), (_BANK, "资产", -cost))
            else:
                cost = self.wip[event["order"]].transfer(event, prior)
                self.entry(event, (_GOODS, "资产", cost), (_WIP, "成本", -cost))
            item.qty += qty
            item.cost += cost
        else:
            if sku not in self.stock:
                raise ValueError("存货尚未入库")
            item = self.stock[sku]
            cost = item.remove(qty)
            if kind == "issue":
                self.wip[event["order"]].change(cost, prior)
                self.entry(event, (_WIP, "成本", cost), (item.account, "资产", -cost))
            else:
                revenue = event["amount"]
                self.entry(
                    event,
                    (_BANK, "资产", revenue),
                    (_SALES, "收入", -revenue),
                    (_COGS, "费用", cost),
                    (item.account, "资产", -cost),
                )
                self.sales.append(
                    {
                        "id": event["id"],
                        "day": event["day"],
                        "sku": sku,
                        "qty": qty,
                        "revenue": revenue,
                        "cost": cost,
                        "gross_profit": revenue - cost,
                    }
                )
        self.movements.append(
            {**event, "cost": cost, "balance_qty": item.qty, "balance_cost": item.cost}
        )

    def result(self) -> Data:
        raw = sum(s.cost for s in self.stock.values() if s.account == _RAW)
        goods = sum(s.cost for s in self.stock.values() if s.account == _GOODS)
        wip = sum(b.amount for b in self.wip.values())
        pools = sum(b.amount for b in self.pools.values())
        revenue = sum(s["revenue"] for s in self.sales)
        cogs = sum(s["cost"] for s in self.sales)
        inputs = self.purchases + self.pool_cost
        difference = inputs - raw - goods - wip - pools - cogs
        # 独立汇总凭证净发生额，对照存货、生产成本、逐个成本池及购销收付。
        ledger: Counter[str] = Counter()
        for entry in self.entries:
            for line in entry["lines"]:
                ledger[line["account"]] += line["debit"] - line["credit"]
        expected = Counter(
            {
                _RAW: raw,
                _GOODS: goods,
                _WIP: wip,
                _SALES: -revenue,
                _COGS: cogs,
                _BANK: revenue - inputs,
                **{_pool(name): b.amount for name, b in self.pools.items()},
            }
        )
        if difference or ledger != expected:
            raise ValueError("成本投入、存货、在产、销售成本与凭证勾稽不符")
        return {
            "as_of": self.as_of,
            "entries": self.entries,
            "inventory": [
                {
                    "sku": sku,
                    "account": s.account,
                    "qty": s.qty,
                    "cost": s.cost,
                    "unit_cost": rounded(s.cost, s.qty) if s.qty else 0,
                }
                for sku, s in sorted(self.stock.items())
            ],
            "wip": [{"order": name, **b.row()} for name, b in sorted(self.wip.items())],
            "pools": [{"pool": name, **b.row()} for name, b in sorted(self.pools.items())],
            "movements": self.movements,
            "allocations": self.allocations,
            "sales": self.sales,
            "summary": {
                "purchases": self.purchases,
                "pool_cost": self.pool_cost,
                "raw_materials": raw,
                "finished_goods": goods,
                "inventory": raw + goods,
                "wip": wip,
                "pools": pools,
                "revenue": revenue,
                "cogs": cogs,
                "gross_profit": revenue - cogs,
                "difference": difference,
                "balanced": True,
            },
        }


def plan_cost(config: Data, as_of: str) -> Data:
    """重放截至当日的全量成本历史。汇总为累计值，在产和成本池展示截止月的期初与变动。"""
    _date(as_of)
    if (
        not isinstance(config, dict)
        or config.keys() != {"events"}
        or not isinstance(config["events"], list)
    ):
        raise ValueError("成本配置必须且只能包含 events 列表")
    plan = _Plan(as_of)
    seen: set[str] = set()
    previous = ""
    for event in config["events"]:
        _validate(event)
        if event["id"] in seen:
            raise ValueError("成本事件编号重复")
        seen.add(event["id"])
        if event["day"] < previous:
            raise ValueError("成本事件须按日期顺序追加，不能倒序补录")
        previous = event["day"]
        if previous <= as_of:
            try:
                plan.apply(event)
            except ValueError as exc:
                raise ValueError(f"成本事件 {event['id']} 处理失败，{exc}") from exc
    return plan.result()
