"""临时虚构账套中的定时审计、证据原件与去标识评分漂移验收。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from pathlib import Path

import pytest

from warden_agent.finance.assurance_tools import (
    Data,
    drift,
    drift_example,
    scheduled_audit,
    verify_case_file,
)
from warden_agent.finance.audit_cases import Assurance
from warden_agent.finance.book_archive import archives
from warden_agent.finance.journal_controls import journal_audit
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.tables import CsvUpload
from warden_agent.finance.workflow import Payroll, init_book, open_payroll

_MONTH = "2026-09"
_DAY = "2026-09-30"


def _open(db: Path, role: str = "auditor") -> AbstractContextManager[Payroll]:
    return open_payroll(db, "test", db.parent / "keys" / (role + ".key"))


def _entries(db: Path, n: int) -> None:
    # 两张凭证来自不同单号而具有相同的日期和分录，每对产生一条重复凭证线索。
    raw = "日期,凭证号,科目,类别,借方,贷方\n"
    for number in (n * 2 - 1, n * 2):
        raw += f"2026-09-{n:02d},V{number},银行存款,资产,{n},\n"
        raw += f"2026-09-{n:02d},V{number},服务收入,收入,,{n}\n"
    with _open(db, "maker") as desk:
        assert Journal(desk).import_journal(CsvUpload(raw.encode()))["新增凭证数"] == 2


@pytest.fixture
def db(tmp_path: Path) -> Path:
    db = tmp_path / "book.db"
    init_book(db, "test", tmp_path / "keys", "甲", "乙", "丙")
    _entries(db, 1)
    return db


def _run(db: Path, day: str = _DAY, **opts: object) -> Data:
    with _open(db) as desk:
        return scheduled_audit(desk, _MONTH, _MONTH, day, opts)


def _change(db: Path, prior: Data, action: str, role: str, day: str, proof: bytes = b"") -> Data:
    with _open(db, role) as desk:
        return Assurance(desk).change(
            {
                "action": action,
                "request_id": action + str(prior["序号"]),
                "note": "模拟处理",
                "case": prior["工单"],
                "expected_seq": prior["序号"],
            },
            day,
            hashlib.sha256(proof).hexdigest() if proof else None,
        )


def test_resume_next_day_reuses_snapshot_and_does_not_duplicate(db: Path) -> None:
    _entries(db, 2)
    result = _run(db, limit=1, due_days=1)
    assert not result["重复"] and result["线索数"] == 2 and result["待派单数"] == 1
    (first,) = result["新增工单"]
    assert first["责任人"] == "甲" and first["期限"] == "2026-10-01"
    retry = _run(db, limit=10)
    assert retry["重复"] and not retry["新增工单"] and retry["待派单数"] == 1
    assert retry["执行摘要"] == result["执行摘要"]
    changed = _run(db, limit=1, context={"benford_natural": False})
    assert not changed["重复"] and changed["档案序号"] != result["档案序号"]
    assert changed["新增工单数"] == 0
    second = _run(db, "2026-10-01", limit=1)
    assert second["新增工单数"] == 1 and second["逾期数"] == 0
    assert second["档案序号"] == result["档案序号"] and not second["待派单数"]
    third = _run(db, "2026-10-03")
    assert third["新增工单数"] == 0 and third["逾期数"] == 1
    (reminder,) = third["升级清单"]
    assert reminder["工单"] == first["工单"] and reminder["升级至"] == "reviewer"
    assert reminder["逾期天数"] == 2
    with _open(db) as desk:
        report = Assurance(desk).snapshot(result["档案序号"])
        assert report["凭证未变化"]


def test_changed_ledger_same_day_and_independent_existing_case(db: Path) -> None:
    with _open(db) as desk:
        service = Assurance(desk)
        scan = service.scan(_MONTH, _MONTH, {})
        service.change(
            {
                "action": "open",
                "request_id": "manual",
                "note": "人工发起",
                "finding": scan["结果"]["findings"][0]["id"],
                "scan": scan["档案序号"],
                "due": _DAY,
            },
            _DAY,
        )
    first = _run(db)
    assert first["档案序号"] == scan["档案序号"] and first["新增工单数"] == 0
    _entries(db, 2)
    second = _run(db)
    assert not second["重复"] and second["档案序号"] != first["档案序号"]
    assert second["新增工单数"] == 1 and second["线索数"] == 2


def test_no_findings_and_no_dispatch(tmp_path: Path) -> None:
    db = tmp_path / "empty.db"
    init_book(db, "test", tmp_path / "keys", "甲", "乙", "丙")
    assert _run(db)["线索数"] == 0
    assert _run(db)["重复"]
    _entries(db, 1)
    report = _run(db, limit=0)
    assert report["新增工单数"] == 0 and report["待派单数"] == 1
    assert _run(db, "2026-10-01")["新增工单数"] == 1


def test_competing_timers_are_single_delivery(db: Path) -> None:
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(_run, [db] * 3))
    assert sum(r["新增工单数"] for r in results) == 1
    assert sum(r["重复"] for r in results) == 2
    with _open(db) as desk:
        assert len(archives(desk.db, desk.book)) == 2


def test_atomic_retry_after_write_failure(db: Path) -> None:
    with _open(db) as desk:
        desk.db.execute("""CREATE TRIGGER stop_run BEFORE INSERT ON finance_journal_audit_log
         WHEN NEW.action='audit' BEGIN SELECT RAISE(ABORT,'simulated failure'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="simulated"):
        _run(db)
    with _open(db) as desk:
        assert not archives(desk.db, desk.book)
        desk.db.execute("DROP TRIGGER stop_run")
    assert _run(db)["新增工单数"] == 1


def test_original_check_uses_latest_proof_and_survives_closure(db: Path) -> None:
    item = _run(db, due_days=0)["新增工单"][0]
    case = item["工单"]
    with _open(db, "reviewer") as reviewer, pytest.raises(ValueError, match="尚未"):
        verify_case_file(reviewer, case, b"none")
    first = _change(db, item, "submit", "maker", _DAY, b"first")
    returned = _change(db, first, "return", "reviewer", _DAY)
    data = b"offline simulated evidence v2"
    second = _change(db, returned, "submit", "maker", "2026-10-01", data)
    late = _run(db, "2026-10-02")
    assert late["升级清单"][0]["升级至"] == "auditor"
    with _open(db, "reviewer") as reviewer:
        mismatch = verify_case_file(reviewer, case, b"first")
        assert not mismatch["一致"] and mismatch["提交序号"] == second["序号"]
        assert verify_case_file(reviewer, case, data)["一致"]
    verified = _change(db, second, "verify", "reviewer", "2026-10-03")
    closed = _change(db, verified, "close", "auditor", "2026-10-04")
    after = _run(db, "2026-10-05")
    assert not after["逾期数"] and not after["新增工单数"]
    assert after["抽查清单"][0]["工单"] == case
    assert not _run(db, "2026-10-06", sample_limit=0)["抽查清单"]
    with _open(db) as auditor:
        before = journal_audit(auditor.db, auditor.book)
        report = verify_case_file(auditor, case, data)
        log = journal_audit(auditor.db, auditor.book)
        assert len(log) == len(before) + 1 and log[-1]["action"] == "audit" and log[-1]["evidence"]
        assert report["一致"] and report["序号"] == closed["序号"]
        assert report["状态"] == "closed" and report["原件摘要"] == hashlib.sha256(data).hexdigest()
        assert data.decode() not in json.dumps([report, log, archives(auditor.db, auditor.book)])


def test_authorization_and_wrong_book(db: Path) -> None:
    case = _run(db)["新增工单"][0]["工单"]
    for role in ("maker", "reviewer"):
        with _open(db, role) as desk, pytest.raises(PermissionError):
            scheduled_audit(desk, _MONTH, _MONTH, _DAY, {})
    with _open(db, "maker") as maker, pytest.raises(PermissionError):
        verify_case_file(maker, case, b"abc")
    with _open(db) as auditor, pytest.raises(ValueError, match="非空"):
        verify_case_file(auditor, case, b"")
    init_book(db, "other", db.parent / "other", "甲", "乙", "丙")
    with (
        open_payroll(db, "other", db.parent / "other" / "auditor.key") as desk,
        pytest.raises(ValueError, match="无此"),
    ):
        verify_case_file(desk, case, b"abc")


def test_corrupt_archive_rejects_replay_and_evidence(db: Path) -> None:
    event = _run(db)["新增工单"][0]
    with _open(db) as desk:
        desk.db.execute(
            "UPDATE finance_book_archives SET payload='{}' WHERE seq=?", (event["序号"],)
        )
    with pytest.raises(ValueError, match="档案"):
        _run(db)
    with _open(db) as desk, pytest.raises(ValueError, match="档案"):
        verify_case_file(desk, event["工单"], b"abc")


@pytest.mark.parametrize(
    "config",
    [
        {"limit": True},
        {"limit": -1},
        {"due_days": 366},
        {"sample_limit": 101},
        {"context": []},
        {"context": {"unknown": 1}},
        {"wrong": 1},
    ],
)
def test_invalid_config(db: Path, config: Data) -> None:
    with pytest.raises(ValueError):
        _run(db, **config)


def test_incomplete_period(db: Path) -> None:
    with pytest.raises(ValueError, match="月末"):
        _run(db, "2026-09-29")


def test_ks_score_drift_no_raw_samples_and_reordering() -> None:
    config = drift_example()
    report = drift(config)
    assert report["漂移"]
    assert [r["KS距离ppm"] for r in report["特征明细"]] == [0, 1_000_000]
    assert "baseline" not in report and "current" not in report
    config["current"].reverse()
    assert report == drift(config)
    unchanged = drift({**config, "current": config["baseline"] * 2})
    assert not unchanged["漂移"] and unchanged["当前样本数"] == 80


def test_exact_cutoff_and_tied_values() -> None:
    cfg = {"features": ["x"], "baseline": [[0]] * 20, "current": [[0]] * 16 + [[1]] * 4}
    assert drift(cfg)["漂移"]
    assert not drift({**cfg, "threshold_ppm": 200_001})["漂移"]
    # 11/21 小于 523810 ppm，不能用四舍五入后的展示值判断是否超限。
    almost = drift({**cfg, "current": [[0]] * 10 + [[1]] * 11, "threshold_ppm": 523_810})
    assert not almost["漂移"]
    assert almost["特征明细"][0]["KS距离ppm"] == 523_810


@pytest.mark.parametrize(
    "opts",
    [
        {"threshold_ppm": True},
        {"threshold_ppm": 0},
        {"current": [[0, 1]] * 19},
        {"baseline": [[False, 3]] * 20},
        {"baseline": [[2.5, 1]] * 20},
        {"current": [[1]] * 20},
        {"features": ["x", "x"]},
        {"features": ["a", ""]},
        {"id": "PII"},
    ],
)
def test_drift_rejects_invalid_matrices(opts: Data) -> None:
    with pytest.raises(ValueError):
        drift({**drift_example(), **opts})
