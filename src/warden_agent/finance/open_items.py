"""单一账套的应收应付历史重放。金额均为整数分，只产生本地结果，不发起收付款或催收。

parties 含 id、name、side（AR 客户或 AP 供应商）。invoices 含 id、party、day、due、
amount。payments 含 id、party、day、amount、allocations，每项为 invoice 和 amount。
collections 为本地催收记录，含 id、invoice、day、note。单据 ID 在各自类型内唯一。
按日截断，先开票再核销。催收可与结清同日，结清次日起禁止新增催收。
发票 amount 为含税总额，tax 可填已核定税额。advances 为预收预付或未分配款，
applications 后续核销。returns 退货和 writeoffs 坏账均以发票为依据。
"""

from __future__ import annotations

from bisect import bisect_left
from datetime import date
from typing import Any

from warden_agent.finance.journal_store import _kinds
from warden_agent.finance.tables import rounded

type Row = dict[str, Any]

_BUCKETS = ("未逾期", "1–30天", "31–60天", "61–90天", "91–180天", "超过180天")
_LIMITS = (0, 30, 60, 90, 180)
_SIDES = ("AR", "AP")
_TOTALS = ("invoiced", "paid", "outstanding", "overdue")
_BANK = ("银行存款", "资产")
_AR = ("应收账款", "资产")
_AP = ("应付账款", "负债")
_POSTINGS = {
    ("AR", "invoice"): (_AR, ("服务收入", "收入")),
    ("AR", "payment"): (_BANK, _AR),
    ("AP", "invoice"): (("采购费用", "费用"), _AP),
    ("AP", "payment"): (_AP, _BANK),
}


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable():
        raise ValueError(f"{label}须为非空文本，不能有首尾空格或控制字符")
    return value


def _day(value: object, label: str) -> date:
    try:
        if isinstance(value, str):
            result = date.fromisoformat(value)
            if result.isoformat() == value:
                return result
    except ValueError:
        pass
    raise ValueError(f"{label}必须为有效的 YYYY-MM-DD 日期")


def _amount(value: object) -> int:
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("金额须为正整数分，且不超过有符号 64 位整数范围")
    return value


def _rows(
    values: object,
    label: str,
    fields: set[str],
    cutoff: date | None = None,
    *,
    optional: set[str] | None = None,
) -> list[Row]:
    if not isinstance(values, list):
        raise ValueError(f"{label}必须是列表")
    seen: set[str] = set()
    result: list[Row] = []
    for row in values:
        if not isinstance(row, dict):
            raise ValueError(f"{label}行格式不正确")
        if cutoff is not None and _day(row.get("day"), label + "日期") > cutoff:
            continue
        if not fields <= row.keys() <= fields | (optional or set()):
            raise ValueError(f"{label}字段不正确")
        key = _text(row["id"], label + "编号")
        if key in seen:
            raise ValueError(f"{label}编号重复")
        seen.add(key)
        result.append(row)
    return sorted(result, key=lambda r: (r.get("day", ""), r["id"]))


def _refer(index: dict[str, Row], key: object, label: str) -> Row:
    ref = _text(key, label + "编号")
    if ref not in index:
        raise ValueError(f"未找到对应{label}")
    return index[ref]


def _voucher(row: Row, kind: str) -> Row:
    side = row["side"]
    code = "INV" if kind == "invoice" else "PAY"
    debit, credit = _POSTINGS[side, kind]
    return {
        "day": row["day"],
        "number": f"{side}-{code}-{row['id']}",
        "source": f"trade:{side}:{kind}:{row['id']}",
        "lines": [
            {"account": debit[0], "kind": debit[1], "debit": row["amount"], "credit": 0},
            {"account": credit[0], "kind": credit[1], "debit": 0, "credit": row["amount"]},
        ],
        "flow": "经营",
    }


def _allocate(payment: Row, invoices: dict[str, Row]) -> list[Row]:
    items = payment["allocations"]
    if not isinstance(items, list) or not items:
        raise ValueError("收付款必须列出核销明细")
    allocated: dict[str, int] = {}
    for item in items:
        if not isinstance(item, dict) or item.keys() != {"invoice", "amount"}:
            raise ValueError("核销明细字段不正确")
        bill = _refer(invoices, item["invoice"], "发票")
        number = bill["id"]
        if number in allocated:
            raise ValueError("同笔收付款不能重复指定同一张发票")
        if payment["party"] != bill["party"]:
            raise ValueError("不能跨往来单位或跨应收应付方向核销")
        if payment["day"] < bill["day"]:
            raise ValueError("收付款日期不得早于开票日期")
        cents = _amount(item["amount"])
        if cents > bill["outstanding"]:
            raise ValueError("核销金额超过发票未结余额")
        allocated[number] = cents
    if sum(allocated.values()) != _amount(payment["amount"]):
        raise ValueError("核销明细合计必须等于收付款金额")
    result = []
    for number, cents in sorted(allocated.items()):
        bill = invoices[number]
        bill["paid"] += cents
        bill["outstanding"] -= cents
        if not bill["outstanding"]:
            bill["settled_on"] = payment["day"]
        result.append({"invoice": number, "amount": cents})
    return result


_ADVANCE = {"AR": ("预收账款", "负债"), "AP": ("预付账款", "资产")}
_TAX = {"AR": ("应交税费-销项税额", "负债"), "AP": ("应交税费-进项税额", "负债")}
_JOURNAL = {"invoice": "INV", "advance": "ADV", "apply": "APP", "return": "RET", "writeoff": "WO"}
_MORE = ("returned", "refunded", "written_off", "tax", "returned_tax")


def _posting(row: Row, kind: str, *amounts: tuple[tuple[str, str], int]) -> Row:
    """以销售方向表示借贷，采购方向反转。零分分录不入账。"""
    side = row["side"]
    lines = []
    for (name, category), amount in amounts:
        if amount:
            value = amount if side == "AR" else -amount
            lines.append(
                {
                    "account": name,
                    "kind": category,
                    "debit": max(value, 0),
                    "credit": max(-value, 0),
                }
            )
    _kinds(lines)
    return {
        "day": row["day"],
        "number": f"{side}-{_JOURNAL[kind]}-{row['id']}",
        "source": f"trade:{side}:{kind}:{row['id']}",
        "lines": lines,
        "flow": "经营",
    }


def _invoice(bill: Row) -> Row:
    if "tax" not in bill:
        return _voucher(bill, "invoice")
    tax = bill["tax"]
    if type(tax) is not int or not 0 <= tax < bill["amount"]:
        raise ValueError("核定税额须为非负整数分且小于含税总额")
    side = bill["side"]
    debtor, service = _POSTINGS[side, "invoice"]
    if side == "AP":
        debtor, service = service, debtor
    return _posting(
        bill,
        "invoice",
        (debtor, bill["amount"]),
        (service, tax - bill["amount"]),
        (_TAX[side], -tax),
    )


def _adjust(row: Row, kind: str, bills: dict[str, Row]) -> tuple[Row, Row]:
    bill = _refer(bills, row["invoice"], "发票")
    if row["day"] < bill["day"]:
        raise ValueError("退货或核销日期早于开票")
    side = bill["side"]
    item = {**row, "side": side, "party": bill["party"]}
    amount = _amount(row["amount"])
    if kind == "writeoff":
        if side != "AR" or amount > bill["outstanding"]:
            raise ValueError("坏账核销仅限未结的应收款")
        bill["written_off"] = bill.get("written_off", 0) + amount
        posting = _posting(item, kind, (("坏账损失", "费用"), amount), (_AR, -amount))
        reduced = amount
    else:
        cumulative = bill.get("returned", 0) + amount
        if cumulative + bill.get("written_off", 0) > bill["amount"]:
            raise ValueError("累计退货及坏账超过发票总额")
        # 先冲未结额，超过的部分只有提供等额退款记录才进入银行分录。
        reduced = min(bill["outstanding"], amount)
        refund = row.get("refund", 0)
        if type(refund) is not int or refund != amount - reduced:
            raise ValueError("超过未结余额的退货须明确提供对应退款金额")
        reversed_tax = rounded(bill.get("tax", 0) * cumulative, bill["amount"])
        tax = reversed_tax - bill.get("returned_tax", 0)
        bill.update(
            returned=cumulative,
            refunded=bill.get("refunded", 0) + refund,
            returned_tax=reversed_tax,
        )
        item.update(tax=tax, refund=refund)
        debtor, service = _POSTINGS[side, "invoice"]
        if side == "AP":
            debtor, service = service, debtor
        posting = _posting(
            item,
            kind,
            (service, amount - tax),
            (_TAX[side], tax),
            (debtor, -reduced),
            (_BANK, -refund),
        )
    bill["outstanding"] -= reduced
    if not bill["outstanding"] and not bill["settled_on"]:
        bill["settled_on"] = row["day"]
    return item, posting


def _settlements(
    config: Row, cutoff: date, parties: dict[str, Row], bills: dict[str, Row], entries: list[Row]
) -> Row:
    advances = {}
    for row in _rows(
        config.get("advances", []), "预收预付", {"id", "day", "party", "amount"}, cutoff
    ):
        party = _refer(parties, row["party"], "往来单位")
        amount = _amount(row["amount"])
        item = {**row, "side": party["side"], "unapplied": amount}
        advances[row["id"]] = item
        entries.append(
            _posting(item, "advance", (_BANK, amount), (_ADVANCE[party["side"]], -amount))
        )
    # 同日依次普通收付、冲预收预付、退货、坏账。按日回放以免后期款项先占用余额。
    groups = {
        "payment": _rows(
            config.get("payments", []),
            "收付款",
            {"id", "party", "day", "amount", "allocations"},
            cutoff,
        ),
        "apply": _rows(
            config.get("applications", []),
            "预收预付核销",
            {"id", "day", "advance", "invoice", "amount"},
            cutoff,
        ),
        "return": _rows(
            config.get("returns", []),
            "退货",
            {"id", "day", "invoice", "amount"},
            cutoff,
            optional={"refund"},
        ),
        "writeoff": _rows(
            config.get("writeoffs", []), "坏账", {"id", "day", "invoice", "amount"}, cutoff
        ),
    }
    timeline = [(kind, row) for kind, rows in groups.items() for row in rows]
    timeline.sort(key=lambda x: x[1]["day"])
    details: dict[str, list[Row]] = {kind: [] for kind in groups}
    for kind, row in timeline:
        if kind == "payment":
            party = _refer(parties, row["party"], "往来单位")
            item = {**row, "side": party["side"], "allocations": _allocate(row, bills)}
            posting = _voucher(item, kind)
        elif kind == "apply":
            advance = _refer(advances, row["advance"], "预收预付款")
            amount = _amount(row["amount"])
            if row["day"] < advance["day"] or amount > advance["unapplied"]:
                raise ValueError("核销日期早于预收预付或超出未分配余额")
            side = advance["side"]
            item = {**row, "party": advance["party"], "side": side}
            _allocate(
                {**item, "allocations": [{"invoice": row["invoice"], "amount": amount}]}, bills
            )
            advance["unapplied"] -= amount
            posting = _posting(
                item, kind, (_ADVANCE[side], amount), (_AR if side == "AR" else _AP, -amount)
            )
        else:
            item, posting = _adjust(row, kind, bills)
        entries.append(posting)
        details[kind].append(item)
    result: Row = {"payments": details["payment"]}
    if (
        advances
        or details["return"]
        or details["writeoff"]
        or any("tax" in b for b in bills.values())
    ):
        result.update(
            advances=list(advances.values()),
            applications=details["apply"],
            returns=details["return"],
            writeoffs=details["writeoff"],
        )
    return result


def _extra_totals(
    summary: Row, parties: dict[str, Row], bills: dict[str, Row], advances: list[Row]
) -> None:
    for target in (*summary.values(), *parties.values()):
        target.update(dict.fromkeys((*_MORE, "advanced", "unapplied"), 0))
    for bill in bills.values():
        for field in _MORE:
            bill.setdefault(field, 0)
            summary[bill["side"]][field] += bill[field]
            parties[bill["party"]][field] += bill[field]
    for row in advances:
        for target in (summary[row["side"]], parties[row["party"]]):
            target["advanced"] += row["amount"]
            target["unapplied"] += row["unapplied"]


def _summarize(parties: dict[str, Row], invoices: dict[str, Row], cutoff: date) -> Row:
    summary = {side: dict.fromkeys(_TOTALS, 0) for side in _SIDES}
    aging = {label: dict.fromkeys(_SIDES, 0) for label in _BUCKETS}
    reminders = []
    for bill in invoices.values():
        end = date.fromisoformat(bill["settled_on"]) if bill["settled_on"] else cutoff
        bill["age_days"] = (end - date.fromisoformat(bill["day"])).days
        outstanding = bill["outstanding"]
        overdue = max(0, (cutoff - date.fromisoformat(bill["due"])).days) if outstanding else 0
        bill["overdue_days"] = overdue
        bill["status"] = (
            "closed" if not outstanding else "partial" if outstanding < bill["amount"] else "open"
        )
        bill["bucket"] = _BUCKETS[bisect_left(_LIMITS, overdue)] if outstanding else None
        side = bill["side"]
        if outstanding:
            aging[bill["bucket"]][side] += outstanding
        party = parties[bill["party"]]
        for target in (party, summary[side]):
            target["invoiced"] += bill["amount"]
            target["paid"] += bill["paid"]
            target["outstanding"] += outstanding
            if overdue:
                target["overdue"] += outstanding
        if overdue:
            reminders.append(
                {
                    "invoice": bill["id"],
                    "party": party["id"],
                    "name": party["name"],
                    "side": side,
                    "due": bill["due"],
                    "overdue_days": overdue,
                    "outstanding": outstanding,
                    "action": "催收" if side == "AR" else "付款提醒",
                    "last_collection": bill["last_collection"],
                }
            )
    reminders.sort(key=lambda r: (r["due"], r["invoice"]))
    return {"summary": summary, "aging": aging, "reminders": reminders}


def plan_trade(config: dict[str, Any], as_of: str) -> dict[str, Any]:
    """返回截至基准日的完整凭证、往来台账、核销明细、账龄分组和本地跟进记录。"""
    cutoff = _day(as_of, "基准日")
    if not isinstance(config, dict) or set(config) - {
        "parties",
        "invoices",
        "payments",
        "collections",
        "advances",
        "applications",
        "returns",
        "writeoffs",
    }:
        raise ValueError("往来配置字段不正确")
    parties: dict[str, Row] = {}
    for party in _rows(config.get("parties"), "往来单位", {"id", "name", "side"}):
        _text(party["name"], "往来单位名称")
        if party["side"] not in _SIDES:
            raise ValueError("往来单位方向须为 AR 或 AP")
        parties[party["id"]] = {**party, **dict.fromkeys(_TOTALS, 0)}

    entries = []
    invoices: dict[str, Row] = {}
    for row in _rows(
        config.get("invoices"),
        "发票",
        {"id", "party", "day", "due", "amount"},
        cutoff,
        optional={"tax"},
    ):
        party = _refer(parties, row["party"], "往来单位")
        if _day(row["due"], "到期日") < date.fromisoformat(row["day"]):
            raise ValueError("到期日不得早于开票日期")
        bill = {
            **row,
            "side": party["side"],
            "paid": 0,
            "outstanding": _amount(row["amount"]),
            "settled_on": None,
            "last_collection": None,
        }
        invoices[row["id"]] = bill
        entries.append(_invoice(bill))

    settlements = _settlements(config, cutoff, parties, invoices, entries)

    collections = []
    for note in _rows(
        config.get("collections", []), "催收记录", {"id", "invoice", "day", "note"}, cutoff
    ):
        bill = _refer(invoices, note["invoice"], "发票")
        if bill["side"] != "AR":
            raise ValueError("催收记录只适用于客户应收款")
        if note["day"] < bill["day"] or (bill["settled_on"] and note["day"] > bill["settled_on"]):
            raise ValueError("催收日期不在发票有效期间")
        _text(note["note"], "催收内容")
        bill["last_collection"] = note["day"]
        collections.append({**note, "party": bill["party"]})

    # 输入各组已按日期及编号排序，稳定排序保留同日先开票后收付。
    entries.sort(key=lambda row: row["day"])
    totals = _summarize(parties, invoices, cutoff)
    if "advances" in settlements:
        _extra_totals(totals["summary"], parties, invoices, settlements["advances"])
    return {
        "as_of": as_of,
        "entries": entries,
        "parties": list(parties.values()),
        "invoices": list(invoices.values()),
        **settlements,
        "collections": collections,
        **totals,
    }
