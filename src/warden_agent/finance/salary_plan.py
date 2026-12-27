"""离线工资计划。所有费率、边际档位和期初累计数由用户提供，输出仅作复核。

金额单位为分，天数和小时为百分之一，bp 为万分之一。缴费比例数组顺序为个人、
单位。tax_deduction 是本期另行核定的扣除，不含本期个人社保和公积金。
prior_deductions 是发薪年度此前全部扣除，prior_tax 是该年度此前已扣税额。
版本生效区间按发薪日判断，as_of 用于标明试算时点。不会主动付款、报税或入账。
"""

from __future__ import annotations

import csv
import hashlib
import json
from calendar import monthrange
from io import StringIO
from typing import Any

from warden_agent.finance.data import load_books
from warden_agent.finance.payroll_posting import build_snapshot, payroll_vouchers
from warden_agent.finance.tables import SCHEMAS, CsvUpload, Row, money, rounded

type Data = dict[str, Any]

_ALGORITHM = "salary-plan-v1"
_BP = 10_000
_MAX = 2**63 - 1
_ITEMS = ("pension", "medical", "unemployment", "injury", "maternity", "housing")
_FIELDS = (
    "id base scheduled paid overtime bonus allowance other social_base housing_base "
    "tax_deduction prior_income prior_deductions prior_tax allocations"
)
_DEDUCTIONS = ("employee_social", "employee_housing", "tax", "other")
_EMPLOYER = ("employer_social", "employer_housing")
_TOTALS = (
    "base_pay",
    "overtime_pay",
    "bonus",
    "allowance",
    "gross",
    *_DEDUCTIONS,
    "deducted",
    "net",
    *_EMPLOYER,
    "employer_cost",
)


def _fields(data: Data, required: str, optional: str = "") -> None:
    if not isinstance(data, dict):
        raise ValueError("工资配置须为对象")
    if missing := set(required.split()) - data.keys():
        raise ValueError("工资配置缺少字段 " + ", ".join(sorted(missing)))
    if data.keys() - set(required.split()) - set(optional.split()):
        raise ValueError("工资配置含未知字段")


def _text(value: str, label: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or not value.isprintable()
        or len(value) > 128
    ):
        raise ValueError(f"{label}必须是有效文本")
    return value


def _amount(value: int, label: str, low: int = 0, high: int = _MAX) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label}须为 {low} 至 {high} 的整数")
    return value


def _day(value: str) -> str:
    return Row(0, {"日期": _text(value, "日期")}).day()


def _canonical(data: Data) -> bytes:
    return json.dumps(
        data, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def _rates(config: Data) -> None:
    rates = config["contributions"]
    _fields(rates, " ".join(_ITEMS))
    for kind in _ITEMS:
        pair = rates[kind]
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError(f"{kind} 需要个人及单位两个缴费比例")
        for bp in pair:
            _amount(bp, kind, high=_BP)
    brackets = config["tax_brackets"]
    if not isinstance(brackets, list) or not brackets:
        raise ValueError("须提供累计税率档位")
    bottom = rate = 0
    for i, bracket in enumerate(brackets):
        _fields(bracket, "up_to rate_bp")
        rate = _amount(bracket["rate_bp"], "递增边际税率", rate, _BP)
        if i == len(brackets) - 1:
            if bracket["up_to"] is not None:
                raise ValueError("最后一档上限必须为 null")
        else:
            bottom = _amount(bracket["up_to"], "递增税档上限", bottom + 1)


def _shares(total: int, weights: dict[str, int]) -> dict[str, int]:
    """先取整数分，再按余数从大到小分配尾差，余数相同按别名排序。"""
    if not isinstance(weights, dict) or not weights:
        raise ValueError("分账比例不可为空")
    for key, value in weights.items():
        _text(key, "分账别名")
        _amount(value, "分账比例", 1, _BP)
    if sum(weights.values()) != _BP:
        raise ValueError("分账比例合计应为 10000")
    pairs = {key: divmod(total * weights[key], _BP) for key in sorted(weights)}
    shares = {key: pair[0] for key, pair in pairs.items()}
    left = total - sum(shares.values())
    for key in sorted(pairs, key=lambda k: (-pairs[k][1], k))[:left]:
        shares[key] += 1
    return shares


def _overtime(items: list[Data], max_hours: int) -> Data:
    """按工时加权倍率时薪，先将折算时薪取整到分，再按原工资表算法计费。"""
    if not isinstance(items, list):
        raise ValueError("加班明细须为列表")
    hours = numerator = 0
    segments = []
    for item in items:
        _fields(item, "hours rate multiplier_bp")
        duration = _amount(item["hours"], "加班时数", 1, max_hours)
        hours = _amount(hours + duration, "累计加班时数", 1, max_hours)
        weighted = (
            duration
            * _amount(item["rate"], "加班基础时薪", 1)
            * _amount(item["multiplier_bp"], "加班倍率", 1)
        )
        segments.append({**item, "weighted": weighted})
        numerator += weighted
    unit = _amount(rounded(numerator, hours * _BP), "折算加班时薪", 1) if hours else 0
    return {
        "overtime_hours": hours,
        "overtime_rate": unit,
        "overtime_pay": rounded(unit * hours, 100),
        "overtime_segments": segments,
    }


def _benefits(e: Data, rates: Data) -> Data:
    contributions: dict[str, Data] = {}
    result: Data = {"contributions": contributions, "employee_social": 0, "employer_social": 0}
    for kind in _ITEMS:
        base = e["housing_base" if kind == "housing" else "social_base"]
        row = {"base": base}
        for party, bp in zip(("employee", "employer"), rates[kind], strict=True):
            row[party + "_bp"] = bp
            amount = rounded(base * bp, _BP)
            row[party] = amount
            if kind == "housing":
                result[party + "_housing"] = amount
            else:
                result[party + "_social"] += amount
        contributions[kind] = row
    return result


def _tax(e: Data, row: Data, brackets: list[Data], year: int) -> Data:
    if "prior_year" in e and _amount(e["prior_year"], "累计年度", 1, 9999) != year:
        raise ValueError("累计数应属于发薪年度")
    current = row["employee_social"] + row["employee_housing"] + e["tax_deduction"]
    income = _amount(e["prior_income"] + row["gross"], "累计收入")
    deductions = _amount(e["prior_deductions"] + current, "累计扣除")
    taxable = max(0, income - deductions)
    lower = numerator = assessed = 0
    bands = []
    for bracket in brackets:
        if taxable <= lower:
            break
        upper = min(bracket["up_to"] or taxable, taxable)
        numerator += (upper - lower) * bracket["rate_bp"]
        subtotal = rounded(numerator, _BP)
        bands.append(
            {
                "from": lower,
                "to": upper,
                "rate_bp": bracket["rate_bp"],
                "taxable": upper - lower,
                "tax": subtotal - assessed,
            }
        )
        lower, assessed = upper, subtotal
    withheld = max(0, assessed - e["prior_tax"])
    return {
        "id": e["id"],
        "year": year,
        "current_income": row["gross"],
        "current_deductions": current,
        "annual_income": income,
        "annual_deductions": deductions,
        "taxable": taxable,
        "bands": bands,
        "assessed": assessed,
        "prior_tax": e["prior_tax"],
        "tax": withheld,
        "credit_pending_review": max(0, e["prior_tax"] - assessed),
        "next_cumulative": {
            "prior_income": income,
            "prior_deductions": deductions,
            "prior_tax": e["prior_tax"] + withheld,
            "prior_year": year,
        },
    }


def _employee(e: Data, config: Data, days: int) -> Data:
    _fields(e, _FIELDS, "prior_year payouts")
    ident = _text(e["id"], "工号")
    if ident[0] in "=+-@":
        raise ValueError("工号不能以公式符号开头")
    scheduled = _amount(e["scheduled"], "应计薪天数", 1, days * 100)
    paid = _amount(e["paid"], "实际计薪天数", 0, scheduled)
    for field in (
        "base",
        "bonus",
        "allowance",
        "other",
        "social_base",
        "housing_base",
        "tax_deduction",
        "prior_income",
        "prior_deductions",
        "prior_tax",
    ):
        _amount(e[field], field)
    row: Data = {
        key: e[key] for key in ("id", "scheduled", "paid", "base", "bonus", "allowance", "other")
    }
    row["base_pay"] = rounded(e["base"] * paid, scheduled)
    row.update(_overtime(e["overtime"], days * 2400))
    row["gross"] = _amount(
        row["base_pay"] + row["overtime_pay"] + e["bonus"] + e["allowance"], "应发"
    )
    row.update(_benefits(e, config["contributions"]))
    tax = _tax(e, row, config["tax_brackets"], int(config["pay_day"][:4]))
    row.update(tax=tax["tax"], tax_detail=tax)
    row["deducted"] = sum(row[k] for k in _DEDUCTIONS)
    row["net"] = _amount(row["gross"] - row["deducted"], "实发", 1)
    row["employer_cost"] = _amount(row["gross"] + sum(row[k] for k in _EMPLOYER), "单位成本")
    row["payouts"] = _shares(row["net"], e.get("payouts", {ident: _BP}))
    row["allocations"] = _shares(row["employer_cost"], e["allocations"])
    return row


def _csv(month: str, employees: list[Data]) -> str:
    out = StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(SCHEMAS["payroll"][1].split())
    keys = (
        "base",
        "scheduled",
        "paid",
        "overtime_hours",
        "overtime_rate",
        "bonus",
        "allowance",
        "employee_social",
        "employee_housing",
        "tax",
        "other",
    )
    for employee in employees:
        writer.writerow([month, employee["id"], *(money(employee[key]) for key in keys)])
    return out.getvalue()


def _posting(
    month: str, days: int, pay_day: str, csv_text: str, rows: list[Data], totals: Data
) -> Data:
    """用正式工资解析逻辑重算输出，复核到个人后再列出跨期分录草案。"""
    with CsvUpload(csv_text.encode()) as source:
        payload = build_snapshot(load_books(payroll=source), month, 0, None)
    details = payload["工资试算"]["工资明细"]
    for calc, stored in zip(rows, details, strict=True):
        if (
            calc["id"] != stored["工号"]
            or money(calc["net"]) != stored["试算实发"]
            or money(calc["gross"]) != stored["应发"]
        ):
            raise ValueError("工资计划与标准工资表重算不一致")
    accrual, payment = payroll_vouchers(payload, month)
    for key, label in (("employer_social", "单位社保"), ("employer_housing", "单位公积金")):
        if amount := totals[key]:
            accrual.extend(
                [
                    {"account": label + "费用", "kind": "费用", "debit": amount, "credit": 0},
                    {"account": "应付" + label, "kind": "负债", "debit": 0, "credit": amount},
                ]
            )
    return {
        "cross_month": pay_day[:7] != month,
        "accrual": {"day": min(pay_day, f"{month}-{days:02d}"), "lines": accrual},
        "payment": {"day": pay_day, "lines": payment},
    }


def plan_salary(config: Data, as_of: str) -> Data:
    """按传入的单月规则试算，生成可导入的工资表和待人工核对的申报底表。"""
    _fields(
        config,
        "version month pay_day contributions tax_brackets employees",
        "effective_from effective_to",
    )
    _day(as_of)
    version = _text(config["version"], "工资规则版本")
    month = Row(0, {"月份": _text(config["month"], "工资月份")}).month()
    pay_day = _day(config["pay_day"])
    if pay_day[:7] < month:
        raise ValueError("发薪日不能早于工资所属月")
    start = _day(config.get("effective_from", "0001-01-01"))
    end = _day(config.get("effective_to", "9999-12-31"))
    if not start <= pay_day <= end:
        raise ValueError("发薪日不在规则生效区间")
    _rates(config)
    if not isinstance(config["employees"], list) or not config["employees"]:
        raise ValueError("工资计划需要至少一名员工")
    days = monthrange(int(month[:4]), int(month[5:]))[1]
    employees = []
    ids: set[str] = set()
    for index, employee in enumerate(config["employees"], 1):
        try:
            row = _employee(employee, config, days)
            if row["id"] in ids:
                raise ValueError("工号重复")
            ids.add(row["id"])
            employees.append(row)
        except ValueError as exc:
            raise ValueError(f"第 {index} 名员工 {exc}") from exc
    totals = {k: _amount(sum(r[k] for r in employees), k) for k in _TOTALS}
    totals["headcount"] = len(employees)
    tax_rows = [r["tax_detail"] for r in employees]
    declaration = {
        "period": pay_day[:7],
        "planned": as_of < pay_day,
        "requires_review": True,
        "people": tax_rows,
        "tax": totals["tax"],
        "income": totals["gross"],
        "credit_pending_review": sum(r["credit_pending_review"] for r in tax_rows),
    }
    text = _csv(month, employees)
    result = {
        "algorithm": _ALGORITHM,
        "version": version,
        "as_of": as_of,
        "month": month,
        "pay_day": pay_day,
        "source": json.loads(_canonical(config)),
        "employees": employees,
        "totals": totals,
        "payroll_csv": text,
        "declaration": declaration,
        "posting_plan": _posting(month, days, pay_day, text, employees, totals),
    }
    return {**result, "digest": hashlib.sha256(_canonical(result)).hexdigest()}


def replay_salary(plan: Data) -> Data:
    """使用留存的参数重算，拒绝算法漂移、字段缺失或任何明细差异。"""
    if (
        not isinstance(plan, dict)
        or plan.get("algorithm") != _ALGORITHM
        or "source" not in plan
        or "as_of" not in plan
    ):
        raise ValueError("工资计划版本或快照无效")
    result = plan_salary(plan["source"], plan["as_of"])
    if _canonical(result) != _canonical(plan):
        raise ValueError("工资计划重算结果不一致")
    return result
