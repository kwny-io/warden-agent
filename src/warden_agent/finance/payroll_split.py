"""已复算的分账工资按所属月、工号、账户别名逐笔比对，汇总仍按人交给规则引擎。"""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import TYPE_CHECKING, Any

from warden_agent.finance.salary_plan import _shares
from warden_agent.finance.tables import money

if TYPE_CHECKING:
    from warden_agent.finance.payroll_bank import _Key, _Receipt

type Data = dict[str, Any]


def _accounts(
    planned: dict[str, int], rows: list[_Receipt], references: Counter[str]
) -> tuple[list[Data], list[str]]:
    actual: dict[str, list[_Receipt]] = defaultdict(list)
    for receipt in rows:
        actual[receipt.account].append(receipt)
    details = []
    issues = []
    for account in dict.fromkeys([*planned, *actual]):
        expected = planned.get(account)
        entries = actual.get(account, [])
        paid = sum(r.amount for r in entries)
        reasons = []
        if not account:
            reasons.append("缺少账户别名")
        elif expected is None:
            reasons.append("计划外账户")
        elif not entries and expected:
            reasons.append("漏付，缺少银行回单")
        elif paid != expected:
            reasons.append("疑似多发" if paid > expected else "疑似少发")
        if len(entries) > 1:
            reasons.append("同账户多笔回单")
        if any(not r.reference for r in entries):
            reasons.append("缺少流水号")
        if any(references[r.reference] > 1 for r in entries):
            reasons.append("重复流水号")
        item: Data = {
            "账户别名": account,
            "计划金额": None if expected is None else money(expected),
            "银行金额": money(paid) if entries else None,
            "差额": None if expected is None else money(paid - expected),
            "回单行": [r.row for r in entries],
            "状态": "待复核" if reasons else "通过",
        }
        if reasons:
            item["问题"] = "、".join(reasons)
            issues.extend(reasons)
        details.append(item)
    return details, issues


def reconcile_split(
    config: Data,
    wages: dict[_Key, tuple[int, int]],
    bank: dict[_Key, list[_Receipt]],
    references: Counter[str],
) -> Data:
    """仅供已验证薪资计划快照调用。不在这里登记流水号，交由账套事务统一处理。"""
    month = config["month"]
    weights = {e["id"]: e.get("payouts", {e["id"]: 10000}) for e in config["employees"]}
    if not wages or wages.keys() != {(month, employee) for employee in weights}:
        raise ValueError("分账计划与工资人员不一致")
    details = []
    issues = []
    wage_total = bank_total = transactions = 0
    for key in dict.fromkeys([*wages, *bank]):
        period, employee = key
        line, net = wages.get(key, (None, None))
        plan = {} if net is None else _shares(net, weights[employee])
        if net is not None and (net <= 0 or sum(plan.values()) != net):
            raise ValueError("分账计划与实发工资不一致")
        entries = bank.get(key, [])
        paid = sum(r.amount for r in entries)
        accounts, reasons = _accounts(plan, entries, references)
        if period != month:
            reasons.append("跨月记录，不计入本期")
        else:
            wage_total += net or 0
            bank_total += paid
            transactions += len(entries)
        if not employee:
            reasons.append("缺少工号")
        elif net is None:
            reasons.append("工资表无此工号")
        elif paid != net:
            reasons.append("个人合计多发" if paid > net else "个人合计少发")
        detail: Data = {
            "月份": period,
            "工号": employee,
            "工资表行": line,
            "试算实发": money(net) if net is not None else None,
            "银行金额": money(paid) if entries else None,
            "差额": money(paid - net) if net is not None else None,
            "回单明细": [
                {
                    "回单行": r.row,
                    "流水号": r.reference,
                    "账户别名": r.account,
                    "金额": money(r.amount),
                }
                for r in entries
            ],
            "分账明细": accounts,
            "状态": "待复核" if reasons else "通过",
        }
        if reasons:
            detail["问题"] = "、".join(dict.fromkeys(reasons))
            issues.append(detail)
        details.append(detail)
    return {
        "分账版本": "payouts-v1",
        "流水号": list(references),
        "对账明细": details,
        "待复核": issues,
        "汇总": {
            "月份": month,
            "状态": "待复核" if issues else "通过",
            "计薪人次": len(wages),
            "银行笔数": transactions,
            "试算实发合计": money(wage_total),
            "银行合计": money(bank_total),
            "银行减试算": money(bank_total - wage_total),
            "口径": "按已审批工资所属月及工号核对账户别名，每个正额分账仅允许一笔回单。",
        },
    }
