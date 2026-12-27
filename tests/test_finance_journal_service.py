"""从已落盘的工资批次到结账。只使用本地模拟数据。"""

from __future__ import annotations

import json
import socket
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager, closing
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest

from warden_agent import cli
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.journal_store import vouchers
from warden_agent.finance.workflow import Payroll, init_book, open_payroll

EX = Path(__file__).parents[1] / "src/warden_agent/finance/examples"
PAY = EX / "payroll_ready.csv"
GOOD = EX / "payroll_receipts.csv"
MONTH = "2026-09"
DAY = "2026-09-30"
HEADER = "日期,凭证号,科目,类别,借方,贷方\n"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "账库.db"
    init_book(path, "甲", tmp_path / "甲", "制单", "复核", "审计")
    return path


def _open(db: Path, role: str = "maker", book: str = "甲") -> AbstractContextManager[Payroll]:
    return open_payroll(db, book, db.parent / book / f"{role}.key")


def _paid(db: Path) -> int:
    with _open(db) as desk:
        batch = int(desk.submit(MONTH, PAY)["批次"])
    with _open(db, "reviewer") as desk:
        desk.process("approve", batch)
        desk.process("reconcile", batch, receipts=GOOD)
    return batch


def _csv(db: Path, month: str = MONTH, num: str = "001", account: str = "服务收入") -> Path:
    path = db.parent / "凭证.csv"
    path.write_text(
        HEADER + f"{month}-12,{num},银行存款,资产,108.05,\n"
        f"{month}-12,{num},{account},收入,,108.05\n",
        encoding="utf-8",
    )
    return path


def test_cli_end_to_end(
    db: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(*args: Any, **kwargs: Any) -> None:
        pytest.fail("业务不应依赖网络")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    batch = _paid(db)
    base = ["--db", str(db), "--book", "甲"]

    def run(role: str, op: str, *args: str, reject: bool = False) -> dict[str, Any]:
        key = db.parent / "甲" / f"{role}.key"
        argv = ["ledger", *base, "--key", str(key), op, *args]
        if reject:
            with pytest.raises(SystemExit) as err:
                cli.main(argv)
            failed = capsys.readouterr()
            assert err.value.code == 2 and not failed.out and failed.err
            return {}
        cli.main(argv)
        result = json.loads(capsys.readouterr().out)
        assert isinstance(result, dict)
        return result

    opts = ("--batch", str(batch), "--date", DAY)
    period = ("--month", MONTH)
    run("auditor", "post-payroll", *opts, reject=True)
    assert run("maker", "post-payroll", *opts)["新增凭证数"] == 2
    assert run("maker", "post-payroll", *opts)["新增凭证数"] == 0
    old = run("maker", "request-close", *period)["凭证集摘要"]
    run("maker", "close", *period, "--digest", old, reject=True)
    # 后续补入的手工凭证必须撤销旧申请。
    journal = ("--journal", str(_csv(db)))
    assert run("maker", "import", *journal)["月结状态"] == "open"
    run("reviewer", "close", *period, "--digest", old, reject=True)
    requested = run("maker", "request-close", *period)
    again = run("maker", "import", *journal)
    assert again["月结状态"] == "requested" and again["新增凭证数"] == 0
    run("reviewer", "close", *period, "--digest", old, reject=True)
    run("auditor", "review", *period, reject=True)
    review = run("reviewer", "review", *period)
    assert len(review["凭证明细"]) == 3 and "E001" not in str(review)
    closed = run("reviewer", "close", *period, "--digest", review["凭证集摘要"])
    assert closed["月结状态"] == "closed" and closed["凭证集摘要"] == requested["凭证集摘要"]
    run("maker", "import", *journal, reject=True)
    run("maker", "post-payroll", *opts, reject=True)
    target = db.parent / "月报.html"
    report = run("auditor", "report", *period, "--html", str(target))
    assert report["凭证数"] == 3 and report["收入"] == "108.05"
    assert report["费用"] == "20900.00" and report["收支差额"] == "-20791.95"
    assert report["借方合计"] == report["贷方合计"] == "41908.05"
    html = target.read_text("utf-8")
    assert "已结账" in html and "20,900.00" in html
    run("auditor", "report", *period, "--html", str(target), reject=True)
    assert target.read_text("utf-8") == html
    events = run("reviewer", "audit", *period)["月结审计"]
    assert [e["action"] for e in events] == [
        "post",
        "request_close",
        "post",
        "request_close",
        "review",
        "close",
        "report",
        "audit",
    ]
    for secret in ("E001", "R0002", "工资明细"):
        assert secret not in str(events) + str(report) + html


def test_prior_payroll_schema_and_replay(
    db: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from warden_agent.finance import workflow

    # 上一版数据库尚无凭证及月结表。
    with monkeypatch.context() as patch:
        patch.setattr(workflow, "init_journal", lambda conn: None)
        patch.setattr(workflow, "init_journal_controls", lambda conn: None)
        patch.setattr(workflow, "closed_through", lambda conn, book: None)
        with _open(db) as desk:
            batch = desk.submit(MONTH, PAY)["批次"]
    with _open(db, "reviewer") as desk:
        desk.set_limit(MONTH, 100)
    with _open(db) as desk:
        assert desk.submit(MONTH, PAY)["待复核项数"] == 3
    cli.main(
        [
            "payroll",
            "--db",
            str(db),
            "--book",
            "甲",
            "replay",
            "--key",
            str(db.parent / "甲/maker.key"),
            "--batch",
            str(batch),
        ]
    )
    result = json.loads(capsys.readouterr().out)
    assert not result["当前有效"] and result["历史校验"] == "重算一致"
    assert result["规则版本"] == 0 and not result["重算结果"]["待复核"]
    assert result["重算结果"]["汇总"]["试算实发合计"] == "18360.00"
    with pytest.raises(PermissionError), _open(db, "auditor") as desk:
        desk.process("replay", batch)
    with pytest.raises(ValueError), _open(db) as desk:
        Journal(desk).post_payroll(batch, DAY)


def test_unresolved_wages_block_post_and_close(db: Path) -> None:
    with _open(db) as desk:
        batch = desk.submit(MONTH, PAY)["批次"]
        Journal(desk).import_journal(_csv(db))
    with pytest.raises(ValueError), _open(db) as desk:
        Journal(desk).post_payroll(batch, DAY)
    with _open(db, "reviewer") as desk:
        desk.process("approve", batch)
    for receipts in (None, EX / "payroll_offsets.csv"):
        if receipts:
            with _open(db, "reviewer") as desk:
                desk.process("reconcile", batch, receipts=receipts)
        with pytest.raises(ValueError, match="回单"), _open(db) as desk:
            Journal(desk).post_payroll(batch, DAY)
        with pytest.raises(ValueError, match="工资"), _open(db) as desk:
            Journal(desk).period(MONTH, "request_close")
    with _open(db, "reviewer") as desk:
        desk.process("reconcile", batch, receipts=GOOD)
    with pytest.raises(ValueError, match="已完成对账"), _open(db, "reviewer") as desk:
        desk.set_limit(MONTH, 999999)
    with pytest.raises(ValueError, match="日期"), _open(db) as desk:
        Journal(desk).post_payroll(batch, "2026-10-01")
    with _open(db) as desk:
        assert Journal(desk).period(MONTH, "report")["凭证数"] == 1


def test_concurrent_payroll_post_and_correct_liabilities(db: Path) -> None:
    batch = _paid(db)
    gate = Barrier(2, timeout=10)

    def post() -> int:
        gate.wait()
        with _open(db) as desk:
            return int(Journal(desk).post_payroll(batch, DAY)["新增凭证数"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(post) for _ in range(2)]
        assert sorted(job.result(timeout=15) for job in jobs) == [0, 2]
    with _open(db, "reviewer") as desk:
        rows = vouchers(desk.db, "甲", MONTH)
        assert len(rows) == 2
        assert "E001" not in str(rows) and "R0001" not in str(rows)
        lines = {e["account"]: e["credit"] for e in rows[1]["lines"]}
        assert lines["银行存款"] == 1836000
        assert lines["代扣个税"] == 11500 and lines["其他扣款"] == 1500
        assert lines["个人社保"] == 143000 and lines["个人公积金"] == 98000
        assert rows[1]["lines"][0]["debit"] == rows[0]["lines"][0]["debit"] == 2090000


def test_cross_year_cumulative_and_isolation(db: Path) -> None:
    init_book(db, "乙", db.parent / "乙", "制单", "复核", "审计")
    with _open(db) as desk:
        for month in ("2026-12", "2027-01", "2027-02"):
            Journal(desk).import_journal(_csv(db, month))
        report = Journal(desk).period("2027-01", "report")
        bank = next(x for x in report["科目发生额"] if x["科目"] == "银行存款")
        assert bank["以前累计"] == "108.05" and bank["截至本期累计"] == "216.10"
        assert report["收入"] == "108.05" and len(report["近期活动月份"]) == 2
    with pytest.raises(ValueError, match="更早"), _open(db) as desk:
        Journal(desk).period("2027-01", "request_close")
    with _open(db) as desk:
        request = Journal(desk).period("2026-12", "request_close")
    with _open(db, "reviewer") as desk:
        Journal(desk).period("2026-12", "close", expected=request["凭证集摘要"])
    with pytest.raises(ValueError, match="锁定"), _open(db) as desk:
        desk.submit(MONTH, PAY)
    with pytest.raises(ValueError, match="锁定"), _open(db, "reviewer") as desk:
        desk.set_limit(MONTH, 900000)
    with _open(db, book="乙") as desk:
        assert Journal(desk).period("2026-12", "report")["凭证数"] == 0
        assert Journal(desk).import_journal(_csv(db, "2026-12"))["新增凭证数"] == 1
    with _open(db) as desk:
        assert Journal(desk).period("2026-11", "report")["月结状态"] == "locked"


def test_report_is_escaped_and_rollback_leaves_no_dashboard(db: Path) -> None:
    target = db.parent / "月度.html"
    with _open(db) as desk:
        Journal(desk).import_journal(_csv(db, account="<script>alert(1)</script>"))
    with pytest.raises(RuntimeError), _open(db) as desk:
        Journal(desk).period(MONTH, "report", target)
        raise RuntimeError("回滚")
    assert not target.exists()
    with _open(db) as desk:
        Journal(desk).period(MONTH, "report", target)
    text = target.read_text("utf-8")
    assert "&lt;script&gt;" in text and "<script" not in text and "https://" not in text


def test_failed_second_voucher_rolls_back_first(db: Path) -> None:
    batch = _paid(db)
    # 预录另一类别的“个人社保”使第二张发放凭证失败，首张计提也不能遗留。
    with _open(db) as desk:
        Journal(desk).import_journal(_csv(db, account="个人社保"))
    with pytest.raises(ValueError, match="类别"), _open(db) as desk:
        Journal(desk).post_payroll(batch, DAY)
    with _open(db) as desk:
        assert len(vouchers(desk.db, "甲", MONTH)) == 1


def test_prior_pending_month_disappearing_prevents_later_close(db: Path) -> None:
    with _open(db) as desk:
        journal = Journal(desk)
        journal.import_journal(_csv(db))
        journal.import_journal(_csv(db, "2026-10"))
    # 只在 pytest 的临时模拟账库中验证漏月。
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM finance_vouchers WHERE month=?", (MONTH,))
    with pytest.raises(ValueError, match="月份"), _open(db) as desk:
        Journal(desk).period("2026-10", "request_close")


def test_excel_post_close_and_restore(db: Path) -> None:
    from openpyxl import Workbook

    path = db.parent / "凭证.xlsx"
    with closing(Workbook()) as book:
        sheet = book.active
        sheet.append(["单月凭证"])
        sheet.append(HEADER.strip().split(","))
        sheet.append([DAY, "001", "银行存款", "资产", 108.05, None])
        sheet.append([DAY, "001", "服务收入", "收入", None, 108.05])
        book.save(path)
    with _open(db) as desk:
        journal = Journal(desk)
        assert journal.import_journal(path)["新增凭证数"] == 1
        assert journal.import_journal(path)["新增凭证数"] == 0
        request = journal.period(MONTH, "request_close")
    with _open(db, "reviewer") as desk:
        Journal(desk).period(MONTH, "close", expected=request["凭证集摘要"])
    backup, restored = db.parent / "备份.db", db.parent / "恢复.db"
    cli.main(["backup", str(backup), "--db", str(db)])
    cli.main(["restore", str(backup), "--db", str(restored)])
    with _open(restored, "auditor") as desk:
        report = Journal(desk).period(MONTH, "report")
        assert report["收入"] == "108.05" and report["月结状态"] == "closed"
        assert report["凭证集摘要"] == request["凭证集摘要"]
    with pytest.raises(ValueError, match="锁定"), _open(restored) as desk:
        Journal(desk).import_journal(path)


def test_missing_receipt_registry_prevents_posting(db: Path) -> None:
    batch = _paid(db)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM payroll_receipts WHERE reference='R0001'")
    with pytest.raises(ValueError, match="流水"), _open(db) as desk:
        Journal(desk).post_payroll(batch, DAY)


def test_tamper_after_request_stops_closure(db: Path) -> None:
    with _open(db) as desk:
        journal = Journal(desk)
        journal.import_journal(_csv(db))
        journal.period(MONTH, "request_close")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM finance_vouchers")
    with pytest.raises(ValueError), _open(db, "reviewer") as desk:
        Journal(desk).period(MONTH, "close")
    with pytest.raises(ValueError), _open(db) as desk:
        Journal(desk).period("2026-11", "report")


@pytest.mark.parametrize("scenario", ["invalid", "mixed", "salary", "crossday"])
def test_import_is_atomic(db: Path, scenario: str) -> None:
    rows = {
        "invalid": "2026-09-12,002,银行存款,资产,51,\n2026-09-12,002,收入,收入,,50.99\n",
        "mixed": "2026-10-01,002,银行存款,资产,5,\n2026-10-01,002,收入,收入,,5\n",
        "salary": "2026-09-03,002,工资费用,费用,5,\n2026-09-03,002,收入,收入,,5\n",
        "crossday": "2026-09-03,002,银行存款,资产,5,\n2026-09-04,002,收入,收入,,5\n",
    }
    path = _csv(db)
    with path.open("a", encoding="utf-8") as file:
        file.write(rows[scenario])
    with pytest.raises(ValueError), _open(db) as desk:
        Journal(desk).import_journal(path)
    with _open(db) as desk:
        assert not vouchers(desk.db, "甲", MONTH)
