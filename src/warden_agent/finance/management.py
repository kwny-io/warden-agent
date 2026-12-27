"""将成本、预算和结转计划绑定到账套凭证。计划输入不接受用户自报审批。"""

from typing import Any

from warden_agent.finance.journal_store import _hash
from warden_agent.finance.verified_history import History

type Data = dict[str, Any]


def verify_executions(history: History, events: list[Data]) -> list[Data]:
    index = {month + "/" + row["number"]: row for month, rows in history.items() for row in rows}
    reversed_ids = {
        row["source"].split(":")[-1]
        for row in index.values()
        if row["source"].startswith("adjust:reverse:")
    }
    refs = []
    for e in events:
        if e["type"] != "execute":
            continue
        voucher = index.get(e["voucher"])
        if (
            not voucher
            or voucher["day"] > e["day"]
            or voucher["day"][:7] != e["period"]
            or str(voucher["id"]) in reversed_ids
            or voucher["source"].startswith("adjust:")
        ):
            raise ValueError("预算执行缺少同一期间、当日或之前的有效凭证")
        actual = sum(
            line["debit"] - line["credit"]
            for line in voucher["lines"]
            if line["account"] == e["account"] and line["kind"] in {"费用", "成本", "资产"}
        )
        if actual != e["amount_fen"]:
            raise ValueError("预算执行金额与原凭证科目借方净额不一致")
        refs.append({"id": e["id"], "voucher_id": voucher["id"], "digest": voucher["digest"]})
    return refs


def management_plan(kind: str, config: Data, day: str, history: History) -> Data:
    if kind == "adjust":
        from warden_agent.finance.ledger_extensions import correction_plan

        return correction_plan(history, config, day)
    if kind == "cost":
        from warden_agent.finance.costing import plan_cost

        result = plan_cost(config, day)
    elif kind == "budget":
        from warden_agent.finance.budget import plan_budget

        result = plan_budget(config, day)
    else:
        raise ValueError("未知管理会计业务")
    if not config["events"] or any(row["day"] > day for row in config["events"]):
        raise ValueError("请提供非空、截至当日的业务清单")
    if kind == "budget":
        result["entries"] = []
        result["voucher_evidence"] = verify_executions(history, config["events"])
    return result


def snapshot_history(history: History, maximum: int) -> History:
    return {
        key: rows
        for key, group in history.items()
        if (rows := [r for r in group if r["id"] <= maximum])
    }


def additions(kind: str, previous: Data | None, config: Data, locked: str) -> list[Data]:
    prior = previous["config"]["events"] if previous else []
    items = config["events"]
    if _hash(items[: len(prior)]) != _hash(prior):
        raise ValueError("已归档事件必须保留原始顺序和内容")
    added = list(items[len(prior) :])
    for item in added:
        periods = [item["day"][:7]]
        if kind == "budget":
            periods.append(item["period"])
            if "to_period" in item:
                periods.append(item["to_period"])
        if min(periods) <= locked:
            raise ValueError("不能改动已锁定期间的业务")
    return added


def needs_review(
    kind: str, previous: Data | None, config: Data, plan: Data, changes: list[Data]
) -> bool:
    if kind == "adjust":
        return True
    if kind == "budget":
        overs = {e["id"] for e in plan["approvals"]}
        return any(e["type"] in {"set", "adjust"} or e["id"] in overs for e in changes)
    if kind not in {"asset", "trade"}:
        return False
    prior = previous["config"] if previous else {}
    for key, group in config.items():
        seen = {item["id"] for item in prior.get(key, [])}
        for item in group:
            if item["id"] not in seen and (
                key in {"returns", "writeoffs"}
                or item.get("origin") == "surplus"
                or item.get("type") in {"estimate", "shortage"}
            ):
                return True
    return False
