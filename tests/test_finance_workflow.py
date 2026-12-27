"""独立验收。走真实 CLI、临时文件和持久库，所有工资与回单均为模拟数据。"""

from __future__ import annotations

import hashlib
import json
import socket
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, closing
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from warden_agent import cli
from warden_agent.finance.workflow import Payroll, init_book, open_payroll

EXAMPLES = Path(__file__).parents[1] / "src/warden_agent/finance/examples"
SOURCE = EXAMPLES / "payroll_ready.csv"
GOOD = EXAMPLES / "payroll_receipts.csv"
ERRORS = EXAMPLES / "payroll_offsets.csv"
MONTH = "2026-09"


@pytest.fixture
def ledger(tmp_path: Path) -> Path:
    db = tmp_path / "工资.db"
    init_book(db, "甲", tmp_path / "keys", "小甲", "小乙", "小丙")
    return db


def _open(db: Path, role: str = "reviewer") -> AbstractContextManager[Payroll]:
    return open_payroll(db, "甲", db.parent / "keys" / f"{role}.key")


def _approved(db: Path) -> int:
    with _open(db, "maker") as desk:
        batch = desk.submit(MONTH, SOURCE)["批次"]
    with _open(db) as desk:
        assert desk.process("approve", batch)["审批状态"] == "approved"
    return int(batch)


def test_offline_cli_full_cycle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(*args: Any, **kwargs: Any) -> None:
        pytest.fail("离线流程不允许建立网络连接")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    db = tmp_path / "工资.db"
    folder = tmp_path / "keys"
    base = ["payroll", "--db", str(db), "--book", "甲"]
    cli.main(
        base
        + ["init", "--keys", str(folder), "--maker", "甲", "--reviewer", "乙", "--auditor", "丙"]
    )
    capsys.readouterr()

    def run(cmd: str, role: str, *args: str, code: int = 0) -> dict[str, Any]:
        argv = [*base, cmd, "--key", str(folder / f"{role}.key"), *args]
        if code:
            with pytest.raises(SystemExit) as exc:
                cli.main(argv)
            assert exc.value.code == code
        else:
            cli.main(argv)
        captured = capsys.readouterr()
        if code == 2:
            assert captured.err and not captured.out
            assert "E001" not in captured.err
            return {}
        data = json.loads(captured.out)
        assert isinstance(data, dict)
        return data

    run("rule", "reviewer", "--month", MONTH, "--limit", "7910.00")
    inputs = ("--month", MONTH, "--payroll", str(SOURCE))
    first = run("submit", "maker", *inputs)
    assert first["新建"] and first["规则版本"] == 1
    assert run("submit", "maker", *inputs)["新建"] is False
    batch = ("--batch", str(first["批次"]))
    path = tmp_path / "正式.json"
    run("approve", "maker", *batch, code=2)
    run("view", "auditor", *batch, code=2)
    run("export", "reviewer", *batch, "--output", str(path), code=2)
    run("reconcile", "reviewer", *batch, "--receipts", str(GOOD), code=2)
    assert not path.exists()
    run("approve", "reviewer", *batch)
    export = run("export", "reviewer", *batch, "--output", str(path))
    run("export", "reviewer", *batch, "--output", str(path), code=2)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == export["文件摘要"]
    details = json.loads(path.read_text(encoding="utf-8"))["工资明细"]
    assert [d["试算实发"] for d in details] == ["7910.00", "5850.00", "4600.00"]
    issues = run("reconcile", "reviewer", *batch, "--receipts", str(ERRORS), code=3)
    assert issues["待复核项数"] == 2
    assert issues["银行对账"]["汇总"]["银行减试算"] == "0.00"
    pending = run("submit", "maker", *inputs, code=3)
    assert pending["待复核项数"] == 2 and pending["对账状态"] == "待复核"
    for _ in range(2):
        assert run("reconcile", "reviewer", *batch, "--receipts", str(GOOD))["待复核项数"] == 0
    view = run("view", "maker", *batch)
    assert view["对账状态"] == "通过" and len(view["对账历史"]) == 2
    logs = run("audit", "auditor")["审计日志"]
    assert [r["action"] for r in logs] == [
        "rule",
        "submit",
        "approve",
        "export",
        "reconcile",
        "reconcile",
        "view",
        "audit",
    ]
    assert logs[3]["evidence"] == export["文件摘要"]
    assert "E002" not in str(logs) and "5850.00" not in str(logs)


def test_two_concurrent_submissions_survive_reopen(ledger: Path) -> None:
    barrier = Barrier(2, timeout=10)

    def submit() -> dict[str, Any]:
        barrier.wait()
        with _open(ledger, "maker") as desk:
            return desk.submit(MONTH, SOURCE)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = [f.result() for f in (pool.submit(submit), pool.submit(submit))]
    assert a["批次"] == b["批次"] and a["新建"] != b["新建"]
    with _open(ledger) as desk:
        assert [e["action"] for e in desk.audit()["审计日志"]] == ["submit", "audit"]


def test_changed_salary_and_retroactive_rule_revoke_export(ledger: Path, tmp_path: Path) -> None:
    batch = _approved(ledger)
    output = tmp_path / "拒绝.json"
    revised = tmp_path / "新工资.csv"
    revised.write_text(SOURCE.read_text("utf-8").replace("8000", "8000.01"), "utf-8")
    with _open(ledger, "maker") as desk:
        second = desk.submit(MONTH, revised)
        assert second["修订"] == 2
        assert desk.process("view", batch)["当前有效"] is False
    for bid in (batch, second["批次"]):
        with pytest.raises(ValueError), _open(ledger) as desk:
            desk.process("export", bid, output=output)
    with _open(ledger) as desk:
        desk.process("approve", second["批次"])
        desk.set_limit(MONTH, 791000)
    with pytest.raises(ValueError), _open(ledger) as desk:
        desk.process("export", second["批次"], output=output)
    with _open(ledger, "maker") as desk:
        third = desk.submit(MONTH, revised)
        assert third["修订"] == 3 and third["待复核项数"] == 1
    with pytest.raises(ValueError), _open(ledger) as desk:
        desk.process("approve", third["批次"])
    assert not output.exists()


def test_anomaly_cannot_be_approved_or_exported(ledger: Path, tmp_path: Path) -> None:
    with _open(ledger, "maker") as desk:
        flagged = desk.submit(MONTH, EXAMPLES / "finance.xlsx")
        assert flagged["待复核项数"] == 2
    output = tmp_path / "拒绝.json"
    for op in ("approve", "export"):
        with pytest.raises(ValueError), _open(ledger) as desk:
            desk.process(op, flagged["批次"], output=output)
    assert not output.exists()


def test_keys_do_not_cross_books(ledger: Path, tmp_path: Path) -> None:
    init_book(ledger, "乙", tmp_path / "b", "小甲", "小乙", "小丙")
    with pytest.raises(PermissionError), open_payroll(ledger, "乙", tmp_path / "keys/maker.key"):
        pytest.fail("不应进入其他账套")
    with pytest.raises(ValueError):
        init_book(ledger, "甲", tmp_path / "other", "a", "b", "c")
    with pytest.raises(ValueError):
        init_book(ledger, "丙", tmp_path / "other", "a", "A", "c")
    with pytest.raises(PermissionError), _open(ledger, "maker") as desk:
        desk.set_limit(MONTH, 1)


def test_receipts_cannot_be_reused_next_year(ledger: Path, tmp_path: Path) -> None:
    first = _approved(ledger)
    with _open(ledger) as desk:
        desk.process("reconcile", first, receipts=GOOD)
    with pytest.raises(ValueError), _open(ledger, "maker") as desk:
        desk.submit(MONTH, EXAMPLES / "payroll.csv")
    for f in (SOURCE, GOOD):
        (tmp_path / f.name).write_text(f.read_text("utf-8").replace(MONTH, "2027-01"), "utf-8")
    with _open(ledger, "maker") as desk:
        second = desk.submit("2027-01", tmp_path / SOURCE.name)["批次"]
    with _open(ledger) as desk:
        desk.process("approve", second)
    with pytest.raises(ValueError, match="流水号"), _open(ledger) as desk:
        desk.process("reconcile", second, receipts=tmp_path / GOOD.name)
    with _open(ledger) as desk:
        assert desk.process("view", second)["对账状态"] == "未对账"
        assert desk.process("view", first)["对账状态"] == "通过"


def test_rolled_back_approval_does_not_publish(ledger: Path, tmp_path: Path) -> None:
    with _open(ledger, "maker") as desk:
        batch = desk.submit(MONTH, SOURCE)["批次"]
    output = tmp_path / "不应存在.json"
    with pytest.raises(RuntimeError, match="回滚"), _open(ledger) as desk:
        desk.process("approve", batch)
        desk.process("export", batch, output=output)
        raise RuntimeError("模拟事务回滚")
    assert not output.exists()
    with _open(ledger) as desk:
        assert desk.process("view", batch)["审批状态"] == "submitted"
        assert all(row["action"] != "export" for row in desk.audit()["审计日志"])


def test_receipt_corruption_is_detected(ledger: Path) -> None:
    first = _approved(ledger)
    with _open(ledger) as desk:
        desk.process("reconcile", first, receipts=GOOD)
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute("UPDATE payroll_checks SET result='{}'")
    with pytest.raises(ValueError, match="审计"), _open(ledger) as desk:
        desk.process("view", first)


def test_crash_before_commit_and_backup_restore(ledger: Path, tmp_path: Path) -> None:
    # 子进程在 save_batch 和 record_action 后直接退出，不运行 finally 或 commit。
    child = """\
import os
import sys
from pathlib import Path
from warden_agent.finance.workflow import open_payroll
with open_payroll(Path(sys.argv[1]), "甲", Path(sys.argv[2])) as desk:
    desk.submit("2026-09", Path(sys.argv[3]))
    os._exit(23)
"""
    run = subprocess.run(
        [sys.executable, "-B", "-c", child, ledger, tmp_path / "keys/maker.key", SOURCE],
        cwd=EXAMPLES.parents[2],
        timeout=30,
        check=False,
    )
    assert run.returncode == 23
    with _open(ledger) as desk:
        assert [item["action"] for item in desk.audit()["审计日志"]] == ["audit"]
    batch = _approved(ledger)
    with _open(ledger) as desk:
        desk.process("reconcile", batch, receipts=GOOD)
    backup = tmp_path / "快照.db"
    restored = tmp_path / "恢复.db"
    cli.main(["backup", str(backup), "--db", str(ledger)])
    cli.main(["restore", str(backup), "--db", str(restored)])
    with _open(restored, "maker") as desk:
        result = desk.submit(MONTH, SOURCE)
        assert result["批次"] == batch and result["新建"] is False
        assert result["对账状态"] == "通过"
    with _open(restored) as desk:
        events = desk.audit()["审计日志"]
        assert [item["action"] for item in events].count("submit") == 1


@pytest.mark.parametrize("column", ["revision=20", "month='2026-11'"])
def test_metadata_cannot_reactivate_approval(ledger: Path, tmp_path: Path, column: str) -> None:
    batch = _approved(ledger)
    with closing(sqlite3.connect(ledger)) as db, db:
        db.execute(f"UPDATE finance_batches SET {column} WHERE id=?", (batch,))
    path = tmp_path / "旧审批.json"
    with pytest.raises(ValueError, match="原提交"), _open(ledger) as desk:
        desk.process("export", batch, output=path)
    assert not path.exists()
