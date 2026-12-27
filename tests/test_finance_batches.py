import hashlib
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from uuid import uuid4

import pytest

from warden_agent.finance import batches

DB = sqlite3.Connection
MONTH = "2026-09"


@pytest.fixture
def db() -> Iterator[DB]:
    with closing(sqlite3.connect(":memory:")) as conn:
        batches.init_batches(conn)
        conn.execute("BEGIN IMMEDIATE")
        yield conn


def test_rules(db: DB) -> None:
    assert batches.add_rule(db, "甲", MONTH, 500) == 1
    assert batches.add_rule(db, "甲", "2027-01", 600) == 2
    assert batches.add_rule(db, "甲", "2026-08", 400) == 3
    assert batches.add_rule(db, "乙", MONTH, 900) == 1
    with pytest.raises(ValueError, match="禁止覆盖"):
        batches.add_rule(db, "甲", MONTH, 800)
    assert batches.rule_for(db, "甲", "2026-07") == (0, None)
    assert batches.rule_for(db, "甲", "2026-08") == (3, 400)
    assert batches.rule_for(db, "甲", MONTH) == (1, 500)
    assert batches.rule_for(db, "甲", "2026-12") == (1, 500)
    assert batches.rule_for(db, "甲", "2027-01") == (2, 600)
    assert batches.rule_for(db, "乙", MONTH) == (1, 900)


@pytest.mark.parametrize("bad", [True, 0, -1, 2**63, 1.5, "10", None])
def test_invalid_numbers(db: DB, bad: int) -> None:
    with pytest.raises(ValueError, match="正整数分"):
        batches.add_rule(db, "甲", MONTH, bad)
    with pytest.raises(ValueError, match="编号"):
        batches.get_batch(db, "甲", bad)


@pytest.mark.parametrize("month", ["0000-01", "2026-00", "2026-13", "2026-9", "２０２６-09"])
def test_invalid_input(db: DB, month: str) -> None:
    with pytest.raises(ValueError, match="月份"):
        batches.add_rule(db, "甲", month, 1)
    with pytest.raises(ValueError, match="月份"):
        batches.save_batch(db, "甲", month, {})


def test_bad_book_or_json(db: DB) -> None:
    with pytest.raises(ValueError, match="账套"):
        batches.current_batch(db, " ", MONTH)
    with pytest.raises(ValueError, match="JSON"):
        batches.save_batch(db, "甲", MONTH, {"净薪": float("nan")})
    with pytest.raises(ValueError, match="JSON"):
        batches.save_batch(db, "甲", MONTH, {"净薪": {1: 10}})
    assert batches.current_batch(db, "甲", MONTH) is None


def test_versions(db: DB) -> None:
    data = {"净薪": 500, "员工": "甲"}
    key, created = batches.save_batch(db, "甲", MONTH, data)
    assert created
    assert batches.save_batch(db, "甲", MONTH, {"员工": "甲", "净薪": 500}) == (key, False)
    raw = '{"净薪":500,"员工":"甲"}'
    assert batches.current_batch(db, "甲", MONTH) == {
        "id": key,
        "book": "甲",
        "month": MONTH,
        "revision": 1,
        "digest": hashlib.sha256(raw.encode()).hexdigest(),
        "payload": data,
        "current": True,
    }
    assert batches.save_batch(db, "乙", MONTH, data)[1]
    assert batches.save_batch(db, "甲", "2026-10", data)[1]
    with pytest.raises(ValueError, match="不存在"):
        batches.get_batch(db, "乙", key)
    second, _ = batches.save_batch(db, "甲", MONTH, {**data, "净薪": 501})
    third, _ = batches.save_batch(db, "甲", MONTH, data)
    assert len({key, second, third}) == 3
    assert batches.get_batch(db, "甲", key)["current"] is False
    assert batches.get_batch(db, "甲", second)["payload"]["净薪"] == 501
    assert batches.get_batch(db, "甲", third)["revision"] == 3
    assert batches.current_batch(db, "甲", MONTH) == batches.get_batch(db, "甲", third)


def test_rollback(db: DB) -> None:
    batches.add_rule(db, "甲", MONTH, 100)
    batches.save_batch(db, "甲", MONTH, {"规则": 1})
    batches.init_batches(db)
    assert db.in_transaction
    db.rollback()
    assert batches.rule_for(db, "甲", MONTH) == (0, None)
    assert batches.current_batch(db, "甲", MONTH) is None


@pytest.mark.parametrize("raw", ['{"金额":2}', "[]", "{"])
def test_tampering(db: DB, raw: str) -> None:
    key, _ = batches.save_batch(db, "甲", MONTH, {"金额": 1})
    db.execute("UPDATE finance_batches SET payload = ? WHERE id = ?", (raw, key))
    with pytest.raises(ValueError, match="校验"):
        batches.get_batch(db, "甲", key)
    with pytest.raises(ValueError, match="校验"):
        batches.save_batch(db, "甲", MONTH, {"金额": 1})


def test_digest_tampering(db: DB) -> None:
    key, _ = batches.save_batch(db, "甲", MONTH, {})
    db.execute("UPDATE finance_batches SET digest = ? WHERE id = ?", ("0" * 64, key))
    with pytest.raises(ValueError, match="校验"):
        batches.current_batch(db, "甲", MONTH)


def test_reload(db: DB) -> None:
    batches.add_rule(db, "甲", MONTH, 300)
    key, _ = batches.save_batch(db, "甲", MONTH, {"规则": 1})
    db.commit()
    with closing(sqlite3.connect(":memory:")) as restored:
        restored.deserialize(db.serialize())
        batches.init_batches(restored)
        restored.execute("BEGIN IMMEDIATE")
        assert batches.rule_for(restored, "甲", MONTH) == (1, 300)
        assert batches.save_batch(restored, "甲", MONTH, {"规则": 1}) == (key, False)


def test_concurrent() -> None:
    uri = f"file:/pay-{uuid4().hex}?vfs=memdb"
    start = Barrier(2, timeout=10)

    def write() -> tuple[int, bool]:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            start.wait()
            conn.execute("BEGIN IMMEDIATE")
            result = batches.save_batch(conn, "甲", MONTH, {"金额": 1})
            conn.commit()
            return result

    with closing(sqlite3.connect(uri, uri=True)) as anchor:
        batches.init_batches(anchor)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(write) for _ in range(2)]
            results = [future.result(timeout=10) for future in futures]
        assert sorted(results) == [(1, False), (1, True)]
        assert anchor.execute("SELECT count(*) FROM finance_batches").fetchone() == (1,)
