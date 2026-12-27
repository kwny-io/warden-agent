"""装配时读取 Excel 或 CSV。货币转换成整数分后再汇总。"""

from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from warden_agent.finance.records import Asset, Balance, Batch, CashMonth, read_schedules
from warden_agent.finance.tables import SCHEMAS, CsvSource, Source, read, read_excel
from warden_agent.finance.tables import Row as Row
from warden_agent.finance.tables import money as money


@dataclass(frozen=True)
class Entry:
    row: int
    day: str
    voucher: str
    account: str
    kind: str
    debit: int
    credit: int
    reference: str


def _kind(row: Row) -> str:
    kind = row.require("类别")
    if kind not in ("资产", "负债", "权益", "成本", "收入", "费用"):
        raise ValueError("类别须为资产、负债、权益、成本、收入或费用")
    return kind


def _entry(row: Row, *, opening: bool = False) -> Entry:
    debit = row.amount("借方") if row.get("借方") else 0
    credit = row.amount("贷方") if row.get("贷方") else 0
    if bool(debit) == bool(credit):
        raise ValueError("借方、贷方必须恰有一方大于零")
    return Entry(
        row.number,
        "" if opening else row.day(),
        "" if opening else row.require("凭证号"),
        row.require("科目"),
        _kind(row),
        debit,
        credit,
        row.get("流水号"),
    )


def _cash_pair(row: Row, account: str) -> tuple[Entry, Entry]:
    """一行收支对应一借一贷，科目由用户明确指定，不按金额正负推断损益。"""
    amount = row.nonzero("金额", signed=True)
    other = row.require("对方科目")
    if not account.strip() or other == account:
        raise ValueError("资金科目须非空且与对方科目不同")
    day, voucher = row.day(), row.require("凭证号")
    incoming, outgoing = max(0, amount), max(0, -amount)
    cash = Entry(row.number, day, voucher, account, "资产", incoming, outgoing, row.get("流水号"))
    offset = Entry(row.number, day, voucher, other, _kind(row), outgoing, incoming, "")
    return (cash, offset) if incoming else (offset, cash)


@dataclass(frozen=True)
class Movement:
    row: int
    day: str
    amount: int
    reference: str


@dataclass(frozen=True)
class Claim:
    row: int
    day: str
    number: str
    key: tuple[str, str, str]
    amount: int
    invoice: str
    invoice_total: int | None
    days: int
    attachments: int | None


@dataclass(frozen=True)
class Rule:
    name: str
    daily: int
    attachments: int


def _key(row: Row) -> tuple[str, str, str]:
    return row.require("费用类别"), row.require("城市等级"), row.require("职级")


def _claim(row: Row) -> Claim:
    days = row.count("天数")
    if not days:
        raise ValueError("天数必须大于零")
    return Claim(
        row.number,
        row.day(),
        row.require("报销单号"),
        _key(row),
        row.nonzero("金额"),
        row.get("发票号"),
        row.amount("票面金额") if row.get("票面金额") else None,
        days,
        row.count("附件数") if row.get("附件数") else None,
    )


@dataclass(frozen=True)
class PayRow:
    row: int
    month: str
    employee: str
    base: int
    scheduled: int
    paid_days: int
    overtime_hours: int
    overtime_rate: int
    bonus: int
    allowance: int
    insurance: int
    housing: int
    tax: int
    other: int
    paid: int | None


def _pay_row(row: Row) -> PayRow:
    month = row.month()
    scheduled = row.hundredths("应计薪天数")
    paid_days = row.hundredths("实际计薪天数")
    if not 0 < scheduled <= 3100 or paid_days > scheduled:
        raise ValueError("应计薪天数须大于0且最多31天，实际计薪天数不能超过应计薪天数")
    hours = row.hundredths("加班小时")
    if hours > monthrange(int(month[:4]), int(month[5:]))[1] * 24 * 100:
        raise ValueError("加班小时超过当月总小时数")
    rate = row.amount("加班时薪")
    if hours and not rate:
        raise ValueError("有加班小时，须提供大于零的加班时薪")
    return PayRow(
        row.number,
        month,
        row.require("工号"),
        row.amount("月基本工资"),
        scheduled,
        paid_days,
        hours,
        rate,
        row.amount("奖金"),
        row.amount("津贴"),
        row.amount("个人社保"),
        row.amount("个人公积金"),
        row.amount("代扣个税"),
        row.amount("其他扣款"),
        row.amount("已发金额") if row.get("已发金额") else None,
    )


def _read_payroll(path: Source) -> tuple[PayRow, ...]:
    rows = read(path, "payroll", _pay_row)
    seen: dict[tuple[str, str], int] = {}
    for item in rows:
        key = item.month, item.employee
        if key in seen:
            raise ValueError(f"{path.name} 第{seen[key]}、{item.row}行同月工号重复，暂停试算")
        seen[key] = item.row
    return rows


@dataclass(frozen=True)
class Books:
    entries: tuple[Entry, ...]
    draft: bool
    opening: tuple[Entry, ...]
    bank: tuple[Movement, ...]
    account: str
    claims: tuple[Claim, ...]
    rules: dict[tuple[str, str, str], Rule]
    payroll: tuple[PayRow, ...] = ()
    aging: tuple[Balance, ...] = ()
    assets: tuple[Asset, ...] = ()
    costs: tuple[Batch, ...] = ()
    cashflow: tuple[CashMonth, ...] = ()
    imported: tuple[str, ...] = ()


def load_books(
    *,
    journal: CsvSource | None = None,
    cashbook: Path | None = None,
    opening: Path | None = None,
    bank: Path | None = None,
    bank_account: str = "银行存款",
    claims: Path | None = None,
    rules: Path | None = None,
    payroll: CsvSource | None = None,
    excel: Path | None = None,
    aging: Path | None = None,
    assets: Path | None = None,
    costs: Path | None = None,
    cashflow: Path | None = None,
) -> Books:
    files = {
        "journal": journal,
        "cashbook": cashbook,
        "opening": opening,
        "bank": bank,
        "claims": claims,
        "rules": rules,
        "payroll": payroll,
        "aging": aging,
        "assets": assets,
        "costs": costs,
        "cashflow": cashflow,
    }
    sources: dict[str, Source] = {k: v for k, v in files.items() if v is not None}
    sheets = read_excel(excel) if excel else {}
    if overlap := sources.keys() & sheets.keys():
        raise ValueError(
            "Excel 与 CSV 重复提供了" + "、".join(SCHEMAS[k][0] for k in sorted(overlap))
        )
    sources.update(sheets)
    if "journal" in sources and "cashbook" in sources:
        raise ValueError("凭证表和收支表请二选一，避免重复计入")
    if not sources:
        raise ValueError("请提供 --excel 工作簿、对应 CSV 或用 --demo 体验")
    if "opening" in sources and not ("journal" in sources or "cashbook" in sources):
        raise ValueError("期初表需要 --journal 或 --cashbook")
    if "rules" in sources and "claims" not in sources:
        raise ValueError("制度表需要配合 --claims 使用")

    entries = read(sources["journal"], "journal", _entry) if "journal" in sources else ()
    if "cashbook" in sources:
        pairs = read(sources["cashbook"], "cashbook", lambda row: _cash_pair(row, bank_account))
        if len({(e.day[:7], e.voucher) for e, _ in pairs}) != len(pairs):
            raise ValueError("收支表每行生成一张凭证，同月凭证号须唯一")
        entries = tuple(chain.from_iterable(pairs))
    balances = (
        read(sources["opening"], "opening", lambda r: _entry(r, opening=True))
        if "opening" in sources
        else ()
    )
    if len({e.account for e in balances}) != len(balances):
        raise ValueError("期初表同一科目只能出现一次")
    if sum(e.debit - e.credit for e in balances):
        raise ValueError("期初表借贷不平，请先核实期初余额")
    kinds: dict[str, str] = {}
    for entry in (*balances, *entries):
        if kinds.setdefault(entry.account, entry.kind) != entry.kind:
            raise ValueError(f"科目 {entry.account} 在期初表或凭证表中类别不一致")
    if entries and "bank" in sources and kinds.get(bank_account) != "资产":
        raise ValueError(f"未找到资产科目 {bank_account}，请核对 --bank-account")
    movements = (
        read(
            sources["bank"],
            "bank",
            lambda r: Movement(r.number, r.day(), r.nonzero("金额", signed=True), r.get("流水号")),
        )
        if "bank" in sources
        else ()
    )
    expenses = read(sources["claims"], "claims", _claim) if "claims" in sources else ()
    policy: dict[tuple[str, str, str], Rule] = {}
    if "rules" in sources:
        for key, rule in read(
            sources["rules"],
            "rules",
            lambda r: (
                _key(r),
                Rule(r.require("规则编号"), r.amount("每日限额"), r.count("最少附件数")),
            ),
        ):
            if key in policy:
                raise ValueError(f"制度表存在重复匹配条件 {'/'.join(key)}")
            policy[key] = rule
    return Books(
        entries,
        "cashbook" in sources,
        balances,
        movements,
        bank_account,
        expenses,
        policy,
        _read_payroll(sources["payroll"]) if "payroll" in sources else (),
        *read_schedules(sources),
        imported=tuple(
            f"{s.name} → {SCHEMAS[k][0]}（表头第{s.line}行）" for k, s in sheets.items()
        ),
    )
