"""财务审批、账套隔离与审计完整性，使用调用方管理的内存 SQLite 事务。"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

import pytest

from warden_agent.finance.controls import (
    audit_log,
    authorize,
    init_controls,
    record_action,
    status_for,
)

EVIDENCE = "af" * 32


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    connection = sqlite3.connect(":memory:")
    try:
        init_controls(connection)
        connection.execute("BEGIN IMMEDIATE")
        yield connection
    finally:
        connection.close()


def _act(
    db: sqlite3.Connection,
    action: str,
    *,
    actor: str | None = None,
    role: str | None = None,
    book: str = "甲",
    batch_id: int = 1,
    digest: str = "v1",
    current: bool = True,
    issues: int = 0,
    evidence: str = "",
) -> str:
    role = role or {"submit": "maker", "audit": "auditor"}.get(action, "reviewer")
    return record_action(
        db,
        book,
        batch_id,
        digest,
        role if actor is None else actor,
        role,
        action,
        current=current,
        issues=issues,
        evidence=evidence,
    )


def test_role_matrix_deny_by_default(db: sqlite3.Connection) -> None:
    roles = {
        "maker": {"submit", "view"},
        "reviewer": {"approve", "view", "export", "audit", "reconcile"},
        "auditor": {"audit"},
        "admin": set(),
        "": set(),
    }
    for role, allowed in roles.items():
        for action in {"submit", "approve", "view", "export", "audit", "reconcile", "delete"}:
            if action in allowed:
                authorize(role, action)
            else:
                with pytest.raises(PermissionError):
                    authorize(role, action)
    with pytest.raises(PermissionError):
        _act(db, "view", role="auditor")
    with pytest.raises(PermissionError):
        _act(db, "submit", role="reviewer")
    assert audit_log(db, "甲") == []


def test_approved_export_and_reconcile_preserve_evidence(db: sqlite3.Connection) -> None:
    assert status_for(db, "甲", 1, "v1") == "new"
    assert _act(db, "view", role="maker") == "new"
    assert _act(db, "submit", actor="陈会计") == "submitted"
    assert _act(db, "audit", current=False) == "submitted"
    assert _act(db, "approve") == "approved"
    assert _act(db, "export") == "approved"
    assert _act(db, "reconcile", issues=2, evidence=EVIDENCE) == "approved"
    assert _act(db, "view", current=False) == "approved"
    assert status_for(db, "甲", 1, "v1") == "approved"
    events = audit_log(db, "甲")
    assert [row["seq"] for row in events] == list(range(1, 8))
    assert [row["action"] for row in events] == [
        "view",
        "submit",
        "audit",
        "approve",
        "export",
        "reconcile",
        "view",
    ]
    assert events[1]["actor"] == "陈会计"
    assert events[1]["evidence"] == ""
    assert events[5]["evidence"] == EVIDENCE
    assert events[5]["issues"] == 2
    assert events[5]["prev_hash"] == events[4]["hash"]
    assert set(events[5]) == {
        "book",
        "seq",
        "batch_id",
        "digest",
        "actor",
        "role",
        "action",
        "current",
        "issues",
        "evidence",
        "at",
        "prev_hash",
        "hash",
    }


def test_reject_self_approval_repeats_and_out_of_order(db: sqlite3.Connection) -> None:
    with pytest.raises(ValueError):
        _act(db, "approve")
    _act(db, "submit", actor="会计甲")
    with pytest.raises(PermissionError):
        _act(db, "approve", actor="会计甲")
    with pytest.raises(ValueError):
        _act(db, "submit", actor="会计乙")
    with pytest.raises(ValueError):
        _act(db, "export")
    with pytest.raises(ValueError):
        _act(db, "reconcile", evidence=EVIDENCE)
    _act(db, "approve")
    with pytest.raises(ValueError):
        _act(db, "approve")
    with pytest.raises(ValueError):
        _act(db, "submit")
    assert [e["action"] for e in audit_log(db, "甲")] == ["submit", "approve"]


def test_current_version_and_issue_gates(db: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="当前版本"):
        _act(db, "submit", current=False)
    assert _act(db, "submit", issues=2) == "submitted"
    with pytest.raises(ValueError, match="待复核"):
        _act(db, "approve", issues=2)
    with pytest.raises(ValueError, match="当前版本"):
        _act(db, "approve", current=False)
    _act(db, "approve")
    with pytest.raises(ValueError, match="当前版本"):
        _act(db, "export", current=False)
    with pytest.raises(ValueError, match="当前版本"):
        _act(db, "reconcile", current=False, evidence=EVIDENCE)
    with pytest.raises(ValueError, match="待复核"):
        _act(db, "export", issues=1)
    assert [e["issues"] for e in audit_log(db, "甲")] == [2, 0]


def test_book_batch_and_digest_are_bound(db: sqlite3.Connection) -> None:
    _act(db, "submit")
    assert status_for(db, "乙", 1, "v1") == "new"
    assert status_for(db, "甲", 2, "v1") == "new"
    with pytest.raises(ValueError):
        _act(db, "approve", book="乙")
    with pytest.raises(ValueError):
        _act(db, "approve", batch_id=2)
    with pytest.raises(ValueError, match="摘要"):
        _act(db, "approve", digest="v2")
    with pytest.raises(ValueError, match="摘要"):
        _act(db, "submit", digest="v2")
    _act(db, "approve")
    with pytest.raises(ValueError, match="摘要"):
        _act(db, "export", digest="v2")
    with pytest.raises(ValueError, match="摘要"):
        status_for(db, "甲", 1, "v2")
    assert _act(db, "submit", book="乙", digest="v2") == "submitted"
    assert _act(db, "submit", batch_id=2, digest="v2") == "submitted"
    assert [row["batch_id"] for row in audit_log(db, "甲")] == [1, 1, 2]
    assert [row["seq"] for row in audit_log(db, "乙")] == [1]


@pytest.mark.parametrize("invalid", ["", "工资明细", "a" * 63, "g" * 64])
def test_reconcile_requires_sha256(db: sqlite3.Connection, invalid: str) -> None:
    _act(db, "submit")
    _act(db, "approve")
    with pytest.raises(ValueError, match="SHA256"):
        _act(db, "reconcile", evidence=invalid)
    assert len(audit_log(db, "甲")) == 2


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE finance_audit_log SET actor='旁人' WHERE seq=1",
        "UPDATE finance_audit_log SET evidence='' WHERE seq=3",
        "UPDATE finance_audit_log SET issues=10 WHERE seq=2",
        "UPDATE finance_audit_log SET prev_hash='x' WHERE seq=2",
        "UPDATE finance_audit_log SET digest=X'41' WHERE seq=1",
        "DELETE FROM finance_audit_log WHERE seq=2",
        "DELETE FROM finance_audit_log WHERE seq=3",
        "DELETE FROM finance_audit_log",
        "UPDATE finance_audit_heads SET hash='x'",
        "DELETE FROM finance_audit_heads",
    ],
)
def test_tampering_stops_every_action_in_affected_book(db: sqlite3.Connection, change: str) -> None:
    _act(db, "submit")
    _act(db, "approve")
    _act(db, "reconcile", evidence=EVIDENCE)
    db.execute(change)
    with pytest.raises(ValueError, match="审计链"):
        audit_log(db, "甲")
    with pytest.raises(ValueError, match="审计链"):
        status_for(db, "甲", 1, "v1")
    for action in ("submit", "view", "approve", "export", "audit", "reconcile"):
        with pytest.raises(ValueError, match="审计链"):
            _act(db, action, evidence=EVIDENCE)
    assert _act(db, "submit", book="乙") == "submitted"


def test_invalid_metadata_not_written(db: sqlite3.Connection) -> None:
    with pytest.raises(ValueError):
        _act(db, "submit", issues=-1)
    with pytest.raises(ValueError):
        _act(db, "submit", issues=False)
    with pytest.raises(ValueError):
        _act(db, "submit", batch_id=0)
    with pytest.raises(ValueError):
        _act(db, "submit", actor=" ")
    with pytest.raises(ValueError):
        _act(db, "submit", digest="")
    with pytest.raises(ValueError):
        _act(db, "submit", book=" 甲")
    assert audit_log(db, "甲") == []


def test_caller_owns_transaction_and_schema_is_idempotent(db: sqlite3.Connection) -> None:
    _act(db, "submit")
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    _act(db, "approve")
    init_controls(db)
    assert db.in_transaction
    assert status_for(db, "甲", 1, "v1") == "approved"
    db.rollback()
    assert status_for(db, "甲", 1, "v1") == "submitted"
    assert len(audit_log(db, "甲")) == 1
