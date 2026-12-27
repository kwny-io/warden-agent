"""本地工资与独立银行回单逐人核对。只读，不使用工资表自报的已发金额。"""

from __future__ import annotations

import csv
from collections import Counter, defaultdict
from dataclasses import dataclass
from typing import Any

from warden_agent.finance.tables import CsvSource, Row, money, open_csv

_COLUMNS = {"月份", "工号", "流水号", "金额"}
type _Key = tuple[str, str]  # 工资月份、工号，编号保留前导零。


@dataclass(frozen=True)
class _Receipt:
    row: int
    reference: str
    amount: int
    account: str = ""


def _read_receipts(
    path: CsvSource, *, split: bool = False
) -> tuple[dict[_Key, list[_Receipt]], Counter[str]]:
    groups: dict[_Key, list[_Receipt]] = defaultdict(list)
    references: Counter[str] = Counter()
    with open_csv(path) as file:
        reader = csv.reader(file, strict=True)
        try:
            header = [field.strip() for field in next(reader, [])]
            columns = _COLUMNS | {"账户别名"} if split else _COLUMNS
            if len(header) != len(columns) or set(header) != columns:
                if split:
                    raise ValueError(
                        "计划分账表头须包含且仅包含月份、工号、账户别名、流水号、金额各一列"
                    )
                raise ValueError("表头须包含且仅包含月份、工号、流水号、金额各一列")
            for fields in reader:
                if not fields:
                    continue
                if len(fields) != len(header):
                    raise ValueError("列数与表头不一致")
                if any(not value.isprintable() for value in fields):
                    raise ValueError("字段不能含控制字符或换行")
                row = Row(reader.line_num, dict(zip(header, map(str.strip, fields), strict=True)))
                key = row.month(), row.get("工号")
                ref = row.get("流水号")
                groups[key].append(
                    _Receipt(row.number, ref, row.nonzero("金额"), row.get("账户别名"))
                )
                if ref:
                    references[ref] += 1
        except UnicodeDecodeError as exc:
            raise ValueError(f"{path.name} 银行回单须用 UTF-8 编码") from exc
        except csv.Error as exc:
            raise ValueError(f"{path.name} 第{reader.line_num}行 CSV 格式错误") from exc
        except ValueError as exc:
            raise ValueError(f"{path.name} 第{reader.line_num}行 {exc}") from exc
    return groups, references


def _read_wages(report: dict[str, Any]) -> dict[_Key, tuple[int, int]]:
    if not isinstance(report, dict) or not isinstance(report.get("工资明细"), list):
        raise ValueError("工资报告缺少有效的工资明细列表")
    wages: dict[_Key, tuple[int, int]] = {}
    seen: set[int] = set()
    for index, item in enumerate(report["工资明细"], 1):
        if not isinstance(item, dict):
            raise ValueError(f"工资明细第{index}条格式错误")
        number = item.get("工资表行")
        if type(number) is not int or number < 2 or number in seen:
            raise ValueError(f"工资明细第{index}条工资表行无效或重复")
        seen.add(number)
        for field in ("月份", "工号", "试算实发"):
            value = item.get(field)
            if not isinstance(value, str) or not value.isprintable() or not value.strip():
                raise ValueError(f"工资表第{number}行{field}无效")
        row = Row(number, item)
        try:
            key = row.month(), row.require("工号").strip()
            if key in wages:
                raise ValueError("同月工号重复")
            wages[key] = (number, row.amount("试算实发", signed=True))
        except ValueError as exc:
            raise ValueError(f"工资表第{number}行 {exc}") from exc
    return wages


def reconcile_batch(
    payload: dict[str, Any],
    month: str,
    receipt_path: CsvSource,
    checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """仅按已审批快照里的分账计划选择五列入口，回单不得自报分账授权。"""
    from warden_agent.finance.payroll_posting import replay_payroll
    from warden_agent.finance.payroll_split import reconcile_split

    if payload.get("算法版本") == "payroll-v1" and "薪资计划" not in payload:
        return reconcile_payroll(payload["工资试算"], month, receipt_path)
    report = replay_payroll(payload, month)
    config = payload["薪资计划"]["config"]
    if not any("payouts" in e for e in config["employees"]):
        return reconcile_payroll(report, month, receipt_path)
    if checks and not checks[-1]["待复核"] and "分账版本" not in checks[-1]:
        # 升级前已通过的四列回单只允许按历史证据原样重放。
        old = reconcile_payroll(report, month, receipt_path)
        if not all(checks[-1].get(k) == v for k, v in old.items()):
            raise ValueError("已归档的历史回单不可更改")
        return old
    try:
        bank, refs = _read_receipts(receipt_path, split=True)
    except OSError as exc:
        raise ValueError(f"无法读取银行回单 {receipt_path.name}，请检查文件及权限") from exc
    return reconcile_split(config, _read_wages(report), bank, refs)


def reconcile_payroll(
    report: dict[str, Any], month: str, receipt_path: CsvSource
) -> dict[str, Any]:
    """按月核对 payroll_report。只允许一人一笔，跨月记录保留证据但不计入本月。

    顶层流水号按回单文件顺序去重，供调用方跨批次查重。重复行仍逐笔保留。
    """
    if not isinstance(month, str):
        raise ValueError("月份应为有效的 YYYY-MM")
    Row(0, {"月份": month}).month()
    wages = _read_wages(report)
    try:
        bank, references = _read_receipts(receipt_path)
    except OSError as exc:
        raise ValueError(f"无法读取银行回单 {receipt_path.name}，请检查文件及权限") from exc
    details: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    if not wages:
        issues.append({"问题": "工资明细为空"})
    if not bank:
        issues.append({"问题": "银行回单为空"})

    wage_total = bank_total = employees = transactions = 0
    for key in dict.fromkeys([*wages, *bank]):
        period, employee = key
        line, net = wages.get(key, (None, None))
        receipts = bank.get(key, [])
        paid = sum(r.amount for r in receipts)
        reasons = []
        if period != month:
            reasons.append("跨月记录，不计入本期")
        else:
            if net is not None:
                wage_total += net
                employees += 1
            bank_total += paid
            transactions += len(receipts)
        if not employee:
            reasons.append("回单缺少工号")
        elif net is None:
            reasons.append("银行多出回单，工资表无此工号")
        elif net < 0:
            reasons.append("试算实发为负，暂停核对")
        elif not receipts:
            reasons.append("缺少银行回单")
        elif paid != net:
            reasons.append("疑似多发" if paid > net else "疑似少发")
        if len(receipts) > 1:
            reasons.append("同人多笔回单，疑似拆分发放")
        if any(not r.reference for r in receipts):
            reasons.append("缺少流水号")
        if any(references[r.reference] > 1 for r in receipts):
            reasons.append("重复流水号")

        detail = {
            "月份": period,
            "工号": employee,
            "工资表行": line,
            "试算实发": money(net) if net is not None else None,
            "银行金额": money(paid) if receipts else None,
            "差额": money(paid - net) if net is not None and net >= 0 and receipts else None,
            "回单明细": [
                {"回单行": r.row, "流水号": r.reference, "金额": money(r.amount)} for r in receipts
            ],
            "状态": "待复核" if reasons else "通过",
        }
        if reasons:
            detail["问题"] = "、".join(reasons)
            issues.append(detail)
        details.append(detail)

    return {
        "汇总": {
            "月份": month,
            "状态": "待复核" if issues else "通过",
            "计薪人次": employees,
            "银行笔数": transactions,
            "试算实发合计": money(wage_total),
            "银行合计": money(bank_total),
            "银行减试算": money(bank_total - wage_total),
            "口径": "本月原始行含重复及异常，差额为银行减试算，仅逐人逐笔一致才通过",
        },
        "对账明细": details,
        "待复核": issues,
        "流水号": list(references),
    }
