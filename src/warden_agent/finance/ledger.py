"""逐凭证检查、科目发生额、期初结转和损益试算。"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from warden_agent.finance.data import Books, Entry, money


@dataclass
class Totals:
    opening: int = 0
    debit: int = 0
    credit: int = 0

    @property
    def change(self) -> int:
        return self.debit - self.credit


def _balance(value: int) -> str:
    if value == 0:
        return "平 0.00"
    return ("借 " if value > 0 else "贷 ") + money(abs(value))


def _expense_outliers(entries: list[Entry], source: str) -> tuple[int, list[dict[str, Any]]]:
    """按科目做分位数筛查。只标记极端值供抽查，不调整账面数。"""
    groups: dict[str, list[Entry]] = defaultdict(list)
    for entry in entries:
        if entry.kind == "费用" and entry.debit:
            groups[entry.account].append(entry)
    checked = 0
    issues: list[dict[str, Any]] = []
    for account, lines in groups.items():
        n = len(lines)
        if n < 8:
            continue
        checked += 1
        ordered = sorted(e.debit for e in lines)
        # 最近秩法，数组下标为 ceil(p*n)-1。比较式两边乘 2，保留半分边界。
        q1, q3 = ordered[(n - 1) // 4], ordered[(3 * n - 1) // 4]
        for e in lines:
            if 2 * e.debit > 2 * q3 + 3 * (q3 - q1):
                issues.append(
                    {
                        "问题": "费用金额偏高，建议抽查",
                        source: [e.row],
                        "科目": account,
                        "凭证号": e.voucher,
                        "金额": money(e.debit),
                        "样本笔数": n,
                        "判据": f"金额 > {money(q3)} + 1.5 × ({money(q3)} − {money(q1)})",
                    }
                )
    return checked, issues


def _check(entries: list[Entry], source: str) -> tuple[bool, list[dict[str, Any]]]:
    # 凭证号按月重置。同月同号跨日不能互相冲平。
    groups: dict[tuple[str, str], list[Entry]] = defaultdict(list)
    for e in entries:
        groups[e.day[:7], e.voucher].append(e)
    issues: list[dict[str, Any]] = []
    valid = True
    fingerprints: dict[tuple[str, tuple[tuple[str, int, int], ...]], list[int]] = {}
    for (month, voucher), lines in groups.items():
        rows = sorted({e.row for e in lines})
        debit = sum(e.debit for e in lines)
        credit = sum(e.credit for e in lines)
        evidence = {"月份": month, "凭证号": voucher, source: rows}
        if debit != credit:
            valid = False
            issues.append(
                {
                    "问题": "凭证借贷不平",
                    **evidence,
                    "借方": money(debit),
                    "贷方": money(credit),
                    "借减贷": money(debit - credit),
                }
            )
        if len({e.day for e in lines}) > 1:
            valid = False
            issues.append({"问题": "同月同号凭证跨日", **evidence})
        if len({e.account for e in lines}) == 1:
            issues.append({"问题": "凭证仅有一个科目", **evidence})
        signature = tuple(sorted((e.account, e.debit, e.credit) for e in lines))
        if len(set(signature)) != len(signature):
            issues.append({"问题": "凭证内有相同分录，核实是否重复", **evidence})
        key = lines[0].day, signature
        if key in fingerprints:
            issues.append(
                {
                    "问题": "同日分录组合相同，核实是否重复入账",
                    **evidence,
                    "相似凭证行": fingerprints[key],
                }
            )
        else:
            fingerprints[key] = rows
    return valid, issues


def ledger(books: Books, month: str) -> dict[str, Any]:
    selected = [e for e in books.entries if e.day.startswith(month)]
    prior = [e for e in books.entries if e.day[:7] < month] if books.opening else []
    source = "收支表行" if books.draft else "凭证表行"
    valid, issues = _check(prior + selected, source)
    checked, outliers = _expense_outliers(selected, source)
    issues.extend(outliers)
    show_balances = bool(books.opening) and valid
    kinds: dict[str, str] = {}
    totals: dict[str, Totals] = defaultdict(Totals)
    for e in (*books.opening, *prior):
        kinds[e.account] = e.kind
        totals[e.account].opening += e.debit - e.credit
    for e in selected:
        kinds[e.account] = e.kind
        totals[e.account].debit += e.debit
        totals[e.account].credit += e.credit

    accounts = []
    for name, t in sorted(totals.items()):
        row = {"科目": name, "类别": kinds[name]}
        if show_balances:
            row["期初"] = _balance(t.opening)
        row.update({"借方发生": money(t.debit), "贷方发生": money(t.credit)})
        if show_balances:
            row["期末"] = _balance(t.opening + t.change)
        accounts.append(row)

    debit = sum(e.debit for e in selected)
    credit = sum(e.credit for e in selected)
    summary: dict[str, Any] = {
        "凭证数": len({(e.day[:7], e.voucher) for e in selected}),
        "借方合计": money(debit),
        "贷方合计": money(credit),
        "借减贷": money(debit - credit),
        "已筛查高额费用的科目数（至少8笔）": checked,
    }
    if not valid:
        summary["状态"] = "凭证有错误，仅列原始发生额，暂停余额和损益试算"
    elif not selected:
        summary["状态"] = "本期无凭证"
    else:
        summary["状态"] = "逐张借贷相等" + ("，有事项待复核" if issues else "")
        income = -sum(t.change for n, t in totals.items() if kinds[n] == "收入")
        expense = sum(t.change for n, t in totals.items() if kinds[n] == "费用")
        summary.update(
            {
                "收入": money(income),
                "费用": money(expense),
                "收支差额（结转前试算）": money(income - expense),
            }
        )
    if not books.opening:
        summary["余额"] = "未提供期初表，不推算期末余额"
    result: dict[str, Any] = {"汇总": summary, "科目发生额": accounts, "待复核": issues}
    if books.draft:
        summary["来源"] = "收支表试算，分录草稿未经审核及过账"
        # _cash_pair 始终返回同一天的一借一贷，按月筛选后仍为相邻的两行。
        pairs = iter(selected)
        result["分录草稿"] = [
            {
                "收支表行": dr.row,
                "日期": dr.day,
                "凭证号": dr.voucher,
                "借": dr.account,
                "贷": cr.account,
                "金额": money(dr.debit),
            }
            for dr, cr in zip(pairs, pairs, strict=True)
        ]
    return result
