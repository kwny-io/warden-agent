"""财务批次的权限、审批与审计。调用方负责认证、账套授权和 BEGIN IMMEDIATE 事务。

可信服务须从真实批次读取摘要、版本有效性及问题数。审批状态只从校验后的日志
推导。同库链头可检测单独删改日志，不能防止同时重写整条链和链头或回滚整库。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from typing import Any

_ACTIONS = {
    "maker": {"submit", "view", "replay"},
    "reviewer": {"approve", "view", "export", "audit", "reconcile", "rule", "replay"},
    "auditor": {"audit"},
}
_GENESIS = "0" * 64


def init_controls(db: sqlite3.Connection) -> None:
    """只初始化表，不改变调用方的事务边界。"""
    db.execute(
        """CREATE TABLE IF NOT EXISTS finance_audit_log (
            book TEXT NOT NULL, seq INTEGER NOT NULL, batch_id INTEGER NOT NULL,
            digest TEXT NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL,
            action TEXT NOT NULL, current INTEGER NOT NULL, issues INTEGER NOT NULL,
            evidence TEXT NOT NULL, at TEXT NOT NULL, prev_hash TEXT NOT NULL, hash TEXT NOT NULL,
            PRIMARY KEY (book, seq)
        )"""
    )
    db.execute(
        """CREATE TABLE IF NOT EXISTS finance_audit_heads (
            book TEXT PRIMARY KEY NOT NULL, seq INTEGER NOT NULL, hash TEXT NOT NULL
        )"""
    )


def authorize(role: str, action: str) -> None:
    if (
        not isinstance(role, str)
        or not isinstance(action, str)
        or action not in _ACTIONS.get(role, set())
    ):
        raise PermissionError("该角色无权执行此财务操作")


def _check_text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError(f"{name}不能为空或包含首尾空白")


def _check_number(value: int, minimum: int, name: str) -> None:
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError(f"{name}必须是大于等于 {minimum} 的有效整数")


def _hash(fields: tuple[Any, ...]) -> str:
    try:
        encoded = json.dumps(fields, separators=(",", ":")).encode("utf-8")
    except TypeError as exc:
        raise ValueError("财务审计链数据类型异常") from exc
    return hashlib.sha256(encoded).hexdigest()


def audit_log(db: sqlite3.Connection, book: str) -> list[dict[str, Any]]:
    """按本账套序号返回通过完整性校验的操作元数据。调用方先检查审计权限。"""
    _check_text(book, "账套")
    rows = db.execute(
        """SELECT book, seq, batch_id, digest, actor, role, action, current, issues,
                  evidence, at, prev_hash, hash
           FROM finance_audit_log WHERE book = ? ORDER BY seq""",
        (book,),
    )
    columns = [column[0] for column in rows.description]
    previous = _GENESIS
    events: list[dict[str, Any]] = []
    for seq, row in enumerate(rows, 1):
        event = dict(zip(columns, row, strict=True))
        if (
            event["seq"] != seq
            or event["prev_hash"] != previous
            or event["hash"] != _hash(tuple(row)[:-1])
        ):
            raise ValueError(f"财务审计链校验失败，序号 {seq}")
        previous = event["hash"]
        events.append(event)
    head = db.execute(
        "SELECT seq, hash FROM finance_audit_heads WHERE book = ?", (book,)
    ).fetchone()
    if head is None:
        if events:
            raise ValueError("财务审计链缺少链头")
    elif not events or tuple(head) != (len(events), previous):
        raise ValueError("财务审计链头与日志不一致")
    return events


def _state(events: list[dict[str, Any]], batch_id: int, digest: str) -> tuple[str, str | None]:
    _check_number(batch_id, 1, "批次编号")
    _check_text(digest, "批次摘要")
    status = "new"
    submitter = None
    for event in events:
        if event["batch_id"] != batch_id:
            continue
        if event["digest"] != digest:
            raise ValueError("批次摘要与原记录不一致")
        if event["action"] == "submit":
            status, submitter = "submitted", event["actor"]
        elif event["action"] == "approve":
            status = "approved"
    return status, submitter


def status_for(db: sqlite3.Connection, book: str, batch_id: int, digest: str) -> str:
    return _state(audit_log(db, book), batch_id, digest)[0]


def record_action(
    db: sqlite3.Connection,
    book: str,
    batch_id: int,
    digest: str,
    actor: str,
    role: str,
    action: str,
    *,
    current: bool,
    issues: int,
    evidence: str = "",
) -> str:
    """只记录通过授权和状态校验的操作。发生异常时由调用方回滚整个事务。"""
    authorize(role, action)
    _check_text(actor, "操作人")
    _check_number(issues, 0, "待复核问题数")
    if not isinstance(current, bool):
        raise ValueError("当前版本标记必须是布尔值")
    events = audit_log(db, book)
    # 账套级规则和查阅日志用保留编号 0，避免与任何工资批次共用状态。
    if action in {"rule", "audit"} and batch_id == 0:
        _check_number(batch_id, 0, "账套操作编号")
        _check_text(digest, "账套操作摘要")
        status, submitter = "new", None
    elif action == "rule":
        raise ValueError("规则变更只适用于整个账套")
    else:
        status, submitter = _state(events, batch_id, digest)
    if action not in {"view", "audit", "replay"} and not current:
        raise ValueError("仅允许对当前版本提交、审批、导出或对账")
    if action in {"approve", "export"} and issues:
        raise ValueError("存在待复核问题，不能审批或导出")
    if action == "submit":
        if status != "new":
            raise ValueError("同一批次不能重复提交")
        status = "submitted"
    elif action == "approve":
        if status != "submitted":
            raise ValueError("只能审批已提交且未审批的批次")
        if actor == submitter:
            raise PermissionError("提交人不能审批自己的批次")
        status = "approved"
    elif action in {"export", "reconcile"} and status != "approved":
        raise ValueError("只有已审批的批次才能导出或对账")
    if not isinstance(evidence, str) or (
        (action == "reconcile" or evidence) and not re.fullmatch(r"[0-9a-fA-F]{64}", evidence)
    ):
        raise ValueError("对账证据必须是 64 位十六进制 SHA256 摘要")

    seq = len(events) + 1
    previous = events[-1]["hash"] if events else _GENESIS
    fields = (
        book,
        seq,
        batch_id,
        digest,
        actor,
        role,
        action,
        int(current),
        issues,
        evidence,
        datetime.now(UTC).isoformat(),
        previous,
    )
    checksum = _hash(fields)
    db.execute(
        """INSERT INTO finance_audit_log
           (book, seq, batch_id, digest, actor, role, action, current, issues,
            evidence, at, prev_hash, hash)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (*fields, checksum),
    )
    db.execute(
        """INSERT INTO finance_audit_heads (book, seq, hash) VALUES (?, ?, ?)
           ON CONFLICT (book) DO UPDATE SET seq = excluded.seq, hash = excluded.hash""",
        (book, seq, checksum),
    )
    return status
