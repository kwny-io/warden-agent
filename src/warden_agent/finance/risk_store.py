"""持续审计发现项。调用方负责认证、账套授权和 BEGIN IMMEDIATE 事务。

每次扫描保存快照，反馈追加为事件。分账套、分月校验日志和同库链头。
这能发现意外改写和单独截断日志，不能防止整库回滚或同时重写链和链头。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict, deque
from datetime import UTC, datetime
from typing import Any

Row = dict[str, Any]
_DECISIONS = ("confirmed", "normal", "false_positive")


def init_risks(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS finance_risk_events (
            book TEXT NOT NULL, month TEXT NOT NULL, seq INTEGER NOT NULL,
            payload TEXT NOT NULL, hash TEXT NOT NULL, PRIMARY KEY (book, month, seq)
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS finance_risk_heads (
            book TEXT NOT NULL, month TEXT NOT NULL, seq INTEGER NOT NULL,
            hash TEXT NOT NULL, PRIMARY KEY (book, month)
        )"""
    )
    db.execute("CREATE TABLE IF NOT EXISTS finance_risk_ids (id INTEGER PRIMARY KEY AUTOINCREMENT)")


def _text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name}不能为空或包含首尾空白")


def _json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("审计数据必须是有效 JSON") from exc


def _keys(findings: list[Row]) -> list[str]:
    if not isinstance(findings, list):
        raise ValueError("发现项必须是列表")
    keys: list[str] = []
    for item in findings:
        if not isinstance(item, dict):
            raise ValueError("发现项必须是字典")
        if not isinstance(item.get("account"), str):
            raise ValueError("发现项的科目必须是字符串")
        for field in ("code", "问题"):
            _text(item.get(field, ""), field)
        voucher = item.get("voucher_id")
        if type(voucher) is not int or voucher <= 0:
            raise ValueError("凭证编号必须是正整数")
        key = _json(item)
        if json.loads(key) != item:
            raise ValueError("发现项证据必须可无损转换为 JSON")
        keys.append(key)
    return keys


def _hash(book: str, month: str, seq: int, previous: str, payload: str) -> str:
    data = _json([book, month, seq, previous, payload])
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def risk_history(db: sqlite3.Connection, book: str, month: str) -> list[Row]:
    _text(book, "账套")
    if (
        not isinstance(month, str)
        or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month)
        or month.startswith("0000")
    ):
        raise ValueError("月份必须是有效的 YYYY-MM")
    rows = db.execute(
        """SELECT seq, payload, hash FROM finance_risk_events
           WHERE book=? AND month=? ORDER BY seq""",
        (book, month),
    )
    result: list[Row] = []
    previous = ""
    for expected, (seq, payload, checksum) in enumerate(rows, 1):
        if seq != expected or _hash(book, month, seq, previous, payload) != checksum:
            raise ValueError("风险审计记录校验失败")
        result.append({"seq": seq, "hash": checksum, **json.loads(payload)})
        previous = checksum
    head = db.execute(
        "SELECT seq, hash FROM finance_risk_heads WHERE book=? AND month=?", (book, month)
    ).fetchone()
    expected_head = (len(result), previous) if result else None
    if (tuple(head) if head is not None else None) != expected_head:
        raise ValueError("风险审计记录与链头不一致")
    return result


def _append(db: sqlite3.Connection, book: str, month: str, history: list[Row], event: Row) -> None:
    seq = len(history) + 1
    previous = history[-1]["hash"] if history else ""
    payload = _json({"at": datetime.now(UTC).isoformat(), **event})
    checksum = _hash(book, month, seq, previous, payload)
    db.execute(
        "INSERT INTO finance_risk_events (book,month,seq,payload,hash) VALUES (?,?,?,?,?)",
        (book, month, seq, payload, checksum),
    )
    db.execute(
        """INSERT INTO finance_risk_heads (book,month,seq,hash) VALUES (?,?,?,?)
           ON CONFLICT(book,month) DO UPDATE SET seq=excluded.seq, hash=excluded.hash""",
        (book, month, seq, checksum),
    )


def _current(history: list[Row]) -> Row:
    items: dict[int, Row] = {}
    digest = ""
    scans = 0
    for event in history:
        if event["action"] == "scan":
            digest = event["digest"]
            items = {item["id"]: item for item in event["items"]}
            scans += 1
        else:
            item = event["item"]
            items[item["id"]] = item
    return {"digest": digest, "items": list(items.values()), "history": scans}


def list_risks(db: sqlite3.Connection, book: str, month: str) -> Row:
    return _current(risk_history(db, book, month))


def save_scan(
    db: sqlite3.Connection, book: str, month: str, digest: str, findings: list[Row]
) -> Row:
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("扫描摘要必须是 64 位小写十六进制 SHA256")
    keys = _keys(findings)
    history = risk_history(db, book, month)
    current = _current(history)
    for event in reversed(history):
        if event["action"] == "scan" and event["digest"] == digest:
            old_keys = sorted(_json(item["finding"]) for item in event["items"])
            if old_keys != sorted(keys):
                raise ValueError("相同扫描摘要的发现项不一致")
            if current["digest"] == digest:
                return current
            break

    # 仅承接上一轮仍有效的相同证据。重复证据逐个匹配，避免复用同一条反馈。
    available: dict[str, deque[Row]] = defaultdict(deque)
    for item in current["items"]:
        available[_json(item["finding"])].append(item)
    items: list[Row] = []
    for key in keys:
        if available[key]:
            items.append(available[key].popleft())
        else:
            item_id = db.execute("INSERT INTO finance_risk_ids DEFAULT VALUES").lastrowid
            items.append({"id": item_id, "status": "pending", "finding": json.loads(key)})
    event = {"action": "scan", "digest": digest, "items": items}
    _append(db, book, month, history, event)
    return {"digest": digest, "items": items, "history": current["history"] + 1}


def review_risk(
    db: sqlite3.Connection,
    book: str,
    month: str,
    item_id: int,
    actor: str,
    role: str,
    decision: str,
    note: str,
) -> Row:
    if role != "auditor":
        raise PermissionError("仅审计员可复核发现项")
    if type(item_id) is not int or item_id <= 0:
        raise ValueError("发现项编号必须是正整数")
    _text(actor, "操作人")
    if not isinstance(note, str) or not note.strip():
        raise ValueError("复核备注不能为空")
    if decision not in _DECISIONS:
        raise ValueError("复核结论无效")
    history = risk_history(db, book, month)
    current = _current(history)
    item = next((row for row in current["items"] if row["id"] == item_id), None)
    if item is None:
        raise ValueError("发现项不存在或已过期")
    if item["status"] != "pending":
        raise ValueError("发现项已复核，不能重复确认")
    reviewed = {
        **item,
        "status": decision,
        "actor": actor,
        "role": role,
        "note": note,
        "reviewed_at": datetime.now(UTC).isoformat(),
    }
    event = {"action": "review", "digest": current["digest"], "item": reviewed}
    _append(db, book, month, history, event)
    return reviewed
