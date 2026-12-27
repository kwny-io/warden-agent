"""对照业务明细和全量总账余额，发现手工重复、未计提或未核销的差异。"""

from calendar import monthrange
from collections import Counter
from typing import Any

from warden_agent.finance.asset_book import plan_assets
from warden_agent.finance.book_archive import latest
from warden_agent.finance.open_items import plan_trade
from warden_agent.finance.verified_history import History

type Data = dict[str, Any]


def reconcile(history: History, records: dict[int, Data], end: str, *, detail: bool) -> Data:
    day = f"{end}-{monthrange(int(end[:4]), int(end[5:]))[1]}"
    totals: Counter[str] = Counter()
    for group in history.values():
        for row in group:
            for line in row["lines"]:
                totals[line["account"]] += line["debit"] - line["credit"]
    results: list[Data] = []
    report: Data = {"截止日": day, "科目核对": results}

    def compare(name: str, amount: int, *, credit: bool = False) -> None:
        ledger = -totals[name] if credit else totals[name]
        results.append(
            {
                "科目": name,
                "方向": "贷" if credit else "借",
                "总账": ledger,
                "台账": amount,
                "差额": ledger - amount,
            }
        )

    if trade := latest(records, "trade"):
        items = plan_trade(trade["config"], day)
        compare("应收账款", items["summary"]["AR"]["outstanding"])
        compare("应付账款", items["summary"]["AP"]["outstanding"], credit=True)
        if "unapplied" in items["summary"]["AR"]:
            compare("预收账款", items["summary"]["AR"]["unapplied"], credit=True)
            compare("预付账款", items["summary"]["AP"]["unapplied"])
        report["往来归档至"] = trade["as_of"]
        report["账龄"] = items["aging"]
        if detail:
            report["往来单位"] = items["parties"]
            report["到期提醒"] = items["reminders"]
    if assets := latest(records, "asset"):
        plan = plan_assets(assets["config"], day)
        summary = plan["summary"]
        compare("固定资产", summary["cost"])
        compare("累计折旧", summary["depreciation"], credit=True)
        compare("固定资产减值准备", summary["impairment"], credit=True)
        if "payable" in summary:
            compare("应付设备款", summary["payable"], credit=True)
        report["资产归档至"] = assets["as_of"]
        report["盘点待复核数"] = summary["pending"]
        if detail:
            report["资产明细"] = plan["cards"]
    if cost := latest(records, "cost"):
        from warden_agent.finance.costing import plan_cost

        costs = plan_cost(cost["config"], day)
        balances = costs["summary"]
        compare("原材料", balances["raw_materials"])
        compare("库存商品", balances["finished_goods"])
        compare("生产成本", balances["wip"])
        for pool in costs["pools"]:
            compare("成本池-" + pool["pool"], pool["amount"])
        report["成本汇总"] = balances
        if detail:
            report["存货明细"] = costs["inventory"]
            report["在产明细"] = costs["wip"]
    if budget := latest(records, "budget"):
        from warden_agent.finance.budget import plan_budget

        budgets = plan_budget(budget["config"], day)
        report["预算汇总"] = budgets["summary"]
        if detail:
            report["预算执行"] = budgets["balances"]
    report["核对状态"] = (
        "无已启用台账" if not results else "有差异" if any(r["差额"] for r in results) else "一致"
    )
    return report
