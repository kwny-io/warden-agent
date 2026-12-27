import sqlite3
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from warden_agent.finance import journal_controls as controls
from warden_agent.finance import journal_store as store
from warden_agent.finance import verified_history as vh

A = "2025-12"
B = "2026-01"
C = "2026-03"
BOOK = "一账套"


@pytest.fixture
def db() -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(":memory:", isolation_level=None)) as conn:
        store.init_journal(conn)
        controls.init_journal_controls(conn)
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def _post(
    db: sqlite3.Connection,
    month: str,
    book: str = BOOK,
    *,
    number: str = "1",
    day: str = "15",
    audit: bool = True,
) -> str:
    lines: list[dict[str, Any]] = [
        {"account": "存款", "kind": "资产", "debit": 101, "credit": 0},
        {"account": "服务", "kind": "收入", "debit": 0, "credit": 101},
    ]
    store.post_voucher(db, book, f"{month}-{day}", number, lines, f"{month}:{number}")
    digest = store._hash(store.vouchers(db, book, month))
    if audit:
        controls.record_journal(db, book, month, digest, "甲", "maker", "post")
    return digest


def _close(db: sqlite3.Connection, month: str, digest: str, *, seal: bool = True) -> None:
    controls.record_journal(db, BOOK, month, digest, "甲", "maker", "request_close")
    controls.record_journal(db, BOOK, month, digest, "乙", "reviewer", "close")
    if seal:
        assert store.close_month(db, BOOK, month) == digest


@pytest.mark.parametrize("size", [1, 12, 36])
def test_trace(db: sqlite3.Connection, size: int) -> None:
    periods = [f"{2022 + i // 12:04}-{i % 12 + 1:02}" for i in range(size)]
    for i, month in enumerate(periods):
        digest = _post(db, month)
        if i < size // 2:
            _close(db, month, digest)
        controls.record_journal(db, BOOK, month, digest, "丙", "auditor", "scan", evidence="a" * 64)
    expected = {m: store.vouchers(db, BOOK, m) for m in periods}
    statements: list[str] = []
    db.set_trace_callback(statements.append)
    try:
        result = vh.verified_history(db, BOOK)
    finally:
        db.set_trace_callback(None)
    assert result == expected
    assert list(result) == periods
    sql = [" ".join(q.upper().split()) for q in statements]
    assert sum("FROM FINANCE_JOURNAL_AUDIT_LOG " in q for q in sql) == 1
    assert sum("FROM FINANCE_JOURNAL_EVIDENCE " in q for q in sql) == 1
    assert sum("FROM FINANCE_VOUCHERS " in q for q in sql) == 2
    assert sum("FROM FINANCE_CLOSURES " in q for q in sql) == 1


def test_cutoff_order_and_isolation(db: sqlite3.Connection) -> None:
    assert vh.verified_history(db, BOOK) == {}
    _post(db, C)
    _post(db, B)
    _post(db, A)
    _post(db, B, number="2", day="03")
    _post(db, B, number="3", day="03")
    _post(db, A, "二账套")
    _post(db, "2024-06", "二账套")
    result = vh.verified_history(db, BOOK, B)
    assert list(result) == [A, B]
    assert [row["number"] for row in result[B]] == ["2", "3", "1"]
    assert all(r["book"] == BOOK for rows in result.values() for r in rows)
    assert vh.verified_history(db, BOOK, "2025-11") == {}
    assert vh.verified_history(db, BOOK, "2026-02") == result
    assert list(vh.verified_history(db, "二账套")) == ["2024-06", A]


def test_no_stale_result(db: sqlite3.Connection) -> None:
    digest = _post(db, A)
    controls.record_journal(db, BOOK, A, digest, "甲", "maker", "request_close")
    old = vh.verified_history(db, BOOK)
    old[A][0]["lines"].clear()
    digest = _post(db, A, number="2")
    controls.record_journal(db, BOOK, A, digest, "丙", "auditor", "report")
    current = vh.verified_history(db, BOOK)
    assert len(current[A]) == 2
    assert len(current[A][0]["lines"]) == 2
    assert db.in_transaction
    db.rollback()
    assert vh.verified_history(db, BOOK) == {}
    assert not db.in_transaction


@pytest.mark.parametrize("cutoff", ["", "2026-00", "2026-1", "0000-01", "2026-13"])
def test_bad_cutoff(db: sqlite3.Connection, cutoff: str) -> None:
    with pytest.raises(ValueError):
        vh.verified_history(db, BOOK, cutoff)


def test_no_dirty_reads(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA read_uncommitted=ON")
    with pytest.raises(ValueError, match="未提交"):
        vh.verified_history(db, BOOK)
    assert db.in_transaction


def test_deleted_future_month(db: sqlite3.Connection) -> None:
    _post(db, A)
    _post(db, C)
    db.execute("DELETE FROM finance_vouchers WHERE month=?", (C,))
    with pytest.raises(ValueError, match="入账审计"):
        vh.verified_history(db, BOOK, A)


def test_unposted_month(db: sqlite3.Connection) -> None:
    _post(db, A, audit=False)
    with pytest.raises(ValueError, match="入账审计"):
        vh.verified_history(db, BOOK)


def test_unlogged_change(db: sqlite3.Connection) -> None:
    _post(db, A)
    _post(db, A, number="2", audit=False)
    with pytest.raises(ValueError, match="凭证集摘要"):
        vh.verified_history(db, BOOK)


@pytest.mark.parametrize("sealed", [False, True])
def test_lock_mismatch(db: sqlite3.Connection, sealed: bool) -> None:
    digest = _post(db, A)
    if sealed:
        store.close_month(db, BOOK, A)
    else:
        _close(db, A, digest, seal=False)
    with pytest.raises(ValueError, match="锁定月份"):
        vh.verified_history(db, BOOK)


def test_future_open_rows_excluded(db: sqlite3.Connection) -> None:
    _post(db, A)
    _post(db, C)
    db.execute("UPDATE finance_vouchers SET digest='x' WHERE month=?", (C,))
    assert list(vh.verified_history(db, BOOK, A)) == [A]
    with pytest.raises(ValueError, match="凭证内容"):
        vh.verified_history(db, BOOK)


def test_future_closed_month_still_checked(db: sqlite3.Connection) -> None:
    _close(db, A, _post(db, A))
    _close(db, B, _post(db, B))
    db.execute("UPDATE finance_vouchers SET id=99 WHERE month=?", (B,))
    with pytest.raises(ValueError, match="已结月份凭证集合"):
        vh.verified_history(db, BOOK, A)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE finance_journal_audit_log SET actor='丁' WHERE book=?",
        "DELETE FROM finance_journal_audit_heads WHERE book=?",
        "DELETE FROM finance_journal_evidence WHERE book=?",
        "DELETE FROM finance_closure_heads WHERE book=?",
        "DELETE FROM finance_vouchers WHERE book=?",
    ],
)
def test_corruption(db: sqlite3.Connection, sql: str) -> None:
    digest = _post(db, A)
    _close(db, A, digest)
    controls.record_journal(db, BOOK, A, digest, "丙", "auditor", "scan", evidence="1" * 64)
    _post(db, A, "二账套")
    db.execute(sql, (BOOK,))
    db.commit()
    with pytest.raises(ValueError):
        vh.verified_history(db, BOOK)
    assert not db.in_transaction
    assert list(vh.verified_history(db, "二账套")) == [A]


def test_readonly_snapshot(db: sqlite3.Connection) -> None:
    _post(db, B)
    db.commit()
    db.execute("PRAGMA query_only=ON")
    assert list(vh.verified_history(db, BOOK)) == [B]
    assert not db.in_transaction
    with pytest.raises(ValueError, match="账套"):
        vh.verified_history(db, " ")
    assert not db.in_transaction
