"""财务恢复联测。故障只注入使用模拟数据的独立 Python 子进程。"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import AbstractContextManager, closing
from pathlib import Path
from typing import Any

import pytest

from warden_agent import cli
from warden_agent.finance.health import check, validate
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.monitor import Monitor
from warden_agent.finance.replica import restore, snapshot
from warden_agent.finance.transactions import enable_wal
from warden_agent.finance.workflow import Payroll, init_book, open_payroll

EX = Path(__file__).parents[1] / "src/warden_agent/finance/examples"
MONTH = "2026-09"
BOOK = "审计演示"
PAY = EX / "payroll_ready.csv"
GOOD = EX / "payroll_receipts.csv"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    folder = tmp_path / "源机"
    folder.mkdir()
    path = folder / "财务.db"
    init_book(path, BOOK, folder / "keys", "制单甲", "复核乙", "审计丙")
    return path


def _open(db: Path, role: str = "reviewer") -> AbstractContextManager[Payroll]:
    return open_payroll(db, BOOK, db.parent / "keys" / f"{role}.key")


def _approve(db: Path) -> int:
    with _open(db, "maker") as desk:
        batch = int(desk.submit(MONTH, PAY)["批次"])
    with _open(db) as desk:
        desk.process("approve", batch)
    return batch


def _erp(db: Path) -> None:
    with _open(db, "maker") as desk:
        j = Journal(desk)
        files = EX / "erp_2026_09.csv", EX / "erp_mapping.json"
        info = j.erp(*files, "erp_preview")
        j.erp(*files, "erp_import", expected=info["文件摘要"])


def _crash(db: Path, point: str) -> Path:
    child = """
import os, sys
from pathlib import Path
from warden_agent.finance import workflow
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.monitor import Monitor

path, target, stage = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
key = path.parent / 'keys/reviewer.key'
original = workflow.deliver
def fail(*a, **kw):
    if stage == "published":
        original(*a, **kw)
    os._exit(72)
workflow.deliver = fail
if stage == 'posting':
    def stop(*a, **kw):
        os._exit(73)
    Monitor.refresh_from = stop
    with workflow.open_payroll(path,"审计演示",path.parent / 'keys/maker.key') as desk:
        Journal(desk).post_payroll(1,"2026-09-30")
else:
    with workflow.open_payroll(path,"审计演示",key) as desk:
        desk.process("export",1,output=target)
        if stage == 'uncommitted':
            # 强制将脏页挤出极小的缓存，以测试 SQLite 热日志恢复。
            desk.db.execute("PRAGMA cache_size=5")
            desk.db.execute("CREATE TABLE fault_pages(b BLOB)")
            desk.db.execute("INSERT INTO fault_pages VALUES (zeroblob(1048576))")
            os._exit(71)
"""
    target = db.parent / "导出.json"
    result = subprocess.run(
        [sys.executable, "-B", "-c", child, db, target, point],
        cwd=EX.parents[2],
        timeout=35,
        check=False,
    )
    assert result.returncode == {"uncommitted": 71, "posting": 73}.get(point, 72)
    return target


@pytest.mark.parametrize("wal", [False, True])
@pytest.mark.parametrize("point", ["uncommitted", "committed", "published"])
def test_interrupted_export(db: Path, wal: bool, point: str) -> None:
    if wal:
        enable_wal(db)
    _approve(db)
    target = _crash(db, point)
    assert target.exists() == (point == "published")
    counts = check(db)
    assert counts["工资批次"] == 1
    assert counts["待交付"] == int(point != "uncommitted")
    with _open(db) as desk:
        assert not desk.db.execute(
            "SELECT name FROM sqlite_master WHERE name='fault_pages'"
        ).fetchall()
        tasks = desk.pending_exports()
        logs = [e for e in desk.audit()["审计日志"] if e["action"] == "export"]
        assert len(tasks) == len(logs) == counts["待交付"]
        if not tasks:
            assert point == "uncommitted"
            return
        task = tasks[0]
        marker = target.stat().st_mtime_ns if target.exists() else None
        desk.retry_export(task["id"], target)
    assert hashlib.sha256(target.read_bytes()).hexdigest() == task["digest"] == logs[0]["evidence"]
    if marker:
        assert marker == target.stat().st_mtime_ns
    with _open(db) as desk:
        assert desk.pending_exports() == []
        assert desk.db.execute("SELECT data,done FROM finance_delivery").fetchall() == [(None, 1)]
        assert sum(e["action"] == "export" for e in desk.audit()["审计日志"]) == 1
    with pytest.raises(ValueError, match="已完成"), _open(db) as desk:
        desk.retry_export(task["id"], target.with_name("重复.json"))


@pytest.mark.parametrize("wal", [False, True])
def test_interrupted_payroll_post(db: Path, wal: bool) -> None:
    if wal:
        enable_wal(db)
    batch = _approve(db)
    with _open(db) as desk:
        desk.process("reconcile", batch, receipts=GOOD)
    _crash(db, "posting")
    assert check(db)["凭证数"] == 0
    for expected in [2, 0]:
        with _open(db, "maker") as desk:
            assert Journal(desk).post_payroll(batch, "2026-09-30")["新增凭证数"] == expected
    assert check(db)["凭证数"] == 2


@pytest.mark.parametrize("stale", ["rule", "receipts"])
def test_stale_or_unauthorized_retry(db: Path, stale: str) -> None:
    batch = _approve(db)
    target = _crash(db, "committed")
    with _open(db, "auditor") as desk:
        assert desk.pending_exports() == []
        with pytest.raises(ValueError):
            desk.retry_export(1, target)
    with _open(db) as desk:
        if stale == "rule":
            desk.set_limit(MONTH, 990000)
        else:
            desk.process("reconcile", batch, receipts=GOOD)
    with _open(db) as desk:
        (job,) = desk.pending_exports()
        assert not job["可补交"] and job["原因"]
    with pytest.raises(ValueError, match="禁止补交"), _open(db) as desk:
        desk.retry_export(1, target)
    assert not target.exists()


def test_queued_dashboard_survives_unavailable_output(
    db: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from warden_agent.finance import workflow

    _erp(db)
    target = tmp_path / "月报.html"

    def stop(*args: Any, **kwargs: Any) -> None:
        raise OSError("磁盘暂不可写")

    with monkeypatch.context() as patched:
        patched.setattr(workflow, "deliver", stop)
        with pytest.raises(OSError, match="业务已提交"), _open(db) as desk:
            Journal(desk).period(MONTH, "report", target)
    assert not target.exists() and check(db)["待交付"] == 1
    with _open(db) as desk:
        (task,) = desk.pending_exports()
        desk.retry_export(task["id"], target)
    assert "审计演示" in target.read_text(encoding="utf-8")
    assert check(db)["待交付"] == 0


def test_offsite_cli_moves_only_db_and_requires_separate_key(
    db: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def run(*args: str) -> dict[str, Any]:
        cli.main(list(args))
        result = json.loads(capsys.readouterr().out)
        assert isinstance(result, dict)
        return result

    src = ("finance-ops", "--db", str(db))
    assert run(*src, "enable-wal")["日志模式"] == "wal"
    init_book(db, "第二账套", tmp_path / "其他", "a", "b", "c")
    _erp(db)
    with _open(db, "auditor") as desk:
        m = Monitor(Journal(desk))
        found = m.inspect(MONTH, "risks")
        m.feedback(MONTH, found["扫描摘要"], found["发现项"][0]["id"], "normal", "已核对")
    _approve(db)
    old = _crash(db, "committed")
    archive = db.parent / "快照.db"
    info = run(*src, "snapshot", "--output", str(archive))
    assert info["checks"]["账套数"] == 2 and info["checks"]["待交付"] == 1
    receiver = tmp_path / "异地"
    receiver.mkdir()
    image = receiver / "收到.db"
    shutil.copyfile(archive, image)
    target = receiver / "恢复.db"
    dest = ("finance-ops", "--db", str(target))
    assert (
        run(*dest, "restore", "--source", str(image), "--sha256", info["sha256"])["checks"]
        == info["checks"]
    )
    assert not old.exists() and not list(receiver.rglob("*.key"))
    key = receiver / "keys/reviewer.key"
    ledger = ("ledger", "--db", str(target), "--book", BOOK, "--key", str(key))
    with pytest.raises(SystemExit) as failed:
        run(*ledger, "pending-exports")
    assert failed.value.code == 2
    capsys.readouterr()
    key.parent.mkdir()
    shutil.copyfile(db.parent / "keys/reviewer.key", key)
    pending = run(*ledger, "pending-exports")["待交付"]
    assert len(pending) == 1
    out = receiver / "重新交付.json"
    run(*ledger, "retry-export", "--id", str(pending[0]["id"]), "--output", str(out))
    assert not old.exists() and hashlib.sha256(out.read_bytes()).hexdigest() == pending[0]["digest"]
    assert run(*ledger, "risks", "--month", MONTH)["统计"]["正常业务"] == 1
    assert run(*dest, "check")["待交付"] == 0
    assert check(db)["待交付"] == 1


def test_closed_month_survives_snapshot(db: Path, tmp_path: Path) -> None:
    _erp(db)
    with _open(db, "maker") as desk:
        pending = Journal(desk).period(MONTH, "request_close")
    with _open(db) as desk:
        Journal(desk).period(MONTH, "close", expected=pending["凭证集摘要"])
    image, target = tmp_path / "copy.db", db.parent / "独立恢复.db"
    info = snapshot(db, image, validate=validate)
    restore(image, target, info["sha256"], validate=validate)
    assert check(target)["已结月份"] == 1
    with pytest.raises(ValueError, match="锁定"):
        _erp(target)


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM payroll_receipts",
        "DELETE FROM finance_journal_evidence",
        "DELETE FROM finance_risk_heads",
        "DELETE FROM finance_batches",
        "DELETE FROM finance_accounts",
        "DELETE FROM payroll_access WHERE role='maker'",
        "UPDATE finance_pay_rules SET limit_cents=1",
    ],
)
def test_sqlite_integrity_alone_cannot_authorize_restore(
    db: Path, tmp_path: Path, damage: str
) -> None:
    _erp(db)
    with _open(db) as desk:
        desk.set_limit(MONTH, 9900000)
    batch = _approve(db)
    with _open(db) as desk:
        desk.process("reconcile", batch, receipts=GOOD)
    image, target = tmp_path / "故障.db", tmp_path / "新库.db"
    snapshot(db, image, validate=validate)
    with closing(sqlite3.connect(image)) as conn, conn:
        conn.execute(damage)
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    digest = hashlib.sha256(image.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        restore(image, target, digest, validate=validate)
    assert not target.exists()


def test_partial_cursor_does_not_mask_validation_error(db: Path, tmp_path: Path) -> None:
    def stop(conn: sqlite3.Connection) -> dict[str, Any]:
        rows = conn.execute("SELECT actor FROM payroll_access")
        assert rows.fetchone()
        raise ValueError("校验提前停止")

    with pytest.raises(ValueError, match="校验提前停止"):
        snapshot(db, tmp_path / "忽略.db", validate=stop)
    assert list(tmp_path.iterdir()) == [db.parent]


def test_restore_historical_rules_and_valid_payroll(db: Path, tmp_path: Path) -> None:
    with _open(db) as desk:
        desk.set_limit(MONTH, 9900000)
        desk.set_limit("2027-01", 1234500)
    batch = _approve(db)
    with _open(db) as desk:
        desk.process("reconcile", batch, receipts=GOOD)
    with _open(db, "maker") as desk:
        Journal(desk).post_payroll(batch, "2026-09-30")
    image, target = tmp_path / "可用.db", db.parent / "副本.db"
    info = snapshot(db, image, validate=validate)
    assert info["started_utc"] <= info["completed_utc"]
    restore(image, target, info["sha256"], validate=validate)
    assert check(target)["凭证数"] == 2
    with _open(target) as desk:
        assert desk.process("replay", batch)["历史校验"] == "重算一致"
        assert desk.verified_payment(batch)[0]["id"] == batch


def test_unfinished_batch_cannot_be_issued_to_another_path(db: Path) -> None:
    batch = _approve(db)
    target = _crash(db, "committed")
    with pytest.raises(ValueError), _open(db) as desk:
        desk.process("export", batch, output=target.with_name("另一个.json"))
    with _open(db) as desk:
        (task,) = desk.pending_exports()
        assert task["可补交"] and "原因" in task
        desk.retry_export(task["id"], target)
    assert target.is_file() and not target.with_name("另一个.json").exists()
    with _open(db) as desk:
        assert sum(e["action"] == "export" for e in desk.audit()["审计日志"]) == 1


def test_race_export_after_commit_before_publish(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from warden_agent.finance import workflow

    batch = _approve(db)
    ready = Barrier(2, timeout=10)

    def interrupt(*args: Any, **kwargs: Any) -> None:
        raise OSError("模拟发布停止")

    def issue(number: int) -> str:
        ready.wait()
        try:
            with _open(db) as desk:
                desk.process("export", batch, output=db.parent / f"{number}.json")
        except ValueError:
            return "blocked"
        except OSError as exc:
            assert "业务已提交" in str(exc)
            return "committed"
        raise AssertionError("故障期间不应交付")

    with monkeypatch.context() as mp:
        mp.setattr(workflow, "deliver", interrupt)
        with ThreadPoolExecutor(2) as pool:
            assert sorted(pool.map(issue, (1, 2))) == ["blocked", "committed"]
    with _open(db) as desk:
        (job,) = desk.pending_exports()
        assert not list(db.parent.glob("*.json"))
        desk.retry_export(job["id"], db.parent / "补交.json")
    assert check(db)["待交付"] == 0


@pytest.mark.parametrize("case", ["old", "size", "counts", "pair", "receipt", "valid"])
def test_checked_cli_restore(
    db: Path, tmp_path: Path, case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _erp(db)
    image = tmp_path / "原快照.db"
    receipt = tmp_path / "清单.json"
    target = tmp_path / "接管.db"
    info = snapshot(db, image, validate=validate)
    expected = info["sha256"]
    if case == "old":
        info["started_utc"] = "2020-01-01T00:00:00+00:00"
        info["completed_utc"] = "2020-01-01T00:01:00+00:00"
    if case == "size":
        info["bytes"] += 1
    if case == "counts":
        info["checks"]["凭证数"] += 1
    if case == "receipt":
        info = restore(image, tmp_path / "早先恢复.db", expected, validate=validate)
    receipt.write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8-sig")
    args = [
        "finance-ops",
        "--db",
        str(target),
        "restore",
        "--source",
        str(image),
        "--sha256",
        expected,
        "--manifest",
        str(receipt),
    ]
    if case != "pair":
        args.extend(["--max-age-minutes", "60"])
    if case == "valid":
        cli.main(args)
        assert json.loads(capsys.readouterr().out)["manifest_verified"] is True
        assert check(target)["凭证数"] == 6
    else:
        with pytest.raises(SystemExit) as failed:
            cli.main(args)
        assert failed.value.code == 2
        assert not target.exists() and not list(tmp_path.glob(".warden-*"))


def test_history_access_is_bounded_and_preserves_results(db: Path) -> None:
    for csv in sorted(EX.glob("erp_2026_*.csv")):
        with _open(db, "maker") as desk:
            j = Journal(desk)
            mapping = EX / "erp_mapping.json"
            preview = j.erp(csv, mapping, "erp_preview")
            j.erp(csv, mapping, "erp_import", expected=preview["文件摘要"])
    with _open(db, "maker") as desk:
        log: list[str] = []
        desk.db.set_trace_callback(log.append)
        m = Monitor(Journal(desk))
        assert m.refresh_from("2026-04")[-1] == {"月份": MONTH, "待复核": 3}
        assert sum("from finance_journal_audit_log" in s.lower() for s in log) == 1
        log.clear()
        validate(desk.db)
        # 全库检查另有一次孤立账套查询，完整凭证审计链仍只读一次。
        audit_reads = [s.lower() for s in log if "from finance_journal_audit_log" in s.lower()]
        assert len(audit_reads) == 2
        assert sum("select distinct book" in s for s in audit_reads) == 1
        assert sum("order by seq" in s for s in audit_reads) == 1
    with _open(db) as desk:
        monitor = Monitor(Journal(desk))
        log.clear()
        desk.db.set_trace_callback(log.append)
        result = monitor.predict(MONTH, "银行存款", 800000)
        assert result["压力"][1]["期末"] == "-3901.68"
        assert sum("from finance_journal_audit_log" in s.lower() for s in log) <= 5
        assert monitor.predict("2026-06", "银行存款", 0)["汇总"]["历史月数"] == 3


def test_reject_other_database(tmp_path: Path) -> None:
    wrong = tmp_path / "非账库.db"
    with closing(sqlite3.connect(wrong)) as conn:
        conn.execute("CREATE TABLE unrelated(a)")
    with pytest.raises(ValueError, match="财务账库"):
        check(wrong)
