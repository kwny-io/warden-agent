"""用计划中的发薪日选择当时的规则，用独立回单金额核验工资。"""

import sqlite3
from typing import Any

from warden_agent.finance.rule_engine import evaluate_rules, replay_rules
from warden_agent.finance.tables import Row

type Data = dict[str, Any]


def screen(
    db: sqlite3.Connection, book: str, batch: Data, receipt: Data, prior: list[Data]
) -> None:
    from warden_agent.finance.book_archive import archives

    plan = batch["payload"].get("薪资计划")
    if not plan:
        return
    if prior and not prior[-1]["待复核"]:
        # 已归档的完全相同回单按原版本处理，后续发布不改变既有结论。
        last = prior[-1]
        if all(last.get(k) == v for k, v in receipt.items()):
            receipt.update(last)
            return
    history = archives(db, book)
    seq = next((s for s in reversed(history) if history[s]["kind"] == "policy"), None)
    if seq is None:
        return
    policy = history[seq]["config"]
    day = plan["config"]["pay_day"]
    rows = []
    for item in receipt["对账明细"]:
        if item["月份"] != batch["month"] or None in (item["试算实发"], item["银行金额"]):
            continue
        row = Row(0, item)
        event = {
            "kind": "salary",
            "expected_fen": row.amount("试算实发", signed=True),
            "paid_fen": row.amount("银行金额", signed=True),
        }
        result = evaluate_rules(policy, event, as_of=day)
        rows.append({"工号": item["工号"], "event": event, "result": result})
        if result["action"] != "allow" and item["状态"] == "通过":
            item.update({"状态": "待复核", "问题": "工资回单触发账套规则"})
            receipt["待复核"].append(item)
            receipt["汇总"]["状态"] = "待复核"
    receipt["规则档案序号"] = seq
    receipt["规则检查"] = rows


def verify(db: sqlite3.Connection, book: str, checks: list[Data]) -> None:
    from warden_agent.finance.book_archive import archives

    if not any("规则档案序号" in r for r in checks):
        return
    history = archives(db, book)
    for receipt in checks:
        if "规则档案序号" not in receipt:
            continue
        stored = history.get(receipt["规则档案序号"])
        if not stored or stored["kind"] != "policy":
            raise ValueError("对账使用的规则档案缺失")
        for check in receipt["规则检查"]:
            result = check["result"]
            replay_rules(stored["config"], check["event"], as_of=result["as_of"], expected=result)
