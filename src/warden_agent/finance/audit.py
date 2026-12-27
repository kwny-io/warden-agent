"""按匹配键分组，保留所有未配对记录和触发规则的证据。"""

from __future__ import annotations

from collections import defaultdict
from typing import Any
from unicodedata import normalize

from warden_agent.finance.data import Books, Claim, Movement, money


def _identifier(text: str) -> str:
    return "".join(normalize("NFKC", text).upper().split())


def _index(movements: list[Movement]) -> dict[tuple[str, ...], list[Movement]]:
    groups: dict[tuple[str, ...], list[Movement]] = defaultdict(list)
    for item in movements:
        reference = item.reference
        # 有流水号时绝不退回只按金额配对，避免把同日同额的不同交易勾掉。
        key = (reference,) if reference else (item.day, money(item.amount))
        groups[key].append(item)
    return groups


def reconcile(books: Books, month: str) -> dict[str, Any]:
    source = "收支表行" if books.draft else "凭证表行"
    ledger = [
        Movement(e.row, e.day, e.debit - e.credit, e.reference)
        for e in books.entries
        if e.account == books.account and e.day.startswith(month)
    ]
    statement = [m for m in books.bank if m.day.startswith(month)]
    left, right = _index(ledger), _index(statement)
    issues: list[dict[str, Any]] = []
    matches: list[dict[str, Any]] = []
    for key in sorted(left.keys() | right.keys()):
        a, b = left.get(key, []), right.get(key, [])
        if not a:
            reason = "仅银行有记录"
        elif not b:
            reason = "仅账面有记录"
        elif len(a) != 1 or len(b) != 1:
            reason = "存在多笔候选，无法唯一配对"
        elif (a[0].day, a[0].amount) != (b[0].day, b[0].amount):
            reason = "同流水号日期或金额不符"
        else:
            matches.append(
                {
                    source: a[0].row,
                    "银行表行": b[0].row,
                    "依据": "流水号、日期及金额" if len(key) == 1 else "唯一同日同额（无流水号）",
                }
            )
            continue
        issues.append(
            {
                "问题": reason,
                source: [m.row for m in a],
                "银行表行": [m.row for m in b],
                "账面日期及金额": [f"{m.day} {money(m.amount)}" for m in a],
                "银行日期及金额": [f"{m.day} {money(m.amount)}" for m in b],
            }
        )

    book_net = sum(m.amount for m in ledger)
    bank_net = sum(m.amount for m in statement)
    return {
        "汇总": {
            "科目": books.account,
            "账面笔数": len(ledger),
            "银行笔数": len(statement),
            "配对笔数": len(matches),
            "账面未配对": len(ledger) - len(matches),
            "银行未配对": len(statement) - len(matches),
            "账面净发生": money(book_net),
            "银行净发生": money(bank_net),
            "账面减银行": money(book_net - bank_net),
            "范围": ("按收支草稿" if books.draft else "按原始分录") + "核对发生额，未校验期末余额",
        },
        "配对明细": matches,
        "待复核": issues,
    }


def _invoice_checks(claims: tuple[Claim, ...], month: str) -> list[dict[str, Any]]:
    # 查重使用整份文件，包括查询月份以外的历史行；不在报告中回显发票号。
    invoices: dict[str, list[Claim]] = defaultdict(list)
    issues: list[dict[str, Any]] = []
    for c in claims:
        invoice = _identifier(c.invoice)
        if invoice:
            invoices[invoice].append(c)
        elif c.day.startswith(month):
            issues.append({"问题": "缺发票号，无法查重", "报销表行": [c.row]})
    for items in invoices.values():
        if not any(c.day.startswith(month) for c in items):
            continue
        rows = [c.row for c in items]
        if len(items) > 1:
            issues.append({"问题": "发票号重复，核实是否分摊或重复报销", "报销表行": rows})
        amounts = {c.invoice_total for c in items if c.invoice_total is not None}
        total = sum(c.amount for c in items)
        if len(amounts) > 1:
            issues.append({"问题": "同一发票的票面金额不一致", "报销表行": rows})
        elif amounts and total > (face := next(iter(amounts))):
            issues.append(
                {
                    "问题": "累计申报超过票面金额",
                    "报销表行": rows,
                    "累计申报": money(total),
                    "票面金额": money(face),
                }
            )
    return issues


def review_claims(books: Books, month: str) -> dict[str, Any]:
    selected = [c for c in books.claims if c.day.startswith(month)]
    issues = _invoice_checks(books.claims, month)
    groups: dict[tuple[str, ...], list[Claim]] = defaultdict(list)
    categories: dict[str, int] = defaultdict(int)
    for c in books.claims:
        groups[c.number, *c.key].append(c)
    for c in selected:
        categories[c.key[0]] += c.amount
    checked = 0
    for items in groups.values():
        in_period = [c for c in items if c.day.startswith(month)]
        if not in_period:
            continue
        first = items[0]
        rule = books.rules.get(first.key)
        evidence: dict[str, Any] = {
            "报销表行": [c.row for c in items],
            "费用类别": first.key[0],
        }
        if not rule:
            issues.append({"问题": "无匹配制度，限额及附件要求待核", **evidence})
            continue
        evidence["规则"] = rule.name
        for c in in_period:
            if c.attachments is None or c.attachments < rule.attachments:
                issues.append(
                    {
                        "问题": "附件数缺失或不足",
                        "报销表行": [c.row],
                        "规则": rule.name,
                        "实附": c.attachments if c.attachments is not None else "未知",
                        "至少": rule.attachments,
                    }
                )
        if len({c.days for c in items}) != 1:
            issues.append({"问题": "同单同类天数不一致，限额待核", **evidence})
            continue
        # 同一单的同类多张票共享一次额度，避免拆行后每行都能得到全额。
        checked += len(in_period)
        limit = first.days * rule.daily
        amount = sum(c.amount for c in items)
        if amount > limit:
            issues.append(
                {
                    "问题": "超出限额",
                    **evidence,
                    "限额": f"{money(rule.daily)} × {first.days} = {money(limit)}",
                    "全单同类申报": money(amount),
                    "超出": money(amount - limit),
                }
            )
    return {
        "汇总": {
            "报销单数": len({c.number for c in selected}),
            "明细行数": len(selected),
            "申报合计（含待核）": money(sum(categories.values())),
            "已核限额行数": checked,
            "有票面金额行数": sum(c.invoice_total is not None for c in selected),
            "范围": "按文件内发票号查重，发票真伪及附件内容待人工核验",
        },
        "分类申报": [{"类别": key, "金额": money(val)} for key, val in sorted(categories.items())],
        "待复核": issues,
    }
