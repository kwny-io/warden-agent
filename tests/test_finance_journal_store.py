from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from sqlite3 import Connection, connect
from threading import Barrier
from typing import Any
from uuid import uuid4

import pytest

from warden_agent.finance import journal_store as j

DAY = "2025-12-31"
DEC = "2025-12"
JAN = "2026-01"


@pytest.fixture
def db() -> Iterator[Connection]:
    with closing(connect(":memory:")) as conn:
        conn.execute("BEGIN IMMEDIATE")
        j.init_journal(conn)
        j.init_journal(conn)
        yield conn


def _lines(cents: int = 12345) -> list[dict[str, Any]]:
    return [
        {"account": "工资", "kind": "费用", "debit": cents, "credit": 0},
        {"account": "应付", "kind": "负债", "debit": 0, "credit": cents},
    ]


def _post(
    db: Connection, day: str = DAY, number: str = "1", source: str = "A", book: str = "甲"
) -> tuple[int, bool]:
    return j.post_voucher(db, book, day, number, _lines(), source)


@pytest.mark.parametrize("bad", [-1, 0, True, 1.0, "10", None, 2**63])
def test_amounts(db: Connection, bad: int) -> None:
    with pytest.raises(ValueError):
        j.post_voucher(db, "甲", DAY, "1", _lines(bad), "A")
    assert j.months(db, "甲") == []


@pytest.mark.parametrize(
    "change",
    [
        {"debit": 1},
        {"credit": 1},
        {"extra": 1},
        {"kind": "其他"},
        {"account": "应付", "kind": "负债"},
        {"account": "应付"},
        {"account": ""},
    ],
)
def test_bad_lines(db: Connection, change: dict[str, Any]) -> None:
    lines = _lines()
    lines[0].update(change)
    with pytest.raises(ValueError):
        j.post_voucher(db, "甲", DAY, "1", lines, "A")


@pytest.mark.parametrize("day", ["2025-02-29", "20250101", "2025-1-01", "2025-13-01"])
def test_date(db: Connection, day: str) -> None:
    with pytest.raises(ValueError, match="日期"):
        _post(db, day)


def test_post(db: Connection) -> None:
    key, created = _post(db)
    assert created
    reordered = [dict(reversed(list(row.items()))) for row in _lines()]
    assert j.post_voucher(db, "甲", DAY, "1", reordered, "A") == (key, False)
    with pytest.raises(ValueError, match="来源"):
        _post(db, "2026-01-01")
    with pytest.raises(ValueError, match="凭证号"):
        _post(db, "2025-12-01", source="B")
    assert _post(db, "2026-01-01", source="B")[1]
    first, _ = _post(db, "2025-12-01", "2", "C")
    last, _ = _post(db, DAY, "3", "D")
    items = j.vouchers(db, "甲", DEC)
    assert [item["id"] for item in items] == [first, key, last]
    assert set(items[1]) == {"id", "book", "day", "number", "lines", "source", "digest"}
    assert items[1]["lines"] == _lines()
    assert j.months(db, "甲") == [DEC, JAN]
    assert j.vouchers(db, "乙", DEC) == []


def test_categories(db: Connection) -> None:
    _post(db)
    lines = _lines()
    lines[0]["kind"] = "成本"
    with pytest.raises(ValueError, match="科目类别"):
        j.post_voucher(db, "甲", "2026-01-01", "1", lines, "B")
    assert j.post_voucher(db, "乙", DAY, "1", lines, "A")[1]


def test_close(db: Connection) -> None:
    _post(db, "2026-01-02", source="B")
    _post(db)
    assert j.closed_through(db, "甲") is None
    with pytest.raises(ValueError, match="空月"):
        j.close_month(db, "甲", "2025-11")
    with pytest.raises(ValueError, match="更早"):
        j.close_month(db, "甲", JAN)
    digest = j.close_month(db, "甲", DEC)
    assert len(digest) == 64
    assert j.closed_through(db, "甲") == DEC
    assert j.close_month(db, "甲", DEC) == digest
    assert _post(db, "2026-01-03", "2", "C")[1]
    j.close_month(db, "甲", JAN)
    assert j.close_month(db, "甲", DEC) == digest
    assert j.closed_through(db, "甲") == JAN
    for day in ("2024-02-29", DAY, "2026-01-15"):
        with pytest.raises(ValueError, match="已结账"):
            _post(db, day, "9", "D")
    assert _post(db, "2026-02-01", source="E")[1]
    assert _post(db, book="乙")[1]
    assert j.closed_through(db, "乙") is None
    assert j.close_month(db, "乙", DEC) != digest
    assert j.closed_through(db, "乙") == DEC
    assert j.closed_through(db, "甲") == JAN


def test_rollback(db: Connection) -> None:
    db.commit()
    db.execute("BEGIN IMMEDIATE")
    _post(db)
    j.close_month(db, "甲", DEC)
    j.init_journal(db)
    assert db.in_transaction
    db.rollback()
    assert j.closed_through(db, "甲") is None
    assert j.months(db, "甲") == []
    assert db.execute("SELECT COUNT(*) FROM finance_accounts").fetchone() == (0,)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE finance_vouchers SET lines='[]'",
        "UPDATE finance_vouchers SET digest='x'",
        "UPDATE finance_vouchers SET number='2'",
        "UPDATE finance_vouchers SET id=42",
        "DELETE FROM finance_vouchers",
        "DELETE FROM finance_closures",
        "DELETE FROM finance_closure_heads",
    ],
)
def test_tampering(db: Connection, sql: str) -> None:
    _post(db)
    j.close_month(db, "甲", DEC)
    db.execute(sql)
    with pytest.raises(ValueError, match="校验"):
        j.vouchers(db, "甲", DEC)
    with pytest.raises(ValueError, match="校验"):
        j.close_month(db, "甲", DEC)


def test_open_integrity(db: Connection) -> None:
    _post(db)
    db.execute("UPDATE finance_vouchers SET lines='{}'")
    with pytest.raises(ValueError, match="校验"):
        _post(db)
    with pytest.raises(ValueError, match="校验"):
        j.vouchers(db, "甲", DEC)
    with pytest.raises(ValueError, match="校验"):
        j.close_month(db, "甲", DEC)
    assert j.closed_through(db, "甲") is None


def test_concurrent() -> None:
    uri = f"file:/journal-{uuid4().hex}?vfs=memdb"
    ready = Barrier(2, timeout=10)

    def post() -> tuple[int, bool]:
        with closing(connect(uri, uri=True)) as db:
            ready.wait()
            db.execute("BEGIN IMMEDIATE")
            result = _post(db)
            db.commit()
            return result

    with closing(connect(uri, uri=True)) as db:
        j.init_journal(db)
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(post) for _ in range(2)]
            results = [task.result(timeout=10) for task in tasks]
        assert sorted(results) == [(1, False), (1, True)]
        assert len(j.vouchers(db, "甲", DEC)) == 1
