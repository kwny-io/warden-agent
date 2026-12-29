"""分仓分批库存管理报表。按日和录入顺序重放，不向总账写入凭证。

金额为整数分，数量为最小计量单位的整数。购销 amount 均为整笔总价。
仓库、物料、批次三项共同标识一份库存，仓内按批次移动加权平均计价。
采购退货的原单退款和实物出库成本分开核算。销售退货和退料按原单成本退回。
物料清单为单层，每次按整套需求指定实际领用批次。一个工单一次结清完工。
盘点 qty 为实盘数，只有盘盈时需提供新增库存总价值 amount。
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from warden_agent.finance.journal_store import _date, _text
from warden_agent.finance.tables import rounded

type Data = dict[str, Any]
type Key = tuple[str, str, str]
type Recipe = tuple[str, dict[str, int]]

_BASE = {"id", "day", "type", "warehouse", "qty"}
_FIELDS = {
    "purchase": {"amount"},
    "sale": {"amount"},
    "transfer": {"to_warehouse"},
    "issue": {"order"},
    "bom_issue": {"order", "bom", "allocations"},
    "finish": {"order"},
    "return": {"source"},
    "sale_return": {"source"},
    "purchase_return": {"source"},
    "count": set(),
}


def _code(value: str) -> None:
    _text(value, "编号")
    if len(value) > 64:
        raise ValueError("编号不能超过 64 个字符")


def _integer(value: object, *, zero: bool = False) -> None:
    minimum = 0 if zero else 1
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError("数量及金额须为有符号 64 位正整数，实盘数可为零")


def _parts(rows: object, *, allocated: bool) -> dict[str, int]:
    if not isinstance(rows, list) or not rows:
        raise ValueError("物料清单用量及领料明细不能为空")
    fields = {"sku", "qty", "batch"} if allocated else {"sku", "qty"}
    seen = set()
    totals: Counter[str] = Counter()
    for row in rows:
        if not isinstance(row, dict) or row.keys() != fields:
            raise ValueError("物料明细字段不正确")
        _code(row["sku"])
        _integer(row["qty"])
        if allocated:
            _code(row["batch"])
        key = row["sku"], row.get("batch")
        if key in seen:
            raise ValueError("物料明细重复")
        seen.add(key)
        totals[row["sku"]] += row["qty"]
        _integer(totals[row["sku"]])
    return dict(totals)


def _recipes(rows: object) -> dict[str, Recipe]:
    if not isinstance(rows, list):
        raise ValueError("boms 须为列表")
    recipes: dict[str, Recipe] = {}
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"id", "product", "components"}:
            raise ValueError("物料清单字段不正确")
        code, product = row["id"], row["product"]
        _code(code)
        _code(product)
        items = _parts(row["components"], allocated=False)
        if code in recipes or product in items:
            raise ValueError("物料清单编号重复或产品不能作为自身原料")
        recipes[code] = product, items
    return recipes


def _validate(event: Data, recipes: dict[str, Recipe]) -> None:
    if not isinstance(event, dict):
        raise ValueError("库存事件须为对象")
    kind = event.get("type")
    if not isinstance(kind, str) or kind not in _FIELDS:
        raise ValueError("未知库存事件类型")
    fields = _BASE | _FIELDS[kind]
    if kind != "bom_issue":
        fields.update(("sku", "batch"))
    if kind == "count" and "amount" in event:
        fields.add("amount")
    if event.keys() != fields:
        raise ValueError(f"{kind} 库存事件字段缺失或多余")
    _date(event["day"])
    for name in fields - {"type", "qty", "amount", "day", "allocations"}:
        _code(event[name])
    _integer(event["qty"], zero=kind == "count")
    if "amount" in event:
        _integer(event["amount"])
    if kind == "transfer" and event["warehouse"] == event["to_warehouse"]:
        raise ValueError("调拨仓库不能相同")
    if kind == "bom_issue":
        if event["bom"] not in recipes:
            raise ValueError("物料清单不存在")
        required = recipes[event["bom"]][1]
        totals = _parts(event["allocations"], allocated=True)
        if totals != {sku: q * event["qty"] for sku, q in required.items()}:
            raise ValueError("领料明细与物料清单的整套用量不一致")


@dataclass
class _Stock:
    qty: int = 0
    cost: int = 0
    opening_qty: int = 0
    opening_cost: int = 0

    def price(self, qty: int) -> int:
        if qty > self.qty:
            raise ValueError("指定仓库、物料和批次库存不足，禁止负库存")
        return rounded(self.cost * qty, self.qty)


@dataclass
class _Source:
    kind: str
    qty: int
    cost: int
    amount: int = 0
    order: str | None = None
    returned: int = 0

    def undo(self, kind: str, qty: int) -> tuple[int, int]:
        valid = {
            "return": ("issue", "bom_issue"),
            "purchase_return": ("purchase",),
            "sale_return": ("sale",),
        }
        if self.kind not in valid[kind] or qty > self.qty - self.returned:
            raise ValueError("退回类型不匹配或超过原单可退数量")

        # 按累计比例求差，同一原单任意拆分退回，最后一件带回精确尾差。
        def share(total: int) -> int:
            return rounded(total * (self.returned + qty), self.qty) - rounded(
                total * self.returned, self.qty
            )

        cost, amount = share(self.cost), share(self.amount)
        self.returned += qty
        return cost, amount


@dataclass
class _Order:
    bom: str | None
    inputs: Counter[str] = field(default_factory=Counter)
    issued: int = 0
    returned: int = 0
    finished_qty: int = 0
    product: str | None = None

    @property
    def cost(self) -> int:
        return self.issued - self.returned


class _Plan:
    def __init__(self, as_of: str, recipes: dict[str, Recipe]):
        self.as_of = as_of
        self.recipes = recipes
        self.stock: dict[Key, _Stock] = defaultdict(_Stock)
        self.sources: dict[tuple[str, Key], _Source] = {}
        self.orders: dict[str, _Order] = {}
        self.movements: list[Data] = []
        self.sales: list[Data] = []
        self.counts: list[Data] = []
        self.purchases = self.purchase_returns = self.purchase_return_cost = 0
        self.gain = self.loss = 0

    def move(self, event: Data, key: Key, qty: int, cost: int, order: str | None = None) -> None:
        warehouse, sku, batch = key
        item = self.stock[key]
        item.qty += qty
        item.cost += cost
        _integer(item.qty, zero=True)
        _integer(item.cost, zero=True)
        if item.qty == 0 and item.cost:
            raise ValueError("出清批次存在未结转的成本")
        if event["day"][:7] < self.as_of[:7]:
            item.opening_qty, item.opening_cost = item.qty, item.cost
        self.movements.append(
            {
                "id": event["id"],
                "day": event["day"],
                "type": event["type"],
                "warehouse": warehouse,
                "sku": sku,
                "batch": batch,
                "qty": qty,
                "cost": cost,
                "balance_qty": item.qty,
                "balance_cost": item.cost,
                "source": event.get("source"),
                "order": order,
            }
        )

    def issue(self, event: Data) -> None:
        name, bom = event["order"], event.get("bom")
        order = self.orders.setdefault(name, _Order(bom))
        if order.finished_qty or order.bom != bom:
            raise ValueError("工单已经完工或混用了不同领料方式或清单")
        if bom:
            order.product = self.recipes[bom][0]
        for row in event.get("allocations", [event]):
            key = event["warehouse"], row["sku"], row["batch"]
            qty = row["qty"]
            cost = self.stock[key].price(qty)
            self.move(event, key, -qty, -cost, name)
            order.inputs[row["sku"]] += qty
            order.issued += cost
            self.sources[event["id"], key] = _Source(event["type"], qty, cost, order=name)

    def finish(self, event: Data, key: Key) -> None:
        order = self.orders.get(event["order"])
        if not order or order.finished_qty or not any(order.inputs.values()):
            raise ValueError("工单不存在、无在用物料或已经完工")
        sku, qty = event["sku"], event["qty"]
        if order.bom:
            product, parts = self.recipes[order.bom]
            if sku != product or order.inputs != {s: n * qty for s, n in parts.items()}:
                raise ValueError("完工产品或数量与扣除退料后的物料清单不一致")
        elif order.inputs[sku]:
            raise ValueError("完工产品不能作为自身原料")
        order.finished_qty = qty
        order.product = sku
        self.move(event, key, qty, order.cost, event["order"])

    def undo(self, event: Data, key: Key) -> None:
        source = self.sources.get((event["source"], key))
        if source is None:
            raise ValueError("找不到同仓库、物料和批次的原单")
        kind, qty = event["type"], event["qty"]
        cost, amount = source.undo(kind, qty)
        if kind == "purchase_return":
            removed = self.stock[key].price(qty)
            self.move(event, key, -qty, -removed)
            self.purchase_return_cost += removed
            self.purchase_returns += amount
        elif kind == "sale_return":
            self.move(event, key, qty, cost)
            self.sale(event, -amount, -cost)
        else:
            if source.order is None or self.orders[source.order].finished_qty:
                raise ValueError("完工后不能退料")
            order = self.orders[source.order]
            order.returned += cost
            order.inputs[key[1]] -= qty
            self.move(event, key, qty, cost, source.order)

    def sale(self, event: Data, revenue: int, cost: int) -> None:
        self.sales.append(
            {**event, "revenue": revenue, "cost": cost, "gross_profit": revenue - cost}
        )

    def count(self, event: Data, key: Key) -> None:
        before = self.stock[key].qty
        delta = event["qty"] - before
        if (delta > 0) != ("amount" in event):
            raise ValueError("只有盘盈时必须填写新增库存总价值 amount")
        cost = event.get("amount", 0)
        if delta < 0:
            cost = -self.stock[key].price(-delta)
        self.gain += max(cost, 0)
        self.loss += max(-cost, 0)
        self.counts.append(
            {**event, "book_qty": before, "difference_qty": delta, "difference_cost": cost}
        )
        self.move(event, key, delta, cost)

    def apply(self, event: Data) -> None:
        kind, qty = event["type"], event["qty"]
        if kind in {"issue", "bom_issue"}:
            self.issue(event)
            return
        key = event["warehouse"], event["sku"], event["batch"]
        if kind in {"purchase", "sale"}:
            amount = event["amount"]
            if kind == "purchase":
                cost = amount
                self.move(event, key, qty, cost)
                self.purchases += amount
            else:
                cost = self.stock[key].price(qty)
                self.move(event, key, -qty, -cost)
                self.sale(event, amount, cost)
            self.sources[event["id"], key] = _Source(kind, qty, cost, amount)
        elif kind == "transfer":
            cost = self.stock[key].price(qty)
            self.move(event, key, -qty, -cost)
            self.move(event, (event["to_warehouse"], key[1], key[2]), qty, cost)
        elif kind == "count":
            self.count(event, key)
        elif kind == "finish":
            self.finish(event, key)
        else:
            self.undo(event, key)

    def report(self) -> Data:
        warehouse_costs: Counter[str] = Counter()
        inventory = []
        for (warehouse, sku, batch), item in sorted(self.stock.items()):
            warehouse_costs[warehouse] += item.cost
            inventory.append(
                {
                    "warehouse": warehouse,
                    "sku": sku,
                    "batch": batch,
                    "qty": item.qty,
                    "cost": item.cost,
                    "unit_cost": rounded(item.cost, item.qty) if item.qty else 0,
                    "opening_qty": item.opening_qty,
                    "opening_cost": item.opening_cost,
                }
            )
        orders: list[Data] = [
            {
                "order": name,
                "bom": o.bom,
                "product": o.product,
                "issued": o.issued,
                "returned": o.returned,
                "finished_qty": o.finished_qty,
                "finished_cost": o.cost if o.finished_qty else 0,
                "wip": 0 if o.finished_qty else o.cost,
                "materials": dict(sorted(o.inputs.items())),
            }
            for name, o in sorted(self.orders.items())
        ]
        wip = sum(row["wip"] for row in orders)
        revenue = sum(row["revenue"] for row in self.sales)
        cogs = sum(row["cost"] for row in self.sales)
        total = sum(warehouse_costs.values())
        variance = self.purchase_returns - self.purchase_return_cost
        difference = (
            self.purchases
            - self.purchase_returns
            + variance
            + self.gain
            - self.loss
            - total
            - wip
            - cogs
        )
        # 从实物流水独立重算，按仓库、物料和批次逐项对比结存数量和金额。
        quantities: Counter[Key] = Counter()
        values: Counter[Key] = Counter()
        for row in self.movements:
            key = row["warehouse"], row["sku"], row["batch"]
            quantities[key] += row["qty"]
            values[key] += row["cost"]
        if difference or any(
            (quantities[k], values[k]) != (v.qty, v.cost) for k, v in self.stock.items()
        ):
            raise ValueError("库存流水、余额、在产与销售成本勾稽不符")
        return {
            "as_of": self.as_of,
            "inventory": inventory,
            "warehouses": [
                {"warehouse": name, "cost": cost} for name, cost in sorted(warehouse_costs.items())
            ],
            "orders": orders,
            "sales": self.sales,
            "counts": self.counts,
            "movements": self.movements,
            "summary": {
                "purchases": self.purchases,
                "purchase_returns": self.purchase_returns,
                "purchase_return_cost": self.purchase_return_cost,
                "purchase_variance": variance,
                "count_gain": self.gain,
                "count_loss": self.loss,
                "inventory": total,
                "wip": wip,
                "revenue": revenue,
                "cogs": cogs,
                "gross_profit": revenue - cogs,
                "difference": difference,
                "balanced": True,
            },
        }


def inventory(config: Data, as_of: str) -> Data:
    """重算截至业务日的库存。汇总为历史累计额，期初为截止月月初。"""
    _date(as_of)
    if (
        not isinstance(config, dict)
        or config.keys() - {"boms", "events"}
        or not isinstance(config.get("events"), list)
    ):
        raise ValueError("库存配置须提供 events 列表和可选的 boms 物料清单")
    recipes = _recipes(config.get("boms", []))
    plan = _Plan(as_of, recipes)
    seen: set[str] = set()
    previous = ""
    for event in config["events"]:
        _validate(event, recipes)
        if event["id"] in seen:
            raise ValueError("库存事件编号重复")
        seen.add(event["id"])
        if event["day"] < previous:
            raise ValueError("库存事件须按日期顺序追加")
        previous = event["day"]
        if previous <= as_of:
            try:
                plan.apply(event)
            except ValueError as exc:
                raise ValueError(f"库存事件 {event['id']} 处理失败，{exc}") from exc
    return plan.report()


def inventory_example() -> Data:
    """两座模拟仓库的完整进销存示例，可按 2026-09-30 回放。"""
    m = {"warehouse": "A", "sku": "M", "batch": "M1"}
    p = {"warehouse": "A", "sku": "P", "batch": "P1"}
    f = {"warehouse": "A", "sku": "F", "batch": "F1"}
    return {
        "boms": [
            {
                "id": "B1",
                "product": "F",
                "components": [{"sku": "M", "qty": 2}, {"sku": "P", "qty": 1}],
            }
        ],
        "events": [
            {**m, "id": "M-IN", "day": "2026-09-01", "type": "purchase", "qty": 10, "amount": 1001},
            {**p, "id": "P-IN", "day": "2026-09-01", "type": "purchase", "qty": 6, "amount": 600},
            {
                **m,
                "id": "T",
                "day": "2026-09-02",
                "type": "transfer",
                "qty": 2,
                "to_warehouse": "B",
            },
            {
                "id": "I",
                "day": "2026-09-03",
                "type": "bom_issue",
                "warehouse": "A",
                "order": "WO1",
                "bom": "B1",
                "qty": 3,
                "allocations": [
                    {"sku": "M", "batch": "M1", "qty": 6},
                    {"sku": "P", "batch": "P1", "qty": 3},
                ],
            },
            {**m, "id": "RM", "day": "2026-09-04", "type": "return", "source": "I", "qty": 2},
            {**p, "id": "RP", "day": "2026-09-04", "type": "return", "source": "I", "qty": 1},
            {**f, "id": "FIN", "day": "2026-09-05", "type": "finish", "order": "WO1", "qty": 2},
            {**f, "id": "S", "day": "2026-09-06", "type": "sale", "qty": 2, "amount": 1001},
            {**f, "id": "SR", "day": "2026-09-07", "type": "sale_return", "source": "S", "qty": 1},
            {**m, "id": "C1", "day": "2026-09-08", "type": "count", "qty": 3},
            {
                **m,
                "id": "C2",
                "day": "2026-09-08",
                "type": "count",
                "warehouse": "B",
                "qty": 3,
                "amount": 105,
            },
            {
                **p,
                "id": "PR",
                "day": "2026-09-09",
                "type": "purchase_return",
                "source": "P-IN",
                "qty": 1,
            },
        ],
    }
