"""模拟已提交业务、尚未发布文件的窗口，只在临时目录创建账库。"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from warden_agent.finance.delivery import enqueue, pending
from warden_agent.finance.export_policy import describe_pending, ensure_new_export, validate_retry
from warden_agent.finance.workflow import Payroll, _authenticated, init_book

BOOK = "测试账套"
MONTH = "2026-09"
CSV = (
    "月份,工号,月基本工资,应计薪天数,实际计薪天数,加班小时,加班时薪,奖金,津贴,"
    "个人社保,个人公积金,代扣个税,其他扣款\n"
    "2026-09,E001,100,20,20,0,0,0,0,0,0,0,0\n"
)


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Payroll]:
    path = tmp_path / "账库.db"
    keys = tmp_path / "keys"
    init_book(path, BOOK, keys, "甲", "乙", "丙")
    src = tmp_path / "工资.csv"
    src.write_text(CSV, encoding="utf-8-sig")
    with _authenticated(path, BOOK, keys / "maker.key") as maker:
        batch = maker.submit(MONTH, src)["批次"]
    # 单独提交第一笔事务，模拟中断。跳过 open_payroll 的自动发布。
    with _authenticated(path, BOOK, keys / "reviewer.key") as reviewer:
        reviewer.process("approve", batch)
        reviewer.process("export", batch, output=tmp_path / "首次.json")
    with _authenticated(path, BOOK, keys / "reviewer.key") as reviewer:
        yield reviewer


def test_guard_recovery_and_legal_reexport(desk: Payroll, tmp_path: Path) -> None:
    db = desk.db
    before = db.total_changes
    (raw,) = pending(db, BOOK, desk.actor, desk.role)
    (info,) = describe_pending(desk)
    assert info == {**raw, "可补交": True, "原因": ""}
    batch = info["batch"]
    validate_retry(desk, info)
    with pytest.raises(ValueError, match="pending-exports.*retry-export"):
        ensure_new_export(db, BOOK, batch)
    ensure_new_export(db, "另一账套", batch)
    ensure_new_export(db, BOOK, batch + 1)
    assert db.total_changes == before and db.in_transaction
    assert not (tmp_path / "首次.json").exists()
    out = tmp_path / "补交.json"
    desk.retry_export(info["id"], out)
    assert out.is_file() and not describe_pending(desk)
    with pytest.raises(ValueError, match="已完成"):
        validate_retry(desk, info)
    ensure_new_export(db, BOOK, batch)
    desk.process("export", batch, output=tmp_path / "再次.json")
    (new,) = describe_pending(desk)
    assert new["id"] != info["id"] and new["可补交"]


def test_other_person_still_blocks_batch_but_cannot_view(desk: Payroll) -> None:
    (task,) = describe_pending(desk)
    for identity in (("其他", "乙", "reviewer"), (BOOK, "丙", "reviewer"), (BOOK, "乙", "maker")):
        other = Payroll(desk.db, *identity)
        assert not describe_pending(other)
        with pytest.raises(PermissionError):
            validate_retry(other, task)
    with pytest.raises(ValueError, match="未完成"):
        ensure_new_export(desk.db, BOOK, task["batch"])


def test_cannot_turn_salary_into_dashboard_or_forge_job(desk: Payroll) -> None:
    (task,) = describe_pending(desk)
    for changes in (
        {"batch": None},
        {"batch": True},
        {"id": True},
        {"digest": "0" * 64},
        {"target": "x.html"},
    ):
        with pytest.raises(ValueError):
            validate_retry(desk, {**task, **changes})


@pytest.mark.parametrize("change", ["rule", "newer", "bank"])
def test_stale_cache_never_authorizes_retry(desk: Payroll, tmp_path: Path, change: str) -> None:
    (old,) = describe_pending(desk)
    batch = old["batch"]
    if change == "rule":
        desk.set_limit(MONTH, 20000)
        reason = "规则"
    elif change == "newer":
        src = tmp_path / "修改.csv"
        src.write_text(CSV.replace(",100,", ",101,"), encoding="utf-8-sig")
        Payroll(desk.db, BOOK, "甲", "maker").submit(MONTH, src)
        reason = "修订"
    else:
        source = tmp_path / "银行.csv"
        source.write_text("月份,工号,流水号,金额\n2026-09,E001,A,99", encoding="utf-8-sig")
        desk.process("reconcile", batch, receipts=source)
        reason = "对账"
    (info,) = describe_pending(desk)
    assert not info["可补交"] and reason in info["原因"]
    with pytest.raises(ValueError, match="禁止补交"):
        validate_retry(desk, old)
    with pytest.raises(ValueError, match="未完成"):
        ensure_new_export(desk.db, BOOK, batch)
    if change != "bank":
        if change == "rule":
            desk.db.execute("DELETE FROM finance_pay_rules")
        else:
            desk.db.execute("DELETE FROM finance_batches WHERE id<>?", (batch,))
        with pytest.raises(ValueError, match="禁止补交"):
            validate_retry(desk, old)


@pytest.mark.parametrize("fault", ["body", "metadata", "authorization", "approval"])
def test_block_one_job_without_hiding_dashboard(desk: Payroll, tmp_path: Path, fault: str) -> None:
    db = desk.db
    owner = BOOK, desk.actor, desk.role
    (old,) = describe_pending(desk)
    if fault == "body":
        db.execute("UPDATE finance_delivery SET data=?", (b"tampered",))
        reason = "正文"
    elif fault == "metadata":
        db.execute("UPDATE finance_delivery SET target='不可信的路径'")
        reason = "元数据"
    elif fault == "authorization":
        enqueue(db, *owner, tmp_path / "未经授权.json", b"fake", batch=old["batch"])
        reason = "授权摘要"
    else:
        src = tmp_path / "下月.csv"
        src.write_text(CSV.replace(MONTH, "2026-10"), encoding="utf-8-sig")
        batch = Payroll(db, BOOK, "甲", "maker").submit("2026-10", src)["批次"]
        enqueue(db, *owner, tmp_path / "未批准.json", b"fake", batch=batch)
        reason = "审批"
    enqueue(db, *owner, tmp_path / "看板.html", b"<html></html>")
    *_, blocked, html = describe_pending(desk)
    assert not blocked["可补交"] and reason in blocked["原因"]
    assert "不可信的路径" not in str(blocked)
    assert html["可补交"] and html["batch"] is None
    assert set(html) == {"id", "target", "digest", "batch", "可补交", "原因"}
    validate_retry(desk, html)
    output = tmp_path / "可补交的看板.html"
    desk.retry_export(html["id"], output)
    assert output.read_bytes() == b"<html></html>"
    with pytest.raises(ValueError):
        validate_retry(desk, blocked)


def test_forged_completion_cannot_reopen_export(desk: Payroll) -> None:
    (task,) = describe_pending(desk)
    desk.db.execute("UPDATE finance_delivery SET done=1,data=NULL")
    with pytest.raises(ValueError, match="元数据"):
        ensure_new_export(desk.db, BOOK, task["batch"])


def test_future_rule_does_not_cancel_valid_retry(desk: Payroll) -> None:
    desk.set_limit("2026-10", 1)
    (task,) = describe_pending(desk)
    assert task["可补交"] and not task["原因"]
    validate_retry(desk, task)
