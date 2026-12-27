"""F902 单账套预算试算。不做授权、入账或支付，不相信外部传入的审批结果。

每个事件含 id、day、type、department、account、period、amount_fen。按日期、
同日 set → adjust → reserve → release → execute、同类编号升序重放。
set 设定初始额度（可为零），adjust 将可用额度调到已设定的 to_period。
reserve 的 id 即占用编号。release 必须引用 reservation_id，execute 可引用
该编号核销部分或全部占用。执行按 voucher 和科目绑定凭证借方发生额。
调用方负责核对真实凭证、保存不可变历史及独立复核。所有金额均为整数分。
"""

from dataclasses import dataclass
from typing import Any

from warden_agent.finance.journal_store import _date, _text

type Row = dict[str, Any]
type Key = tuple[str, str, str]

_BASE = {"id", "day", "type", "department", "account", "period", "amount_fen"}
_EXTRA = {
    "set": set[str](),
    "adjust": {"to_period"},
    "reserve": set[str](),
    "release": {"reservation_id"},
    "execute": {"voucher"},
}
_ORDER = {name: rank for rank, name in enumerate(_EXTRA)}


def _validate(row: Row) -> None:
    action = row.get("type")
    if not isinstance(action, str) or action not in _EXTRA:
        raise ValueError("预算事件类型无效")
    fields = _BASE | _EXTRA[action]
    if action == "execute" and "reservation_id" in row:
        fields.add("reservation_id")
    if row.keys() != fields:
        raise ValueError("预算事件字段不完整或含未知字段，禁止传入审批结果")
    _text(row["department"], "部门")
    _text(row["account"], "预算科目")
    _date(row["period"], monthly=True)
    amount = row["amount_fen"]
    if type(amount) is not int or not 0 <= amount < 2**63 or (action != "set" and not amount):
        raise ValueError("金额须为正的 64 位整数分，仅初始预算允许为零")
    if "reservation_id" in row:
        _text(row["reservation_id"], "占用编号")
    if action == "adjust":
        _date(row["to_period"], monthly=True)
        if row["to_period"] == row["period"]:
            raise ValueError("调出与调入期间不得相同")
    if action == "execute":
        _text(row["voucher"], "执行凭证")
        month, _, number = row["voucher"].partition("/")
        _text(number, "凭证号")
        if month != row["period"] or month != row["day"][:7]:
            raise ValueError("执行日期、凭证月份和预算期间必须一致")


def _events(config: Row, as_of: str) -> list[Row]:
    _date(as_of)
    if (
        not isinstance(config, dict)
        or config.keys() != {"events"}
        or not isinstance(config["events"], list)
    ):
        raise ValueError("预算配置必须且只能包含 events 列表")
    ids: set[str] = set()
    visible: list[Row] = []
    for row in config["events"]:
        if not isinstance(row, dict):
            raise ValueError("预算事件必须为对象")
        _date(row.get("day", ""))
        _text(row.get("id", ""), "事件编号")
        if row["id"] in ids:
            raise ValueError("预算事件编号重复")
        ids.add(row["id"])
        _validate(row)
        if row["day"] <= as_of:
            visible.append(row)
    return sorted(visible, key=lambda r: (r["day"], _ORDER[r["type"]], r["id"]))


def _dimensions(key: Key) -> Row:
    department, account, period = key
    return {"department": department, "account": account, "period": period}


@dataclass(slots=True)
class _Budget:
    initial: int
    incoming: int = 0
    outgoing: int = 0
    reserved: int = 0
    executed: int = 0

    def amounts(self) -> dict[str, int]:
        limit = self.initial + self.incoming - self.outgoing
        used = self.reserved + self.executed
        if max(limit, used) >= 2**63:
            raise ValueError("单项预算或已用额度超出 64 位整数分范围")
        return {
            "budget_fen": limit,
            "reserved_fen": self.reserved,
            "executed_fen": self.executed,
            "spent_fen": used,
            "available_fen": limit - used,
            "variance_fen": limit - self.executed,
            "over_fen": max(0, used - limit),
        }


@dataclass(slots=True)
class _Reservation:
    key: Key
    day: str
    amount: int
    released: int = 0
    executed: int = 0

    @property
    def remaining(self) -> int:
        return self.amount - self.released - self.executed


def _consume(row: Row, key: Key, holds: dict[str, _Reservation]) -> int:
    hold = holds.get(row["reservation_id"])
    if hold is None or hold.key != key:
        raise ValueError("占用不存在或部门、科目、期间不一致")
    amount = row["amount_fen"]
    if amount > hold.remaining:
        raise ValueError("释放或核销金额超过剩余占用")
    if row["type"] == "release":
        hold.released += amount
    else:
        hold.executed += amount
    return hold.remaining


def plan_budget(config: dict[str, Any], as_of: str) -> dict[str, Any]:
    """逐笔试算至基准日。spent_fen 为执行加剩余占用，variance_fen 为预算减执行。

    超额占用或超额执行都输出审批事件，后续释放不删除历史触发记录。
    同张凭证可有多个支出科目，每个科目的借方合计在全账套只能绑定一次。
    """
    budgets: dict[Key, _Budget] = {}
    holds: dict[str, _Reservation] = {}
    bound: set[tuple[str, str]] = set()
    approvals: list[Row] = []
    trace: list[Row] = []
    for event in _events(config, as_of):
        key = (event["department"], event["account"], event["period"])
        action, amount, code = event["type"], event["amount_fen"], event["id"]
        record: Row = {k: event[k] for k in sorted(event)}
        if action == "set":
            if key in budgets:
                raise ValueError("同部门、科目和期间不得重复设定预算")
            budgets[key] = _Budget(amount)
        if key not in budgets:
            raise ValueError("事件对应的部门、科目和期间尚未设定预算")
        bucket = budgets[key]
        record["before"] = None if action == "set" else bucket.amounts()

        if action == "adjust":
            target = budgets.get((key[0], key[1], event["to_period"]))
            if target is None:
                raise ValueError("调入期间尚未设定同部门同科目的预算")
            if amount > bucket.amounts()["available_fen"]:
                raise ValueError("跨期调出金额超过可用预算")
            record["target_before"] = target.amounts()
            bucket.outgoing += amount
            target.incoming += amount
            record["target_after"] = target.amounts()
        elif action == "reserve":
            holds[code] = _Reservation(key, event["day"], amount)
            bucket.reserved += amount
            record["remaining_fen"] = amount
        elif action in ("release", "execute"):
            if "reservation_id" in event:
                record["remaining_fen"] = _consume(event, key, holds)
                bucket.reserved -= amount
            if action == "execute":
                source = (event["voucher"], key[1])
                if source in bound:
                    raise ValueError("同一凭证的该支出科目已被执行事件使用")
                bound.add(source)
                bucket.executed += amount

        after = bucket.amounts()
        record["after"] = after
        record["needs_approval"] = action in ("reserve", "execute") and after["over_fen"] > 0
        if record["needs_approval"]:
            approvals.append({"kind": "budget", **{k: event[k] for k in sorted(event)}, **after})
        trace.append(record)

    balances = [
        {
            **_dimensions(k),
            "initial_fen": b.initial,
            "in_fen": b.incoming,
            "out_fen": b.outgoing,
            **b.amounts(),
        }
        for k, b in sorted(budgets.items())
    ]
    reservations = [
        {
            **_dimensions(r.key),
            "id": code,
            "day": r.day,
            "amount_fen": r.amount,
            "released_fen": r.released,
            "executed_fen": r.executed,
            "remaining_fen": r.remaining,
        }
        for code, r in sorted(holds.items())
    ]
    totals = {name: sum(b[name] for b in balances) for name in _Budget(0).amounts()}
    return {
        "summary": {
            "as_of": as_of,
            "event_count": len(trace),
            "approval_count": len(approvals),
            "over_count": sum(b["over_fen"] > 0 for b in balances),
            **totals,
        },
        "balances": balances,
        "reservations": reservations,
        "trace": trace,
        "approvals": approvals,
        "entries": [],
    }
