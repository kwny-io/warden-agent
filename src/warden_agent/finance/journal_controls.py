"""月度凭证集复核。身份、账套范围、真实凭证摘要和事务边界由调用方保障。

从每个账套校验后的审计日志推导状态。同库链头可发现单独截断日志，不能
防止有整库写权限者重建链头和日志或回滚整库。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any

_ACTIONS = {
    "maker": {
        "post",
        "request_close",
        "review",
        "report",
        "erp_preview",
        "erp_import",
        "book_preview",
        "book_save",
        "case_event",
    },
    "reviewer": {
        "close",
        "book_review",
        "book_policy",
        "bank_save",
        "audit_snapshot",
        "case_event",
        "review",
        "report",
        "audit",
        "erp_preview",
        "scan",
        "risks",
        "risk_history",
        "forecast",
    },
    "auditor": {
        "report",
        "audit",
        "scan",
        "risks",
        "risk_history",
        "feedback",
        "forecast",
        "audit_snapshot",
        "case_event",
    },
}
_GENESIS = "0" * 64


def init_journal_controls(db: sqlite3.Connection) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS finance_journal_audit_log (
            book TEXT NOT NULL, seq INTEGER NOT NULL, month TEXT NOT NULL,
            digest TEXT NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL,
            action TEXT NOT NULL, at TEXT NOT NULL, prev_hash TEXT NOT NULL,
            hash TEXT NOT NULL, PRIMARY KEY (book, seq)
        )"""
    )
    # 业务快照只与同一账套的保存或规则发布事件关联，公开审计仅列出摘要。
    db.execute(
        """CREATE TABLE IF NOT EXISTS finance_book_archives (
            book TEXT NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(book, seq)
        )"""
    )
    # 附加证据单独保存，已有月结事件仍使用原摘要格式。
    db.execute(
        """CREATE TABLE IF NOT EXISTS finance_journal_evidence (
            book TEXT NOT NULL, seq INTEGER NOT NULL, evidence TEXT NOT NULL,
            PRIMARY KEY(book, seq)
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS finance_journal_audit_heads (
            book TEXT PRIMARY KEY NOT NULL, seq INTEGER NOT NULL, hash TEXT NOT NULL
        )"""
    )


def authorize_journal(role: str, action: str) -> None:
    if (
        not isinstance(role, str)
        or not isinstance(action, str)
        or action not in _ACTIONS.get(role, set())
    ):
        raise PermissionError("该角色无权执行此凭证操作")


def _check_text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value or value.strip() != value or not value.isprintable():
        raise ValueError(f"{name}不能为空或包含首尾空白、控制字符")


def _check_period(month: str, digest: str) -> None:
    if (
        not isinstance(month, str)
        or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month)
        or month.startswith("0000")
    ):
        raise ValueError("月份必须是有效的 YYYY-MM")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("凭证集摘要必须是 64 位小写十六进制 SHA256")


def _hash(fields: tuple[Any, ...]) -> str:
    try:
        data = json.dumps(fields, separators=(",", ":")).encode("utf-8")
    except TypeError as exc:
        raise ValueError("凭证审计链字段类型异常") from exc
    return hashlib.sha256(data).hexdigest()


def journal_audit(db: sqlite3.Connection, book: str) -> list[dict[str, Any]]:
    """校验整个账套后按序返回元数据。对外查询由服务先做权限检查及留痕。"""
    _check_text(book, "账套")
    rows = db.execute(
        """SELECT book, seq, month, digest, actor, role, action, at, prev_hash, hash
           FROM finance_journal_audit_log WHERE book = ? ORDER BY seq""",
        (book,),
    )
    # 只读验证也支持添加附加证据表之前的历史快照。新事件缺证据会在摘要比对时失败。
    evidence = {}
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='finance_journal_evidence'"
    ).fetchone():
        evidence = dict(
            db.execute("SELECT seq, evidence FROM finance_journal_evidence WHERE book=?", (book,))
        )
    columns = [column[0] for column in rows.description]
    previous = _GENESIS
    events: list[dict[str, Any]] = []
    for seq, row in enumerate(rows, 1):
        event = dict(zip(columns, row, strict=True))
        fields = tuple(row)[:-1]
        if seq in evidence:
            event["evidence"] = evidence.pop(seq)
            fields += (event["evidence"],)
        if event["seq"] != seq or event["prev_hash"] != previous or event["hash"] != _hash(fields):
            raise ValueError(f"凭证审计链校验失败，序号 {seq}")
        events.append(event)
        previous = event["hash"]
    head = db.execute(
        "SELECT seq, hash FROM finance_journal_audit_heads WHERE book = ?", (book,)
    ).fetchone()
    expected = (len(events), previous) if events else None
    if evidence or (tuple(head) if head is not None else None) != expected:
        raise ValueError("凭证审计链头与日志不一致")
    return events


def _latest(events: list[dict[str, Any]], month: str) -> dict[str, Any] | None:
    # 每笔 post 都重置申请，不能因新旧凭证摘要恰好相同而复用旧审批。
    for event in reversed(events):
        if event["month"] == month and event["action"] in {"post", "request_close", "close"}:
            return event
    return None


def _status(latest: dict[str, Any] | None, digest: str) -> str:
    if latest is None:
        return "open"
    if latest["digest"] != digest:
        raise ValueError("当月凭证集摘要与最新提交不一致")
    if latest["action"] == "close":
        return "closed"
    if latest["action"] == "request_close":
        return "requested"
    return "open"


def journal_status(
    db: sqlite3.Connection, book: str, month: str, digest: str, *, require_post: bool = False
) -> str:
    _check_period(month, digest)
    events = journal_audit(db, book)
    status = _status(_latest(events, month), digest)
    if require_post and not any(e["month"] == month and e["action"] == "post" for e in events):
        raise ValueError("凭证缺少对应的入账审计记录")
    return status


def record_journal(
    db: sqlite3.Connection,
    book: str,
    month: str,
    digest: str,
    actor: str,
    role: str,
    action: str,
    *,
    evidence: str = "",
) -> str:
    """登记一次有效操作。调用方需在同一写事务中同步维护凭证、复核和审计。"""
    authorize_journal(role, action)
    _check_text(actor, "操作人")
    _check_period(month, digest)
    events = journal_audit(db, book)
    latest = _latest(events, month)
    if action == "post":
        if latest is not None and latest["action"] == "close":
            raise ValueError("已结账月份不能再提交凭证")
        status = "open"
    else:
        status = _status(latest, digest)
        if action == "request_close":
            if latest is None:
                raise ValueError("本月尚未提交凭证，不能申请结账")
            if status != "open":
                raise ValueError("已申请或已结账的月份不能重复申请")
            status = "requested"
        elif action == "close":
            if latest is None or status != "requested":
                raise ValueError("本月没有待复核的结账申请")
            if actor == latest["actor"]:
                raise PermissionError("申请人不能复核自己的结账申请")
            status = "closed"

    seq = len(events) + 1
    previous = events[-1]["hash"] if events else _GENESIS
    fields = (
        book,
        seq,
        month,
        digest,
        actor,
        role,
        action,
        datetime.now(UTC).isoformat(),
        previous,
    )
    if evidence:
        _check_period(month, evidence)
        db.execute(
            "INSERT INTO finance_journal_evidence(book,seq,evidence) VALUES(?,?,?)",
            (book, seq, evidence),
        )
    checksum = _hash((*fields, evidence) if evidence else fields)
    db.execute(
        """INSERT INTO finance_journal_audit_log
           (book, seq, month, digest, actor, role, action, at, prev_hash, hash)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (*fields, checksum),
    )
    db.execute(
        """INSERT INTO finance_journal_audit_heads (book, seq, hash) VALUES (?, ?, ?)
           ON CONFLICT (book) DO UPDATE SET seq = excluded.seq, hash = excluded.hash""",
        (book, seq, checksum),
    )
    return status
