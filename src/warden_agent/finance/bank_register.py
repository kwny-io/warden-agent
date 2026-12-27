"""F808、F809。仅接收同一账套的 verified_history 快照及已提取的业务数据。

银行账户以资产科目区分，收正付负，金额为整数分。凭证以数据库编号和从 1 开始的
分录序号定位。银行流水仅按显式映射核销。调用方负责权限、跨版本防重和实际文件取证。
"""

import re
from typing import Any

from warden_agent.finance import journal_store as store
from warden_agent.finance.general_ledger import _validate
from warden_agent.finance.verified_history import History

type Data = dict[str, Any]
type Locator = tuple[int, int]


def _index(history: History, end: str | None = None) -> tuple[str | None, dict[int, Data]]:
    if not isinstance(history, dict):
        raise ValueError("请提供已核验的单账套凭证历史")
    book: str | None = None
    vouchers: dict[int, Data] = {}
    sources: set[str] = set()
    kinds: dict[str, str] = {}
    for month, rows in history.items():
        store._date(month, monthly=True)
        if end is not None and month > end:
            continue
        if not isinstance(rows, list):
            raise ValueError("每月凭证必须是列表")
        numbers: set[str] = set()
        for row in rows:
            categories = _validate(row, month)
            if book is None:
                book = row["book"]
            if row["book"] != book:
                raise ValueError("不能混用多个账套的凭证")
            if row["id"] in vouchers or row["source"] in sources or row["number"] in numbers:
                raise ValueError("凭证编号、来源或同月凭证号重复")
            for name, kind in categories.items():
                if kinds.setdefault(name, kind) != kind:
                    raise ValueError("跨期科目类别不一致")
            vouchers[row["id"]] = row
            sources.add(row["source"])
            numbers.add(row["number"])
    return book, vouchers


def _rows(items: object, fields: set[str], label: str) -> list[Data]:
    if not isinstance(items, list) or any(
        not isinstance(item, dict) or item.keys() != fields for item in items
    ):
        raise ValueError(f"{label}必须为字段完整且无多余字段的列表")
    return items


def _amount(value: object, label: str) -> int:
    if type(value) is not int or not -(2**63) <= value < 2**63:
        raise ValueError(f"{label}必须为有符号 64 位整数分")
    return value


def _locator(row: Data) -> Locator:
    key, line = row["voucher"], row["line"]
    if type(key) is not int or type(line) is not int or min(key, line) <= 0:
        raise ValueError("凭证编号和分录序号必须为正整数")
    return key, line


def _book_lines(
    vouchers: dict[int, Data], account: str, start: str, carry: list[Data]
) -> tuple[int, dict[Locator, Data]]:
    prior = {_locator(r) for r in carry}
    if len(prior) != len(carry):
        raise ValueError("期初未达分录重复")
    opening = 0
    rows: dict[Locator, Data] = {}
    for key, item in vouchers.items():
        for pos, line in enumerate(item["lines"], 1):
            if line["account"] != account:
                continue
            if line["kind"] != "资产":
                raise ValueError("银行账户必须使用资产科目")
            loc = (key, pos)
            amount = line["debit"] - line["credit"]
            if item["day"][:7] < start:
                opening += amount
                if loc not in prior:
                    continue
                prior.remove(loc)
            rows[loc] = {
                "voucher": key,
                "line": pos,
                "day": item["day"],
                "number": item["number"],
                "voucher_digest": item["digest"],
                "amount": amount,
            }
    if prior:
        raise ValueError("期初未达分录必须属于该银行科目且发生在本期之前")
    return opening, rows


def _sort_book(rows: list[Data]) -> list[Data]:
    return sorted(rows, key=lambda row: (row["day"], row["voucher"], row["line"]))


def _sort_bank(rows: list[Data]) -> list[Data]:
    return sorted(rows, key=lambda row: (row["day"], row["id"]))


def _totals(rows: list[Data]) -> tuple[int, int]:
    receipts = sum(row["amount"] for row in rows if row["amount"] > 0)
    payments = sum(-row["amount"] for row in rows if row["amount"] < 0)
    return receipts, payments


def bank_register(history: History, start: str, end: str, *, config: Data) -> Data:
    """核对自然月闭区间，银行 opening、closing 均取自对账单。

    可将上次返回的 carry 原样传入下期，所含 bank、book 为期初未达流水和分录。
    balanced 仅说明余额相符，cleared 还要求所有流水与分录都已逐笔核销。
    """
    store._date(start, monthly=True)
    store._date(end, monthly=True)
    if start > end:
        raise ValueError("起始月份不能晚于截止月份")
    required = {"account", "opening", "closing", "transactions"}
    if not isinstance(config, dict) or not required <= config.keys() <= required | {
        "matches",
        "carry",
    }:
        raise ValueError("银行对账配置字段缺失或多余")
    account = config["account"]
    store._text(account, "银行科目")
    bank_opening = _amount(config["opening"], "银行期初余额")
    bank_closing = _amount(config["closing"], "银行期末余额")
    carry = config.get("carry", {"bank": [], "book": []})
    if not isinstance(carry, dict) or carry.keys() != {"bank", "book"}:
        raise ValueError("期初未达项须同时包含 bank 和 book")
    prior_book = _rows(carry["book"], {"voucher", "line"}, "期初未达分录")
    book, vouchers = _index(history, end)
    opening, ledger = _book_lines(vouchers, account, start, prior_book)
    book_rows = _sort_book([r for r in ledger.values() if r["day"][:7] >= start])
    prior_book_net = sum(r["amount"] for r in ledger.values() if r["day"][:7] < start)
    fields = {"id", "day", "amount"}
    prior_bank = _rows(carry["bank"], fields, "期初未达流水")
    transactions = _rows(config["transactions"], fields, "银行流水")
    bank: dict[str, Data] = {}
    for group, prior in ((prior_bank, True), (transactions, False)):
        for row in group:
            ref, day = row["id"], row["day"]
            store._text(ref, "流水号")
            store._date(day)
            if (day[:7] < start) != prior or day[:7] > end:
                raise ValueError("银行流水不在指定期间或期初未达项日期无效")
            if ref in bank:
                raise ValueError("银行流水号重复")
            if not _amount(row["amount"], "流水金额"):
                raise ValueError("流水金额不能为零")
            bank[ref] = row.copy()

    matched: list[Data] = []
    mapped = _rows(config.get("matches", []), {"transaction", "voucher", "line"}, "流水映射")
    for link in mapped:
        ref = link["transaction"]
        store._text(ref, "映射流水号")
        actual = bank.pop(ref, None)
        line = ledger.pop(_locator(link), None)
        if actual is None or line is None:
            raise ValueError("流水或银行分录不存在、超出对账范围或重复核销")
        if actual["amount"] != line["amount"]:
            raise ValueError("流水与凭证分录金额或方向不一致")
        matched.append({**line, "transaction": ref, "bank_day": actual["day"]})

    bank_only = _sort_bank(list(bank.values()))
    book_only = _sort_book(list(ledger.values()))
    bank_in, bank_out = _totals(transactions)
    book_in, book_out = _totals(book_rows)
    unseen_in, unseen_out = _totals(bank_only)
    pending_in, pending_out = _totals(book_only)
    book_closing = opening + book_in - book_out
    adjusted_book = book_closing + unseen_in - unseen_out
    adjusted_bank = bank_closing + pending_in - pending_out
    prior_bank_net = sum(r["amount"] for r in prior_bank)
    opening_difference = opening + prior_bank_net - bank_opening - prior_book_net
    statement_difference = bank_opening + bank_in - bank_out - bank_closing
    difference = adjusted_book - adjusted_bank
    balanced = opening_difference == statement_difference == difference == 0
    return {
        "book": book,
        "account": account,
        "start": start,
        "end": end,
        "transactions": _sort_bank([r.copy() for r in transactions]),
        "book_lines": book_rows,
        "matches": _sort_book(matched),
        "bank_only": bank_only,
        "book_only": book_only,
        "carry": {
            "bank": [r.copy() for r in bank_only],
            "book": [{"voucher": r["voucher"], "line": r["line"]} for r in book_only],
        },
        "summary": {
            "book_opening": opening,
            "bank_opening": bank_opening,
            "opening_difference": opening_difference,
            "book_receipts": book_in,
            "book_payments": book_out,
            "bank_receipts": bank_in,
            "bank_payments": bank_out,
            "book_closing": book_closing,
            "bank_closing": bank_closing,
            "statement_difference": statement_difference,
            "bank_only_receipts": unseen_in,
            "bank_only_payments": unseen_out,
            "book_only_receipts": pending_in,
            "book_only_payments": pending_out,
            "adjusted_book": adjusted_book,
            "adjusted_bank": adjusted_bank,
            "difference": difference,
            "matched_count": len(matched),
            "balanced": balanced,
            "cleared": balanced and not bank_only and not book_only,
        },
    }


def _filename(name: str) -> None:
    store._text(name, "附件文件名")
    stem = name.partition(".")[0].rstrip().upper()
    if (
        len(name) > 255
        or name.endswith(".")
        or any(c in name for c in '<>:"/\\|?*')
        or re.fullmatch(r"CON|PRN|AUX|NUL|(?:COM|LPT)[1-9¹²³]", stem)
    ):
        raise ValueError("附件只接受普通文件名，禁止路径、设备名和特殊字符")


def attachment_evidence(history: History, config: Data) -> Data:
    """生成绑定原凭证与文件元数据的清单。调用方已读取文件，本函数不打开文件或核验发票真伪。"""
    if not isinstance(config, dict) or config.keys() != {"attachments"}:
        raise ValueError("附件配置只接受 attachments")
    fields = {"id", "voucher", "number", "name", "size", "sha256"}
    items = _rows(config["attachments"], fields, "附件")
    if not items:
        raise ValueError("附件清单不能为空")
    book, vouchers = _index(history)
    ids: set[str] = set()
    seen: set[tuple[int, str]] = set()
    sizes: dict[str, int] = {}
    rows: list[Data] = []
    for item in items:
        key, ref = item["voucher"], item["id"]
        store._text(ref, "附件编号")
        if ref in ids or any(c in ref for c in "/\\:") or ref in {".", ".."}:
            raise ValueError("附件编号重复或含路径")
        ids.add(ref)
        _filename(item["name"])
        store._text(item["number"], "原凭证号")
        if type(key) is not int or key not in vouchers or vouchers[key]["number"] != item["number"]:
            raise ValueError("原凭证编号不存在或与凭证号不一致")
        size, digest = item["size"], item["sha256"]
        if type(size) is not int or not 0 < size < 2**63:
            raise ValueError("附件大小必须为正整数字节数")
        if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("附件 SHA256 须为 64 位小写十六进制")
        if (key, digest) in seen or sizes.setdefault(digest, size) != size:
            raise ValueError("同一凭证重复挂接相同附件或相同摘要的文件大小不一致")
        seen.add((key, digest))
        original = vouchers[key]
        rows.append({**item, "day": original["day"], "voucher_digest": original["digest"]})
    rows.sort(key=lambda row: row["id"])
    return {
        "book": book,
        "attachments": rows,
        "count": len(rows),
        "total_size": sum(row["size"] for row in rows),
        "digest": store._hash([book, rows]),
    }
