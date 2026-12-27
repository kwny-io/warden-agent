"""第四阶段独立联测。使用临时账套、真实事务、角色凭据和随包演练文件。"""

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
from warden_agent.finance.cash_dashboard import cash_dashboard
from warden_agent.finance.erp import read_erp
from warden_agent.finance.journal_controls import journal_audit
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.journal_store import months, vouchers
from warden_agent.finance.monitor import Monitor
from warden_agent.finance.workflow import Payroll, init_book, open_payroll

type Data = dict[str, Any]

BOOK, MONTH = "审计演示", "2026-09"
EX = Path(__file__).parents[1] / "src/warden_agent/finance/examples"
MAP = EX / "erp_mapping.json"
SEP = EX / "erp_2026_09.csv"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "测试.db"
    init_book(path, BOOK, tmp_path / BOOK, "甲", "乙", "丙")
    return path


def _open(db: Path, role: str = "maker", book: str = BOOK) -> AbstractContextManager[Payroll]:
    return open_payroll(db, book, db.parent / book / f"{role}.key")


def _preview(db: Path, csv: Path = SEP) -> Data:
    with _open(db) as desk:
        return Journal(desk).erp(csv, MAP, "erp_preview")


def _post(db: Path, num: int = 9) -> Data:
    csv = EX / f"erp_2026_{num:02d}.csv"
    digest = _preview(db, csv)["文件摘要"]
    with _open(db) as desk:
        return Journal(desk).erp(csv, MAP, "erp_import", expected=digest)


def _read(db: Path, action: str = "risks") -> Data:
    with _open(db, "reviewer") as desk:
        return Monitor(Journal(desk)).inspect(MONTH, action)


def test_cli_offline(
    db: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def offline(*args: Any, **kwargs: Any) -> None:
        pytest.fail("离线演练不能访问网络")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)

    def run(role: str, action: str, *args: str, reject: bool = False) -> Data:
        key = db.parent / BOOK / f"{role}.key"
        argv = ["ledger", "--db", str(db), "--book", BOOK, "--key", str(key), action, *args]
        if reject:
            with pytest.raises(SystemExit) as exc:
                cli.main(argv)
            failed = capsys.readouterr()
            assert exc.value.code == 2 and failed.err and not failed.out
            return {}
        cli.main(argv)
        output = json.loads(capsys.readouterr().out)
        assert isinstance(output, dict)
        return output

    for csv in sorted(EX.glob("erp_2026_*.csv")):
        files = ["--csv", str(csv), "--mapping", str(MAP)]
        preview = run("maker", "erp-preview", *files)
        assert preview["分录数"] == 12 and preview["预计新增"] == 6
        result = run("maker", "erp-import", *files, "--digest", preview["文件摘要"])
        assert result["新增凭证数"] == 6
    month = ["--month", MONTH]
    scan = run("reviewer", "scan", *month)
    assert scan["筛查说明"]["已评分数"] == 4
    issues = [row["finding"] for row in scan["发现项"]]
    assert [f["code"] for f in issues] == [
        "DUPLICATE_VOUCHER",
        "DUPLICATE_VOUCHER",
        "OUTSIDE_RANGE",
    ]
    assert issues[0]["关联凭证号"] == issues[1]["凭证号"]
    assert issues[0]["借方合计"] == issues[1]["借方合计"] == "780.00"
    assert issues[2]["金额"] == "8000.00" and issues[2]["异常分"] < scan["筛查说明"]["抽查阈值"]
    note = "内部备注不应写入看板"
    feedback = [
        *month,
        "--item",
        str(scan["发现项"][0]["id"]),
        "--digest",
        scan["扫描摘要"],
        "--decision",
        "false_positive",
        "--note",
        note,
    ]
    run("reviewer", "feedback", *feedback, reject=True)
    run("auditor", "feedback", *feedback)
    run("auditor", "feedback", *feedback, reject=True)
    assert run("reviewer", "risks", *month)["统计"]["已复核中误报占比"] == "100.0%"
    assert run("auditor", "risk-history", *month)["审计历史"][-1]["item"]["note"] == note
    html = db.parent / "现金流.html"
    args = [*month, "--account", "银行存款", "--html", str(html), "--closing"]
    run("reviewer", "forecast", *args, "1200.001", reject=True)
    assert not html.exists()
    output = run("reviewer", "forecast", *args, "8000.00")
    assert output["审计统计"]["待复核"] == 2
    assert [r["期末"] for r in output["基准"]] == ["9300.00", "10650.00", "12008.33"]
    assert [r["期末"] for r in output["压力"]] == ["2036.66", "-3901.68", "-9833.63"]
    assert output["汇总"]["逐月回测次数"] == 3
    assert output["汇总"]["净流量平均绝对误差"] == "561.11"
    text = html.read_text(encoding="utf-8")
    assert note not in text and "2026-11" in text and "12,008.33" in text
    assert all(
        tag not in text.lower() for tag in ("<script", "http://", "https://", "src=", "href=")
    )
    assert "default-src 'none'" in text
    escaped = cash_dashboard({**output, "账套": "<script>1</script>"}).decode()
    assert "<script" not in escaped and "&lt;script&gt;" in escaped
    run("reviewer", "forecast", *args, "100.00", reject=True)
    assert html.read_text(encoding="utf-8") == text
    actions = run("auditor", "audit", *month)["月结审计"]
    assert {e["action"] for e in actions if e.get("evidence")} >= {
        "erp_preview",
        "erp_import",
        "feedback",
        "forecast",
        "risk_history",
    }


def test_digest_alone_does_not_authorize_import(db: Path) -> None:
    fingerprint = read_erp(SEP, MAP, BOOK)["digest"]
    with pytest.raises(ValueError, match="预览"), _open(db) as desk:
        Journal(desk).erp(SEP, MAP, "erp_import", expected=fingerprint)
    preview = _preview(db)
    assert preview["预览"][0]["来源单号"] == "00260901"
    with _open(db) as desk:
        assert months(desk.db, BOOK) == []
        assert [e["action"] for e in journal_audit(desk.db, BOOK)] == ["erp_preview"]
    for original in (MAP, SEP):
        changed = db.parent / original.name
        changed.write_bytes(original.read_bytes() + b"\n")
        csv, mapping = (SEP, changed) if original == MAP else (changed, MAP)
        with pytest.raises(ValueError, match="变更"), _open(db) as desk:
            Journal(desk).erp(csv, mapping, "erp_import", expected=fingerprint)
    with _open(db) as desk:
        assert not vouchers(desk.db, BOOK, MONTH)


def test_concurrent_import_and_replay(db: Path) -> None:
    digest = _preview(db)["文件摘要"]
    barrier = Barrier(2)

    def worker() -> int:
        barrier.wait(timeout=10)
        with _open(db) as desk:
            result = Journal(desk).erp(SEP, MAP, "erp_import", expected=digest)
            return int(result["新增凭证数"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(worker) for _ in range(2)]
        assert sorted(f.result() for f in futures) == [0, 6]
    assert _preview(db)["预计新增"] == 0
    assert len(_read(db, "risk_history")["审计历史"]) == 1
    with _open(db, "reviewer") as desk:
        details = Journal(desk).period(MONTH, "review")["凭证明细"]
        assert len(details) == 6 and details[0]["来源"] == "ERP local_erp 单号 00260901"


def test_conflicting_source_rolls_back_earlier_vouchers(db: Path) -> None:
    original = _preview(db)["文件摘要"]
    conflict = db.parent / "另一批.csv"
    lines = SEP.read_text(encoding="utf-8").splitlines()
    conflict.write_text(
        "\n".join([lines[0], *lines[-2:]]).replace("25680", "25681"), encoding="utf-8"
    )
    other = _preview(db, conflict)["文件摘要"]
    with _open(db) as desk:
        Journal(desk).erp(conflict, MAP, "erp_import", expected=other)
    with pytest.raises(ValueError, match="冲突"), _open(db) as desk:
        Journal(desk).erp(SEP, MAP, "erp_import", expected=original)
    with _open(db) as desk:
        assert [v["number"] for v in vouchers(desk.db, BOOK, MONTH)] == ["记006"]
    assert _read(db)["统计"]["发现项"] == 0


def test_backfill_retains_only_matching_feedback_and_rejects_stale_scan(db: Path) -> None:
    assert _post(db)["持续审计"] == [{"月份": MONTH, "待复核": 2}]
    first = _read(db)
    with _open(db, "reviewer") as desk:
        before = Monitor(Journal(desk)).predict(MONTH, "银行存款", 100)
    one, two = first["发现项"]
    with _open(db, "auditor") as desk:
        Monitor(Journal(desk)).feedback(MONTH, first["扫描摘要"], one["id"], "normal", "已核对")
    for month in range(4, 9):
        changed = _post(db, month)
        assert changed["持续审计"][-1]["月份"] == MONTH
    current = _read(db)
    with _open(db, "reviewer") as desk:
        after = Monitor(Journal(desk)).predict(MONTH, "银行存款", 100)
    assert after["凭证集摘要"] == before["凭证集摘要"]
    assert after["历史凭证摘要"] != before["历史凭证摘要"]
    assert current["扫描摘要"] != first["扫描摘要"]
    assert current["发现项"][0]["id"] == one["id"]
    assert current["统计"]["正常业务"] == 1 and current["统计"]["待复核"] == 2
    with pytest.raises(ValueError, match="扫描摘要"), _open(db, "auditor") as desk:
        Monitor(Journal(desk)).feedback(MONTH, first["扫描摘要"], two["id"], "normal", "已核对")
    rescanned = _read(db, "scan")
    assert rescanned["发现项"] == current["发现项"]
    assert rescanned["筛查说明"]["命中项数"] == 3
    assert "待复核项数" not in rescanned["筛查说明"]


def test_manual_post_changes_duplicate_group_and_clears_prior_decision(db: Path) -> None:
    _post(db)
    scan = _read(db)
    old_id = scan["发现项"][0]["id"]
    with _open(db, "auditor") as desk:
        Monitor(Journal(desk)).feedback(MONTH, scan["扫描摘要"], old_id, "confirmed", "检查")
    csv = db.parent / "补记.csv"
    csv.write_text(
        "日期,凭证号,科目,类别,借方,贷方\n2026-09-05,记007,办公费,费用,780,\n"
        "2026-09-05,记007,银行存款,资产,,780\n",
        encoding="utf-8",
    )
    with _open(db) as desk:
        assert Journal(desk).import_journal(csv)["持续审计"][0]["待复核"] == 3
    assert all(item["id"] != old_id for item in _read(db)["发现项"])
    assert _read(db, "risk_history")["审计历史"][1]["item"]["status"] == "confirmed"


def test_forest_alone_creates_a_persisted_case_inside_historical_range(db: Path) -> None:
    def post(month: str, amounts: list[str]) -> None:
        rows = ["日期,凭证号,科目,类别,借方,贷方"]
        for day, amount in enumerate(amounts, 1):
            date = f"{month}-{day:02d}"
            rows.extend(
                [
                    f"{date},记{day},办公费,费用,{amount},",
                    f"{date},记{day},银行存款,资产,,{amount}",
                ]
            )
        file = db.parent / f"{month}.csv"
        file.write_text("\n".join(rows), encoding="utf-8")
        with _open(db) as desk:
            Journal(desk).import_journal(file)

    post("2026-08", ["1.00"] * 15 + ["100.00"])
    post(MONTH, ["99.99", "1.00"])
    (item,) = _read(db)["发现项"]
    finding = item["finding"]
    assert item["status"] == "pending"
    assert finding["code"] == "ISOLATION_FOREST" and finding["金额"] == "99.99"
    assert finding["历史区间"] == ["1.00", "100.00"]
    assert finding["异常分"] >= _read(db, "scan")["筛查说明"]["抽查阈值"]


def test_period_lock_takes_priority_even_after_preview(db: Path) -> None:
    posted = _post(db)
    with _open(db) as desk:
        Journal(desk).period(MONTH, "request_close")
    with _open(db, "reviewer") as desk:
        assert (
            Journal(desk).period(MONTH, "close", expected=posted["凭证集摘要"])["月结状态"]
            == "closed"
        )
    with pytest.raises(ValueError, match="锁定"), _open(db) as desk:
        Journal(desk).erp(SEP, MAP, "erp_import", expected=posted["文件摘要"])
    with pytest.raises(ValueError, match="锁定"):
        _preview(db, EX / "erp_2026_04.csv")
    assert _read(db)["统计"]["待复核"] == 2


def test_forecast_respects_as_of_and_pauses_when_data_missing(db: Path) -> None:
    for num in (4, 5, 6):
        _post(db, num)
    with _open(db, "reviewer") as desk:
        initial = Monitor(Journal(desk)).predict("2026-06", "银行存款", 12345)
    assert initial["汇总"]["状态"] == "已预测"
    _post(db, 9)
    with _open(db, "auditor") as desk:
        monitor = Monitor(Journal(desk))
        assert monitor.predict("2026-06", "银行存款", 12345) == initial
        paused = monitor.predict(MONTH, "银行存款", 12345)
        assert paused["压力"] == paused["基准"] == []
        assert "历史月份不连续" in cash_dashboard(paused).decode()
        absent = monitor.predict("2026-06", "库存现金", 0)
        assert len(absent["待复核"]) == 3 and not absent["基准"]
        with pytest.raises(ValueError, match="资产"):
            monitor.predict(MONTH, "服务收入", 0)


@pytest.mark.parametrize("action", ["risks", "risk_history", "scan", "forecast"])
def test_maker_cannot_access_reviewer_actions(db: Path, action: str) -> None:
    _post(db)
    with pytest.raises(PermissionError), _open(db) as desk:
        m = Monitor(Journal(desk))
        if action == "forecast":
            m.predict(MONTH, "银行存款", 0)
        else:
            m.inspect(MONTH, action)


def test_roles_and_books_are_isolated(db: Path) -> None:
    init_book(db, "其他账套", db.parent / "其他账套", "D", "E", "F")
    with _open(db, "reviewer") as desk:
        preview = Journal(desk).erp(SEP, MAP, "erp_preview")
    with pytest.raises(PermissionError), _open(db, "reviewer") as desk:
        Journal(desk).erp(SEP, MAP, "erp_import", expected=preview["文件摘要"])
    with pytest.raises(ValueError, match="账套"), _open(db, book="其他账套") as desk:
        Journal(desk).erp(SEP, MAP, "erp_preview")
    _post(db)
    with pytest.raises(ValueError, match="没有"), _open(db, "auditor", "其他账套") as desk:
        Monitor(Journal(desk)).inspect(MONTH, "risks")
    with (
        pytest.raises(PermissionError),
        open_payroll(db, "其他账套", db.parent / BOOK / "auditor.key"),
    ):
        pytest.fail("凭据不应跨账套生效")


def test_missing_preview_evidence_blocks_writes(db: Path) -> None:
    digest = _preview(db)["文件摘要"]
    with _open(db) as desk:
        desk.db.execute("DELETE FROM finance_journal_evidence WHERE book=?", (BOOK,))
    with pytest.raises(ValueError, match="审计链"), _open(db) as desk:
        Journal(desk).erp(SEP, MAP, "erp_import", expected=digest)
    with _open(db) as desk:
        assert not months(desk.db, BOOK)


def test_broken_risk_log_rolls_back_backfill(db: Path) -> None:
    _post(db)
    with _open(db) as desk:
        desk.db.execute("UPDATE finance_risk_events SET payload='{}' WHERE book=?", (BOOK,))
    with pytest.raises(ValueError, match="风险审计"):
        _post(db, 8)
    with _open(db) as desk:
        assert months(desk.db, BOOK) == [MONTH]
        assert not [
            e
            for e in journal_audit(desk.db, BOOK)
            if e["month"] == "2026-08" and e["action"] == "post"
        ]


def test_upgrade_legacy_ledger_and_snapshot_restore(db: Path) -> None:
    # 通过旧版已有的基础表生成无扫描记录的凭证月份。
    from warden_agent.finance.journal_service import _digest
    from warden_agent.finance.journal_store import post_voucher

    with _open(db) as desk:
        for voucher in read_erp(SEP, MAP, BOOK)["vouchers"]:
            post_voucher(
                desk.db,
                BOOK,
                voucher["day"],
                voucher["number"],
                voucher["lines"],
                "manual:2026-09:" + voucher["number"],
            )
        Journal(desk)._record(MONTH, _digest(vouchers(desk.db, BOOK, MONTH)), "post")
    with pytest.raises(ValueError, match="scan"):
        _read(db)
    with _open(db, "reviewer") as desk:
        assert Monitor(Journal(desk)).predict(MONTH, "银行存款", 0)["审计统计"] is None
    current = _read(db, "scan")
    with _open(db, "auditor") as desk:
        Monitor(Journal(desk)).feedback(
            MONTH, current["扫描摘要"], current["发现项"][0]["id"], "normal", "保留复核依据"
        )
    copy = db.parent / "恢复.db"
    with closing(sqlite3.connect(db)) as source, closing(sqlite3.connect(copy)) as target:
        source.backup(target)
    assert _read(copy)["统计"]["正常业务"] == 1
    assert _read(copy, "risk_history")["审计历史"][-1]["item"]["note"] == "保留复核依据"
