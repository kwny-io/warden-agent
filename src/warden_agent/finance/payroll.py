"""按导入的计薪比例和加班单价试算工资，逐行核对已发金额。"""

from __future__ import annotations

from typing import Any

from warden_agent.finance.data import Books, money
from warden_agent.finance.tables import rounded


def payroll_report(books: Books, month: str) -> dict[str, Any]:
    details: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    gross_total = deducted_total = paid_total = compared_total = 0
    checked = missing = negative = 0
    for item in books.payroll:
        if month and item.month != month:
            continue
        base = rounded(item.base * item.paid_days, item.scheduled)
        overtime = rounded(item.overtime_rate * item.overtime_hours, 100)
        gross = base + overtime + item.bonus + item.allowance
        deducted = item.insurance + item.housing + item.tax + item.other
        net = gross - deducted
        gross_total += gross
        deducted_total += deducted
        origin = {"月份": item.month, "工号": item.employee, "工资表行": item.row}
        detail = {
            **origin,
            "计薪基本工资": money(base),
            "加班费": money(overtime),
            "奖金": money(item.bonus),
            "津贴": money(item.allowance),
            "应发": money(gross),
            "扣款": money(deducted),
            "试算实发": money(net),
            "已发": money(item.paid) if item.paid is not None else "未提供",
        }
        details.append(detail)
        if item.paid is None:
            missing += 1
        if net < 0:
            negative += 1
            issues.append({**origin, "问题": "扣款超过应发，暂停核对", "超出": money(-net)})
        elif item.paid is not None:
            checked += 1
            paid_total += item.paid
            compared_total += net
            delta = item.paid - net
            if delta:
                issues.append(
                    {
                        **origin,
                        "问题": "疑似多发" if delta > 0 else "疑似少发",
                        "差额": money(abs(delta)),
                        "试算实发": money(net),
                        "已发": money(item.paid),
                    }
                )
    summary: dict[str, Any] = {
        "计薪人次": len(details),
        "应发合计": money(gross_total),
        "扣款合计": money(deducted_total),
        "试算实发合计": "存在负实发，暂停汇总" if negative else money(gross_total - deducted_total),
        "已核对人次": checked,
        "未提供已发金额人次": missing,
        "负实发待复核人次": negative,
        "口径": "基本工资按计薪天数比例折算，加班时薪及各项扣款按表中值，未核定税费",
    }
    if checked:
        summary["已核对部分已发合计"] = money(paid_total)
        summary["已发减试算（已核对部分）"] = money(paid_total - compared_total)
    if not details:
        summary["状态"] = "本期无工资记录"
    return {"汇总": summary, "工资明细": details, "待复核": issues}
