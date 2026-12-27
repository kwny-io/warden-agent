"""F808、F809。仅使用内存账套和模拟摘要，不接触真实银行及本地文件。"""

import hashlib
import json
import sqlite3
from contextlib import closing
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance import journal_controls as controls
from warden_agent.finance import journal_store as store
from warden_agent.finance.bank_register import attachment_evidence, bank_register
from warden_agent.finance.verified_history import History, verified_history

type Data = dict[str, Any]
DEC, JAN, FEB = "2025-12", "2026-01", "2026-02"
BANK = "银行存款"


def _ref(ref: str, key: int, line: int = 1) -> Data:
    return {"transaction": ref, "voucher": key, "line": line}


def _txn(ref: str, amount: int, month: str = JAN) -> Data:
    return {"id": ref, "amount": amount, "day": month + "-05"}


def _config() -> Data:
    return {
        "account": BANK,
        "opening": 1000,
        "closing": 1140,
        "transactions": [_txn("s", 200), _txn("fee", -60)],
        "matches": [_ref("s", 2)],
    }


@pytest.fixture
def history() -> History:
    with closing(sqlite3.connect(":memory:")) as db:
        store.init_journal(db)
        controls.init_journal_controls(db)
        for month, values in ((DEC, [1000]), (JAN, [200, -100]), (FEB, [-60])):
            for pos, amount in enumerate(values, 1):
                lines = [
                    {
                        "account": BANK,
                        "kind": "资产",
                        "debit": max(0, amount),
                        "credit": max(0, -amount),
                    },
                    {
                        "account": "其他应收款",
                        "kind": "资产",
                        "debit": max(0, -amount),
                        "credit": max(0, amount),
                    },
                ]
                store.post_voucher(db, "甲", month + "-02", str(pos), lines, f"demo:{month}:{pos}")
            digest = store._hash(store.vouchers(db, "甲", month))
            controls.record_journal(db, "甲", month, digest, "甲员", "maker", "post")
        return verified_history(db, "甲")


def test_bank_and_carry_forward(history: History) -> None:
    cfg = _config()
    snapshot = deepcopy((history, cfg))
    result = bank_register(history, JAN, JAN, config=cfg)
    assert (history, cfg) == snapshot
    assert result == json.loads(json.dumps(result, allow_nan=False))
    summary = result["summary"]
    assert summary["book_opening"] == summary["bank_opening"] == 1000
    assert summary["book_closing"] == 1100 and summary["bank_closing"] == 1140
    assert summary["adjusted_book"] == summary["adjusted_bank"] == 1040
    assert summary["difference"] == 0 and summary["balanced"] and not summary["cleared"]
    assert result["bank_only"] == [_txn("fee", -60)]
    assert [r["voucher"] for r in result["book_only"]] == [3]
    assert result["matches"][0]["voucher_digest"] == history[JAN][0]["digest"]
    cfg["transactions"].reverse()
    assert result == bank_register(history, JAN, JAN, config=cfg)
    next_config = {
        "account": BANK,
        "opening": 1140,
        "closing": 1040,
        "transactions": [_txn("x", -100, FEB)],
        "matches": [_ref("fee", 4), _ref("x", 3)],
        "carry": result["carry"],
    }
    following = bank_register(history, FEB, FEB, config=next_config)
    assert following["summary"]["cleared"]
    assert following["summary"]["matched_count"] == 2
    assert following["summary"]["book_closing"] == following["summary"]["bank_closing"] == 1040
    assert following["carry"] == {"bank": [], "book": []}


def test_unmatched_both_directions_and_no_guess(history: History) -> None:
    cfg = _config()
    cfg["matches"] = []
    cfg["transactions"] = [_txn("y", 200), _txn("x", 200), _txn("z", -260)]
    result = bank_register(history, JAN, JAN, config=cfg)
    assert not result["matches"]
    assert len(result["bank_only"]) == 3 and len(result["book_only"]) == 2
    summary = result["summary"]
    assert summary["balanced"] and not summary["cleared"]
    assert summary["bank_only_receipts"] == 400 and summary["bank_only_payments"] == 260
    assert summary["book_only_receipts"] == 200 and summary["book_only_payments"] == 100
    assert summary["adjusted_book"] == summary["adjusted_bank"] == 1240


def test_statement_and_opening_errors_cannot_cancel(history: History) -> None:
    cfg = _config()
    cfg["opening"] += 1
    summary = bank_register(history, JAN, JAN, config=cfg)["summary"]
    assert summary["opening_difference"] == -1 and summary["statement_difference"] == 1
    assert summary["difference"] == 0 and not summary["balanced"]
    cfg = _config()
    cfg["closing"] += 5
    summary = bank_register(history, JAN, JAN, config=cfg)["summary"]
    assert summary["difference"] == -5 and not summary["balanced"]


def test_cross_year_and_empty_history(history: History) -> None:
    cfg = _config()
    cfg["transactions"].append(_txn("prior", 1000, DEC))
    cfg["matches"].append(_ref("prior", 1))
    cfg["opening"] = 0
    summary = bank_register(history, DEC, JAN, config=cfg)["summary"]
    assert summary["matched_count"] == 2 and summary["book_receipts"] == 1200
    assert summary["balanced"]
    empty = {"account": BANK, "transactions": [], "opening": 0, "closing": 0}
    assert bank_register({}, JAN, JAN, config=empty)["summary"]["cleared"]


@pytest.mark.parametrize(
    "override",
    [
        {"opening": True},
        {"closing": 1140.0},
        {"transactions": [_txn("s", 0)]},
        {"transactions": [_txn("s", True)]},
        {"transactions": [_txn("s", 2**63)]},
        {"transactions": [_txn("s", -200)]},
        {"transactions": [_txn("s", 201)]},
        {"transactions": [_txn("s", 200, DEC)]},
        {"transactions": [_txn("s", 200, FEB)]},
        {"transactions": [_txn("s", 200), _txn("s", 200)]},
        {"matches": [_ref("s", 2), _ref("s", 2)]},
        {"matches": [_ref("s", 2), _ref("fee", 2)]},
        {"matches": [_ref("s", 1)]},
        {"matches": [_ref("s", 4)]},
        {"matches": [_ref("s", 2, 2)]},
        {"matches": [_ref("s", 2, True)]},
        {"matches": [_ref("s", -1)]},
        {"matches": [_ref("missing", 2)]},
        {"matches": [{}]},
        {"carry": {"bank": [_txn("s", 200, DEC)], "book": []}},
        {"carry": {"bank": [], "book": [{"voucher": 2, "line": 1}]}},
        {"carry": {"bank": [], "book": [{"voucher": 1, "line": 1}] * 2}},
        {"carry": {"bank": [_txn("x", 200)], "book": []}},
        {"account": " "},
        {"unexpected": 123},
    ],
)
def test_invalid_bank_config(history: History, override: Data) -> None:
    with pytest.raises(ValueError):
        bank_register(history, JAN, JAN, config={**_config(), **override})


def _attachment() -> Data:
    return {
        "id": "001",
        "voucher": 2,
        "number": "1",
        "name": "回单.pdf",
        "size": 3,
        "sha256": hashlib.sha256(b"abc").hexdigest(),
    }


def test_binding_and_order(history: History) -> None:
    a = _attachment()
    b = {**a, "id": "002", "name": "票据.jpg", "sha256": hashlib.sha256(b"xyz").hexdigest()}
    result = attachment_evidence(history, {"attachments": [b, a]})
    assert result == attachment_evidence(history, {"attachments": [a, b]})
    assert result["count"] == 2 and result["total_size"] == 6
    assert result["attachments"][0]["voucher_digest"] == history[JAN][0]["digest"]
    assert result["digest"] == store._hash(["甲", result["attachments"]])
    for change in ({"name": "新回单.pdf"}, {"voucher": 1}, {"size": 5}, {"sha256": "a" * 64}):
        update = attachment_evidence(history, {"attachments": [{**a, **change}, b]})
        assert update["digest"] != result["digest"]


@pytest.mark.parametrize(
    "change",
    [
        {"name": "../secret"},
        {"name": r"..\secret"},
        {"name": r"C:\回单.pdf"},
        {"name": "file:///tmp/secret"},
        {"name": "https://site/回单.pdf"},
        {"name": "回单.pdf:stream"},
        {"name": "NUL.txt"},
        {"name": ".."},
        {"path": "abc"},
        {"id": "../1"},
        {"voucher": True},
        {"voucher": 5},
        {"number": "2"},
        {"size": 0},
        {"size": 1.5},
        {"size": True},
        {"sha256": "F" * 64},
        {"sha256": "a" * 63},
    ],
)
def test_invalid_attachment(history: History, change: Data) -> None:
    with pytest.raises(ValueError):
        attachment_evidence(history, {"attachments": [{**_attachment(), **change}]})


def test_duplicate_attachments(history: History) -> None:
    a = _attachment()
    for other in (a, {**a, "id": "002"}, {**a, "id": "002", "voucher": 1, "size": 7}):
        with pytest.raises(ValueError):
            attachment_evidence(history, {"attachments": [a, other]})


def test_reject_tampering_and_cross_book(history: History) -> None:
    v = history[JAN][0]
    v["book"] = "乙"
    with pytest.raises(ValueError, match="摘要"):
        attachment_evidence(history, {"attachments": [_attachment()]})
    v["digest"] = store._hash([v[k] for k in ("book", "day", "number", "lines", "source")])
    with pytest.raises(ValueError, match="账套"):
        bank_register(history, JAN, JAN, config=_config())
    with pytest.raises(ValueError, match="账套"):
        attachment_evidence(history, {"attachments": [_attachment()]})
