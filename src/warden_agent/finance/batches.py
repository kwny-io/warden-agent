"""工资批次和按月生效的净薪上限。写操作由调用方用 BEGIN IMMEDIATE 包裹。"""

import hashlib
import json
import re
import sqlite3
from typing import Any


def init_batches(db: sqlite3.Connection) -> None:
    db.execute("""
        CREATE TABLE IF NOT EXISTS finance_pay_rules (
            book TEXT NOT NULL, effective TEXT NOT NULL,
            version INTEGER NOT NULL CHECK (version > 0),
            limit_cents INTEGER NOT NULL CHECK (limit_cents > 0),
            PRIMARY KEY (book, effective), UNIQUE (book, version)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS finance_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            book TEXT NOT NULL, month TEXT NOT NULL,
            revision INTEGER NOT NULL CHECK (revision > 0),
            digest TEXT NOT NULL, payload TEXT NOT NULL,
            UNIQUE (book, month, revision)
        )
    """)


def _check_book(book: str) -> None:
    if not isinstance(book, str) or not book or book != book.strip() or "\x00" in book:
        raise ValueError("账套不能为空或包含首尾空白、空字符")


def _check_month(month: str) -> None:
    if (
        not isinstance(month, str)
        or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month)
        or month.startswith("0000")
    ):
        raise ValueError("月份必须是有效的 YYYY-MM")


def _positive(value: int) -> bool:
    return type(value) is int and 0 < value < 2**63


def add_rule(db: sqlite3.Connection, book: str, effective: str, limit_cents: int) -> int:
    _check_book(book)
    _check_month(effective)
    if not _positive(limit_cents):
        raise ValueError("净薪上限必须是有效的正整数分")
    try:
        row = db.execute(
            """INSERT INTO finance_pay_rules (book, effective, version, limit_cents)
               SELECT ?, ?, COALESCE(MAX(version), 0) + 1, ?
               FROM finance_pay_rules WHERE book = ? RETURNING version""",
            (book, effective, limit_cents, book),
        ).fetchone()
    except sqlite3.IntegrityError as exc:
        raise ValueError("该账套的生效月份已有规则，禁止覆盖") from exc
    return int(row[0])


def rule_for(db: sqlite3.Connection, book: str, month: str) -> tuple[int, int | None]:
    _check_book(book)
    _check_month(month)
    row = db.execute(
        """SELECT version, limit_cents FROM finance_pay_rules
           WHERE book = ? AND effective <= ? ORDER BY effective DESC LIMIT 1""",
        (book, month),
    ).fetchone()
    if row is None:
        return 0, None
    if not _positive(row[0]) or not _positive(row[1]):
        raise ValueError("净薪规则数据无效")
    return row[0], row[1]


def _encode(payload: dict[str, Any]) -> tuple[str, str]:
    if not isinstance(payload, dict):
        raise ValueError("批次内容必须是 JSON 对象")
    try:
        raw = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        if json.loads(raw) != payload:
            raise ValueError
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("批次内容无法转换为有效 JSON") from exc
    return raw, digest


def _read(row: tuple[Any, ...]) -> dict[str, Any]:
    key, book, month, revision, digest, raw, current = row
    _check_book(book)
    _check_month(month)
    if not _positive(key) or not _positive(revision) or not isinstance(raw, str):
        raise ValueError("批次记录无效")
    try:
        payload = json.loads(raw)
        if _encode(payload) != (raw, digest):
            raise ValueError
    except (ValueError, RecursionError) as exc:
        raise ValueError("批次内容或摘要校验失败") from exc
    return {
        "id": key,
        "book": book,
        "month": month,
        "revision": revision,
        "digest": digest,
        "payload": payload,
        "current": bool(current),
    }


def get_batch(db: sqlite3.Connection, book: str, batch_id: int) -> dict[str, Any]:
    _check_book(book)
    if not _positive(batch_id):
        raise ValueError("批次编号无效")
    row = db.execute(
        """SELECT id, book, month, revision, digest, payload, NOT EXISTS (
               SELECT 1 FROM finance_batches n
               WHERE n.book = b.book AND n.month = b.month AND n.revision > b.revision
           ) FROM finance_batches b WHERE book = ? AND id = ?""",
        (book, batch_id),
    ).fetchone()
    if row is None:
        raise ValueError("批次不存在")
    return _read(row)


def current_batch(db: sqlite3.Connection, book: str, month: str) -> dict[str, Any] | None:
    _check_book(book)
    _check_month(month)
    row = db.execute(
        """SELECT id, book, month, revision, digest, payload, 1 FROM finance_batches
           WHERE book = ? AND month = ? ORDER BY revision DESC LIMIT 1""",
        (book, month),
    ).fetchone()
    return None if row is None else _read(row)


def save_batch(
    db: sqlite3.Connection, book: str, month: str, payload: dict[str, Any]
) -> tuple[int, bool]:
    old = current_batch(db, book, month)
    raw, digest = _encode(payload)
    if old and old["digest"] == digest:
        return old["id"], False
    revision = old["revision"] + 1 if old else 1
    row = db.execute(
        """INSERT INTO finance_batches (book, month, revision, digest, payload)
           VALUES (?, ?, ?, ?, ?) RETURNING id""",
        (book, month, revision, digest, raw),
    ).fetchone()
    return int(row[0]), True
