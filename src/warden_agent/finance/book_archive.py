"""按凭证审计序号保存台账版本。公开操作日志只包含档案摘要。"""

import json
import sqlite3
from typing import Any

from warden_agent.finance.journal_controls import journal_audit
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.journal_store import _hash, _json

type Data = dict[str, Any]
_ACTIONS = {
    "policy": "book_policy",
    "audit": "audit_snapshot",
    "case": "case_event",
    "model": "book_policy",
    "bank": "bank_save",
}


def _action(kind: str) -> str:
    return _ACTIONS.get(kind, "book_save")


def archive(journal: Journal, month: str, record: Data) -> int:
    action = _action(record["kind"])
    _, digest, _ = journal._checked(month)
    journal._record(month, digest, action, evidence=_hash(record))
    db, book = journal.db, journal.book
    seq = db.execute(
        "SELECT seq FROM finance_journal_audit_heads WHERE book=?", (book,)
    ).fetchone()[0]
    db.execute(
        "INSERT INTO finance_book_archives(book,seq,payload) VALUES (?,?,?)",
        (book, seq, _json(record)),
    )
    return int(seq)


def archives(db: sqlite3.Connection, book: str) -> dict[int, Data]:
    return _archives(db, book, journal_audit(db, book))


def _archives(db: sqlite3.Connection, book: str, events: list[Data]) -> dict[int, Data]:
    expected = {e["seq"]: e for e in events if e["action"] in {"book_save", *_ACTIONS.values()}}
    # 兼容未启用此功能的旧版只读备份，同时识别整表丢失。
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "finance_book_archives" not in tables:
        if expected:
            raise ValueError("缺少业务档案表")
        return {}
    result: dict[int, Data] = {}
    for seq, raw in db.execute(
        "SELECT seq,payload FROM finance_book_archives WHERE book=? ORDER BY seq", (book,)
    ):
        event = expected.pop(seq, None)
        item = json.loads(raw)
        if (
            not event
            or not isinstance(item, dict)
            or item.get("book") != book
            or event.get("evidence") != _hash(item)
            or raw != _json(item)
            or not isinstance(item.get("kind"), str)
            or _action(item["kind"]) != event["action"]
            or (
                item["kind"] in {"case", "audit", "model", "bank"}
                and (item.get("actor"), item.get("role")) != (event["actor"], event["role"])
            )
        ):
            raise ValueError("业务档案与审计记录不一致")
        result[seq] = item
    if expected:
        raise ValueError("业务档案版本丢失")
    return result


def latest(records: dict[int, Data], kind: str) -> Data | None:
    return next((r for r in reversed(records.values()) if r["kind"] == kind), None)
