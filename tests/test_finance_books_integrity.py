"""真实临时账套的业务档案、跨期入账、审计链、岗位和锁定期交叉验收。"""

import sqlite3
from contextlib import AbstractContextManager, closing
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance.books_service import BooksService
from warden_agent.finance.health import check
from warden_agent.finance.journal_controls import journal_audit
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.journal_store import vouchers
from warden_agent.finance.workflow import Payroll, init_book, open_payroll

type Data = dict[str, Any]
SEP = "2026-09-30"
OCT = "2026-10-31"
ASSET: Data = {
    "assets": [{"id": "A1", "name": "设备", "day": "2026-09-01", "cost": 9000, "months": 3}]
}
TRADE: Data = {
    "parties": [
        {"id": "P1", "name": "客户", "side": "AR"},
        {"id": "P2", "name": "供应商", "side": "AP"},
    ],
    "invoices": [
        {"id": "S", "party": "P1", "day": "2026-09-06", "due": SEP, "amount": 9000},
        {"id": "B", "party": "P2", "day": "2026-09-06", "due": SEP, "amount": 5000},
    ],
}
PAY: Data = {
    "id": "pay",
    "day": "2026-10-02",
    "party": "P1",
    "amount": 4000,
    "allocations": [{"invoice": "S", "amount": 4000}],
}


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "档案.db"
    init_book(path, "甲", tmp_path / "甲", "制单甲", "复核乙", "审计丙")
    return path


def _open(path: Path, role: str = "maker", book: str = "甲") -> AbstractContextManager[Payroll]:
    return open_payroll(path, book, path.parent / book / f"{role}.key")


def _commit(path: Path, kind: str, config: Data, day: str = SEP) -> Data:
    with _open(path) as desk:
        digest = BooksService(desk).transact(kind, config, day, "preview")["摘要"]
    with _open(path) as desk:
        return BooksService(desk).transact(kind, config, day, "confirm", expected=digest)


def _close_sep(path: Path) -> None:
    with _open(path) as desk:
        digest = Journal(desk).period("2026-09", "request_close")["凭证集摘要"]
    with _open(path, "reviewer") as desk:
        Journal(desk).period("2026-09", "close", expected=digest)


def test_two_modules_roll_forward_after_close(db: Path) -> None:
    asset = _commit(db, "asset", ASSET)
    trade = _commit(db, "trade", TRADE)
    assert asset["新增凭证数"] == trade["新增凭证数"] == 2
    _close_sep(db)
    with _open(db) as desk:
        frozen = vouchers(desk.db, "甲", "2026-09")
    impaired = {
        **ASSET,
        "events": [
            {"asset": "A1", "id": "I", "type": "impair", "day": "2026-10-07", "amount": 1000}
        ],
    }
    paid = {**TRADE, "payments": [PAY]}
    changes = _commit(db, "asset", impaired, OCT)
    receipt = _commit(db, "trade", paid, OCT)
    assert changes["新增凭证数"] == 2 and receipt["新增凭证数"] == 1
    with _open(db, "reviewer") as desk:
        service = BooksService(desk)
        assert vouchers(desk.db, "甲", "2026-09") == frozen
        assert len(vouchers(desk.db, "甲", "2026-10")) == 3
        old = service.replay(asset["档案序号"])
        assert old["历史校验"] == "重算一致" and old["结果"]["summary"]["net"] == 6000
        assert service.replay(changes["档案序号"])["结果"]["summary"]["net"] == 2500
        assert service.replay(trade["档案序号"])["结果"]["summary"]["AR"]["outstanding"] == 9000
        assert service.replay(receipt["档案序号"])["结果"]["summary"]["AR"]["outstanding"] == 5000
    assert check(db)["已结月份"] == 1 and check(db)["凭证数"] == 7


@pytest.mark.parametrize(("kind", "cfg"), [("asset", ASSET), ("trade", TRADE)])
def test_audit_binds_to_archive_and_role(db: Path, kind: str, cfg: Data) -> None:
    saved = _commit(db, kind, cfg)
    seq = saved["档案序号"]
    with _open(db) as desk:
        result = BooksService(desk).transact(kind, cfg, SEP, "confirm", expected=saved["摘要"])
        assert result["新增凭证数"] == 0 and result["档案序号"] == seq
    with _open(db, "reviewer") as desk:
        assert BooksService(desk).replay(seq)["历史校验"] == "重算一致"
        events = journal_audit(desk.db, "甲")
        stored = next(e for e in events if e["seq"] == seq)
        assert stored["action"] == "book_save" and stored["actor"] == "制单甲"
        assert stored["role"] == "maker" and len(stored["evidence"]) == 64
        assert events[0]["action"] == "book_preview" and events[0]["evidence"] == saved["摘要"]
        assert events[-1]["action"] == "review" and events[-1]["actor"] == "复核乙"
        assert events[-1]["evidence"] == stored["evidence"]
        assert desk.db.execute("SELECT count(*) FROM finance_book_archives").fetchone() == (1,)
    init_book(db, "乙", db.parent / "乙", "制单", "复核", "审计")
    with pytest.raises(ValueError), _open(db, "reviewer", "乙") as desk:
        BooksService(desk).replay(seq)


@pytest.mark.parametrize("role", ["reviewer", "auditor"])
@pytest.mark.parametrize(("kind", "cfg"), [("trade", TRADE), ("asset", ASSET)])
def test_no_post_even_with_valid_digest(db: Path, role: str, kind: str, cfg: Data) -> None:
    with _open(db) as desk:
        digest = BooksService(desk).transact(kind, cfg, SEP, "preview")["摘要"]
    with pytest.raises(PermissionError), _open(db, role) as desk:
        BooksService(desk).transact(kind, cfg, SEP, "confirm", expected=digest)
    with _open(db) as desk:
        assert not vouchers(desk.db, "甲", "2026-09")
        assert not desk.db.execute("SELECT 1 FROM finance_book_archives").fetchone()
        assert [e["action"] for e in journal_audit(desk.db, "甲")] == ["book_preview"]


@pytest.mark.parametrize("damage", ["payload", "delete", "table", "evidence"])
def test_archive_tampering_blocks_health_replay_and_posting(db: Path, damage: str) -> None:
    first = _commit(db, "trade", TRADE)
    _commit(db, "asset", ASSET)
    seq = first["档案序号"]
    with closing(sqlite3.connect(db)) as conn, conn:
        if damage == "payload":
            conn.execute("UPDATE finance_book_archives SET payload='{}' WHERE seq=?", (seq,))
        elif damage == "delete":
            conn.execute("DELETE FROM finance_book_archives WHERE seq=?", (seq,))
        elif damage == "table":
            conn.execute("DROP TABLE finance_book_archives")
        else:
            conn.execute("DELETE FROM finance_journal_evidence WHERE seq=?", (seq,))
    with pytest.raises(ValueError):
        check(db)
    with pytest.raises(ValueError), _open(db, "reviewer") as desk:
        BooksService(desk).replay(seq)
    with pytest.raises(ValueError):
        _commit(db, "asset", ASSET, OCT)


@pytest.mark.parametrize("change", ["erase", "party", "due", "amount", "payment", "note"])
def test_trade_requires_complete_unchanged_history(db: Path, change: str) -> None:
    note = {"id": "n", "day": "2026-10-01", "invoice": "S", "note": "电话跟进"}
    original = {**TRADE, "payments": [PAY], "collections": [note]}
    _commit(db, "trade", original, OCT)
    altered = deepcopy(original)
    if change == "erase":
        altered["invoices"].pop()
    elif change == "party":
        altered["parties"][0]["name"] = "新客户"
    elif change == "due":
        altered["invoices"][0]["due"] = "2027-01-01"
    elif change == "amount":
        altered["invoices"][0]["amount"] += 1
    elif change == "payment":
        altered["payments"][0]["day"] = "2026-10-03"
    else:
        altered["collections"][0]["note"] = "改写跟进"
    with pytest.raises(ValueError, match="归档"):
        _commit(db, "trade", altered, "2026-11-30")
    assert check(db)["凭证数"] == 3


@pytest.mark.parametrize("reuse", ["same", "second"])
def test_mutable_input_or_stale_session_never_rewrites_archived_card(db: Path, reuse: str) -> None:
    config = deepcopy(ASSET)
    with _open(db) as desk:
        first = BooksService(desk)
        other = first if reuse == "same" else BooksService(desk)
        digest = first.transact("asset", config, SEP, "preview")["摘要"]
        saved = first.transact("asset", config, SEP, "confirm", expected=digest)
        config["assets"][0]["name"] = "替换原名"
        with pytest.raises(ValueError):
            other.transact("asset", config, OCT, "preview")
    with _open(db, "reviewer") as desk:
        result = BooksService(desk).replay(saved["档案序号"])
        assert result["结果"]["cards"][0]["name"] == "设备"


@pytest.mark.parametrize("kind", ["asset", "trade"])
def test_append_nonvoucher_event_cannot_backdate_locked_period(db: Path, kind: str) -> None:
    cfg = ASSET if kind == "asset" else TRADE
    _commit(db, kind, cfg)
    _close_sep(db)
    if kind == "asset":
        altered = {
            **cfg,
            "events": [{"asset": "A1", "id": "p", "day": SEP, "type": "inventory", "found": True}],
        }
    else:
        altered = {**cfg, "collections": [{"invoice": "S", "id": "n", "day": SEP, "note": "跟进"}]}
    with pytest.raises(ValueError, match="锁定"):
        _commit(db, kind, altered, OCT)
    assert check(db)["凭证数"] == 2


def test_confirm_uses_exact_config_and_archive_failure_rolls_back(db: Path) -> None:
    config = deepcopy(ASSET)
    with _open(db) as desk:
        digest = BooksService(desk).transact("asset", config, SEP, "preview")["摘要"]
    config["assets"][0]["name"] = "改名但金额相同"
    with pytest.raises(ValueError), _open(db) as desk:
        BooksService(desk).transact("asset", config, SEP, "confirm", expected=digest)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("""CREATE TRIGGER reject_archive BEFORE INSERT ON finance_book_archives
                     BEGIN SELECT RAISE(ABORT,'档案写入失败'); END""")
    with pytest.raises(sqlite3.IntegrityError), _open(db) as desk:
        BooksService(desk).transact("asset", ASSET, SEP, "confirm", expected=digest)
    assert check(db)["凭证数"] == 0
    with _open(db) as desk:
        assert [e["action"] for e in journal_audit(desk.db, "甲")] == ["book_preview"]
        desk.db.execute("DROP TRIGGER reject_archive")
        assert (
            BooksService(desk).transact("asset", ASSET, SEP, "confirm", expected=digest)[
                "新增凭证数"
            ]
            == 2
        )
    assert check(db)["凭证数"] == 2
