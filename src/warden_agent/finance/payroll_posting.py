"""离线重放 payroll-v1，生成内部模拟凭证。权限、对账和记账由调用方处理。"""

from __future__ import annotations

from calendar import monthrange
from dataclasses import asdict
from typing import Any

from warden_agent.finance.data import Books, PayRow, load_books
from warden_agent.finance.journal_store import _hash, _kinds
from warden_agent.finance.payroll import payroll_report
from warden_agent.finance.tables import CsvUpload, Row, money

type Report = dict[str, Any]
_FIELDS = {"算法版本", "规则版本", "上限分", "来源行", "工资试算"}
_DEDUCTIONS = (
    ("代扣个税", "tax"),
    ("个人社保", "insurance"),
    ("个人公积金", "housing"),
    ("其他扣款", "other"),
)


def _validate(books: Books, month: str, version: int, limit: int | None) -> None:
    if not isinstance(month, str):
        raise ValueError("工资月份无效")
    Row(0, {"月份": month}).month()
    if type(version) is not int or not 0 <= version < 2**63:
        raise ValueError("工资规则版本无效")
    if (version == 0) != (limit is None) or (
        limit is not None and (type(limit) is not int or not 0 < limit < 2**63)
    ):
        raise ValueError("净薪上限与规则版本不符")
    if not isinstance(books, Books) or not books.payroll:
        raise ValueError("工资来源行不能为空")
    max_hours = monthrange(int(month[:4]), int(month[5:]))[1] * 24 * 100
    employees: set[str] = set()
    previous = 1
    for r in books.payroll:
        if not isinstance(r, PayRow) or type(r.row) is not int or r.row <= previous:
            raise ValueError("工资来源行号无效、重复或乱序")
        previous = r.row
        if r.month != month:
            raise ValueError("每个工资批次须包含且仅包含指定月的工资记录")
        if (
            not isinstance(r.employee, str)
            or not r.employee
            or r.employee != r.employee.strip()
            or not r.employee.isprintable()
            or r.employee in employees
        ):
            raise ValueError(f"工资来源第{r.row}行工号无效或重复")
        employees.add(r.employee)
        # 与原表输入一致，金额、天数、小时均按百分之一存储，整数部分至多 18 位。
        values = (
            r.base,
            r.scheduled,
            r.paid_days,
            r.overtime_hours,
            r.overtime_rate,
            r.bonus,
            r.allowance,
            r.insurance,
            r.housing,
            r.tax,
            r.other,
            0 if r.paid is None else r.paid,
        )
        if any(type(v) is not int or not 0 <= v < 10**20 for v in values):
            raise ValueError(f"工资来源第{r.row}行金额或数量无效")
        if not 0 < r.scheduled <= 3100 or r.paid_days > r.scheduled:
            raise ValueError(f"工资来源第{r.row}行计薪天数无效")
        if r.overtime_hours > max_hours or (r.overtime_hours and not r.overtime_rate):
            raise ValueError(f"工资来源第{r.row}行加班小时或时薪无效")


def _calculate(books: Books, month: str, version: int, limit: int | None) -> Report:
    _validate(books, month, version, limit)
    report = payroll_report(books, month)
    if limit is not None:
        for line in report["工资明细"]:
            if Row(0, line).amount("试算实发", signed=True) > limit:
                report["待复核"].append(
                    {
                        "工号": line["工号"],
                        "工资表行": line["工资表行"],
                        "问题": "试算实发超过账套上限",
                        "上限": money(limit),
                    }
                )
    return report


def build_snapshot(books: Books, month: str, version: int, limit: int | None) -> Report:
    """生成与已存 payroll-v1 批次相同结构的快照。"""
    report = _calculate(books, month, version, limit)
    return {
        "算法版本": "payroll-v1",
        "规则版本": version,
        "上限分": limit,
        "来源行": [asdict(r) for r in books.payroll],
        "工资试算": report,
    }


def _same(expected: Any, actual: Any) -> bool:
    # 常规字典相等会将 True、1 和 1.0 视为相同。
    if type(expected) is not type(actual):
        return False
    if isinstance(expected, dict):
        return expected.keys() == actual.keys() and all(
            _same(v, actual[k]) for k, v in expected.items()
        )
    if isinstance(expected, list):
        return len(expected) == len(actual) and all(
            _same(a, b) for a, b in zip(expected, actual, strict=True)
        )
    return bool(expected == actual)


def build_planned(config: Report, as_of: str, version: int, limit: int | None) -> Report:
    """以原始考勤和历史参数生成审批快照，同时用已有工资算法复算到分。"""
    from warden_agent.finance.salary_plan import plan_salary

    plan = plan_salary(config, as_of)
    with CsvUpload(plan["payroll_csv"].encode()) as stream:
        books = load_books(payroll=stream)
    data = build_snapshot(books, plan["month"], version, limit)
    summary = Row(0, data["工资试算"]["汇总"])
    totals = plan["totals"]
    if (summary.amount("应发合计"), summary.amount("试算实发合计", signed=True)) != (
        totals["gross"],
        totals["net"],
    ):
        raise ValueError("考勤结果与工资复算不符")
    pair = plan["posting_plan"]
    for name in ("accrual", "payment"):
        _kinds(pair[name]["lines"])
    if pair["accrual"]["day"][:7] != plan["month"] or pair["payment"]["day"] != plan["pay_day"]:
        raise ValueError("计提或发放日期无效")
    data["算法版本"] = "payroll-plan-v1"
    data["薪资计划"] = {"config": config, "as_of": as_of, "digest": _hash(plan), "posting": pair}
    return data


def replay_payroll(payload: Report, month: str) -> Report:
    """使用快照内的计薪行和历史规则重算，逐项核对后返回新报告。"""
    if isinstance(payload, dict) and payload.get("算法版本") == "payroll-plan-v1":
        try:
            plan = payload["薪资计划"]
            fresh = build_planned(
                plan["config"], plan["as_of"], payload["规则版本"], payload["上限分"]
            )
            if plan["config"]["month"] != month or not _same(fresh, payload):
                raise ValueError("薪资计划与审批快照不一致")
        except (KeyError, TypeError) as exc:
            raise ValueError("薪资计划快照无效") from exc
        return dict(fresh["工资试算"])
    if not isinstance(payload, dict) or payload.keys() != _FIELDS:
        raise ValueError("工资快照字段不完整或包含未知字段")
    if payload["算法版本"] != "payroll-v1":
        raise ValueError("未知工资算法版本")
    rows = payload["来源行"]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("工资来源行格式无效")
    try:
        items = tuple(PayRow(**row) for row in rows)
    except TypeError as exc:
        raise ValueError("工资来源行字段缺失或包含未知字段") from exc
    books = Books((), False, (), (), "银行存款", (), {}, payroll=items)
    report = _calculate(books, month, payload["规则版本"], payload["上限分"])
    if not _same(report, payload["工资试算"]):
        raise ValueError("工资重放结果与原始工资试算不一致")
    return report


def _line(account: str, kind: str, *, debit: int = 0, credit: int = 0) -> Report:
    return {"account": account, "kind": kind, "debit": debit, "credit": credit}


def payroll_vouchers(payload: Report, month: str) -> list[list[Report]]:
    """生成计提和发放两张汇总凭证模板，不含员工信息，不执行付款或入账。"""
    report = replay_payroll(payload, month)
    if report["待复核"]:
        raise ValueError("工资存在待复核事项，不能生成凭证")
    summary = Row(0, report["汇总"])
    net = summary.amount("试算实发合计", signed=True)
    if net <= 0:
        raise ValueError("工资净额必须为正数")
    gross = summary.amount("应发合计")
    accrual = [
        _line("工资费用", "费用", debit=gross),
        _line("应付职工薪酬", "负债", credit=gross),
    ]
    payment = [
        _line("应付职工薪酬", "负债", debit=gross),
        _line("银行存款", "资产", credit=net),
    ]
    for name, field in _DEDUCTIONS:
        amount = sum(r[field] for r in payload["来源行"])
        if amount:
            payment.append(_line(name, "负债", credit=amount))
    if sum(line["credit"] for line in payment) != gross:
        raise ValueError("工资发放凭证借贷不平")
    if "薪资计划" in payload:
        posting = payload["薪资计划"]["posting"]
        lines = posting["payment"]["lines"]
        if sum(x["credit"] - x["debit"] for x in lines if x["account"] == "银行存款") != net:
            raise ValueError("发放凭证与实发金额不一致")
        return [posting["accrual"]["lines"], lines]
    return [accrual, payment]
