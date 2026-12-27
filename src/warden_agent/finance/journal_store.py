"""凭证和月结存储。调用方负责账套授权、BEGIN IMMEDIATE 和提交或回滚。"""

import hashlib
import json
from datetime import date
from sqlite3 import Connection, IntegrityError
from typing import Any

type Record = dict[str, Any]
_KINDS = ("资产", "负债", "权益", "成本", "收入", "费用")
_SELECT = "SELECT id, book, day, number, lines, source, digest FROM finance_vouchers"


def init_journal(db: Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS finance_vouchers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, book TEXT NOT NULL, day TEXT NOT NULL,
            month TEXT GENERATED ALWAYS AS (substr(day, 1, 7)) VIRTUAL,
            number TEXT NOT NULL, lines TEXT NOT NULL, source TEXT NOT NULL, digest TEXT NOT NULL,
            UNIQUE (book, source), UNIQUE (book, month, number)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS finance_accounts (
            book TEXT NOT NULL, account TEXT NOT NULL, kind TEXT NOT NULL,
            PRIMARY KEY (book, account)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS finance_closures (
            book TEXT NOT NULL, month TEXT NOT NULL, digest TEXT NOT NULL,
            PRIMARY KEY (book, month)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS finance_closure_heads (
            book TEXT PRIMARY KEY NOT NULL, digest TEXT NOT NULL
        )
    """)


def _json(data: object) -> str:
    return json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _hash(data: object) -> str:
    return hashlib.sha256(_json(data).encode()).hexdigest()


def _text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value or not value.isprintable() or value != value.strip():
        raise ValueError(f"{name}必须非空且无控制字符及首尾空格")


def _date(value: str, monthly: bool = False) -> None:
    _text(value, "月份" if monthly else "日期")
    day = value + "-01" if monthly else value
    try:
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError
    except ValueError as exc:
        raise ValueError("月份应为 YYYY-MM" if monthly else "日期应为有效的 YYYY-MM-DD") from exc


def _kinds(lines: list[Record]) -> dict[str, str]:
    if not isinstance(lines, list):
        raise ValueError("凭证分录必须是列表")
    kinds: dict[str, str] = {}
    balance = 0
    for line in lines:
        if not isinstance(line, dict) or line.keys() != {"account", "kind", "debit", "credit"}:
            raise ValueError("凭证分录字段不正确")
        account, kind = line["account"], line["kind"]
        _text(account, "科目")
        if kind not in _KINDS or kinds.setdefault(account, kind) != kind:
            raise ValueError("科目类别无效或冲突")
        debit, credit = line["debit"], line["credit"]
        if any(type(x) is not int or not 0 <= x < 2**63 for x in (debit, credit)):
            raise ValueError("借贷金额必须是非负整数分")
        if bool(debit) == bool(credit):
            raise ValueError("每行借贷必须恰好一方非零")
        balance += debit - credit
    if len(kinds) < 2 or balance:
        raise ValueError("凭证须包含至少两个不同科目且借贷平衡")
    return kinds


def _seals(db: Connection, book: str) -> dict[str, str]:
    _text(book, "账套")
    seals = dict(db.execute("SELECT month,digest FROM finance_closures WHERE book=?", (book,)))
    head = db.execute("SELECT digest FROM finance_closure_heads WHERE book=?", (book,)).fetchone()
    if not seals and head is None:
        return {}
    if not seals or not head or any(type(v) is not str for v in seals.values()):
        raise ValueError("结账记录完整性校验失败")
    for month in seals:
        _date(month, monthly=True)
    if head[0] != _hash([book, seals]):
        raise ValueError("结账记录完整性校验失败")
    return seals


def closed_through(db: Connection, book: str) -> str | None:
    return max(_seals(db, book), default=None)


def _read(row: tuple[Any, ...]) -> Record:
    key, book, day, number, raw, source, digest = row
    try:
        lines = json.loads(raw)
        _date(day)
        _text(number, "凭证号")
        _text(source, "来源")
        _kinds(lines)
        if key <= 0 or raw != _json(lines) or digest != _hash([book, day, number, lines, source]):
            raise ValueError
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("凭证内容或摘要校验失败") from exc
    return {
        "id": key,
        "book": book,
        "day": day,
        "number": number,
        "lines": lines,
        "source": source,
        "digest": digest,
    }


def post_voucher(
    db: Connection, book: str, day: str, number: str, lines: list[Record], source: str
) -> tuple[int, bool]:
    _date(day)
    _text(number, "凭证号")
    _text(source, "来源")
    through = closed_through(db, book)
    if through and day[:7] <= through:
        raise ValueError("期间已结账，禁止补录或修改")
    kinds = _kinds(lines)
    digest = _hash([book, day, number, lines, source])
    old = db.execute(_SELECT + " WHERE book=? AND source=?", (book, source)).fetchone()
    if old:
        existing = _read(old)
        if existing["digest"] != digest:
            raise ValueError("凭证来源已使用且内容冲突")
        return existing["id"], False
    new = []
    for account, kind in kinds.items():
        row = db.execute(
            "SELECT kind FROM finance_accounts WHERE book=? AND account=?", (book, account)
        ).fetchone()
        if row is None:
            new.append((book, account, kind))
        elif row[0] != kind:
            raise ValueError("同一账套的科目类别不能变更")
    try:
        key = db.execute(
            """INSERT INTO finance_vouchers(book,day,number,lines,source,digest)
               VALUES (?,?,?,?,?,?) RETURNING id""",
            (book, day, number, _json(lines), source, digest),
        ).fetchone()[0]
    except IntegrityError as exc:
        # PostgreSQL 适配层仅把唯一键冲突转入此分支。保留 SQLite 其他约束失败的原始原因。
        if getattr(exc, "sqlite_errorname", None) not in {None, "SQLITE_CONSTRAINT_UNIQUE"}:
            raise
        raise ValueError("同月凭证号或账套来源重复") from exc
    db.executemany("INSERT INTO finance_accounts VALUES (?,?,?)", new)
    return int(key), True


def _month(db: Connection, book: str, month: str, seals: dict[str, str]) -> list[Record]:
    rows = db.execute(_SELECT + " WHERE book=? AND month=? ORDER BY day,id", (book, month))
    items = [_read(row) for row in rows]
    if month in seals:
        if not items or _hash(items) != seals[month]:
            raise ValueError("已结月份凭证集合校验失败")
    elif items and seals and month < max(seals):
        raise ValueError("锁定期间出现未结账凭证")
    return items


def vouchers(db: Connection, book: str, month: str) -> list[Record]:
    _date(month, monthly=True)
    return _month(db, book, month, _seals(db, book))


def _months(db: Connection, book: str, seals: dict[str, str]) -> list[str]:
    rows = db.execute("SELECT DISTINCT month FROM finance_vouchers WHERE book=?", (book,))
    periods = {row[0] for row in rows}
    for month in periods:
        _date(month, monthly=True)
    if seals:
        through = max(seals)
        if {m for m in periods if m <= through} != set(seals):
            raise ValueError("已结月份清单校验失败")
        for month in seals:
            _month(db, book, month, seals)
    return sorted(periods)


def months(db: Connection, book: str) -> list[str]:
    return _months(db, book, _seals(db, book))


def close_month(db: Connection, book: str, month: str) -> str:
    _date(month, monthly=True)
    seals = _seals(db, book)
    periods = _months(db, book, seals)
    if month in seals:
        return seals[month]
    if month not in periods:
        raise ValueError("空月不能结账")
    if any(m < month and m not in seals for m in periods):
        raise ValueError("请先结清更早的有凭证月份")
    digest = _hash(_month(db, book, month, seals))
    seals[month] = digest
    db.execute("INSERT INTO finance_closures VALUES (?,?,?)", (book, month, digest))
    db.execute(
        """INSERT INTO finance_closure_heads VALUES (?,?)
           ON CONFLICT(book) DO UPDATE SET digest=excluded.digest""",
        (book, _hash([book, seals])),
    )
    return digest
