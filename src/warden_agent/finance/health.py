"""在同一数据库快照核对所有账套。只返回汇总，不读旧机路径或个人凭据。"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any

from warden_agent.finance.batches import get_batch
from warden_agent.finance.controls import audit_log, status_for
from warden_agent.finance.delivery import verify_delivery
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.journal_store import closed_through
from warden_agent.finance.payroll_posting import replay_payroll
from warden_agent.finance.risk_store import risk_history
from warden_agent.finance.tables import money
from warden_agent.finance.verified_history import verified_history
from warden_agent.finance.workflow import Payroll, _canonical, _digest

type Report = dict[str, Any]

# 不用外部快照里的表名构造 SQL。旧账库可能未启用后续模块。
_OWNER_QUERIES = {
    "finance_pay_rules": "SELECT DISTINCT book FROM finance_pay_rules",
    "finance_batches": "SELECT DISTINCT book FROM finance_batches",
    "payroll_checks": "SELECT DISTINCT book FROM payroll_checks",
    "payroll_receipts": "SELECT DISTINCT book FROM payroll_receipts",
    "finance_audit_log": "SELECT DISTINCT book FROM finance_audit_log",
    "finance_audit_heads": "SELECT DISTINCT book FROM finance_audit_heads",
    "finance_journal_audit_log": "SELECT DISTINCT book FROM finance_journal_audit_log",
    "finance_journal_audit_heads": "SELECT DISTINCT book FROM finance_journal_audit_heads",
    "finance_journal_evidence": "SELECT DISTINCT book FROM finance_journal_evidence",
    "finance_book_archives": "SELECT DISTINCT book FROM finance_book_archives",
    "finance_vouchers": "SELECT DISTINCT book FROM finance_vouchers",
    "finance_accounts": "SELECT DISTINCT book FROM finance_accounts",
    "finance_closures": "SELECT DISTINCT book FROM finance_closures",
    "finance_closure_heads": "SELECT DISTINCT book FROM finance_closure_heads",
    "finance_risk_heads": "SELECT DISTINCT book FROM finance_risk_heads",
    "finance_risk_events": "SELECT DISTINCT book FROM finance_risk_events",
    "finance_delivery": "SELECT DISTINCT book FROM finance_delivery",
}


def _payroll(desk: Payroll) -> int:
    db, book = desk.db, desk.book
    events = audit_log(db, book)
    expected = []
    for version, month, cents in db.execute(
        "SELECT version,effective,limit_cents FROM finance_pay_rules WHERE book=? ORDER BY version",
        (book,),
    ):
        rule = {"规则版本": version, "生效月": month, "单人净薪上限": money(cents)}
        expected.append(_digest(_canonical(rule).encode()))
    if expected != [e["digest"] for e in events if e["action"] == "rule"]:
        raise ValueError("工资规则与审批日志不一致")
    ids = {r[0] for r in db.execute("SELECT id FROM finance_batches WHERE book=?", (book,))}
    if ids != {e["batch_id"] for e in events if e["batch_id"]}:
        raise ValueError("工资批次清单与日志不一致")
    indexed = db.execute("SELECT batch_id FROM payroll_checks WHERE book=?", (book,))
    if any(r[0] not in ids for r in indexed):
        raise ValueError("对账记录缺少工资批次")
    receipts: set[tuple[int, str]] = set()
    for batch_id in ids:
        batch = get_batch(db, book, batch_id)
        replay_payroll(batch["payload"], batch["month"])
        checks = desk._checks(batch)
        status_for(db, book, batch_id, batch["digest"])
        if checks and not checks[-1]["待复核"]:
            desk.verified_payment(batch_id)
            receipts.update((batch_id, ref) for ref in checks[-1]["流水号"])
    saved = db.execute("SELECT batch_id,reference FROM payroll_receipts WHERE book=?", (book,))
    if receipts != set(saved):
        raise ValueError("银行回单索引不一致")
    return len(ids)


def _journals(desk: Payroll, tables: set[str]) -> tuple[int, int, int]:
    db, book = desk.db, desk.book
    if "finance_vouchers" not in tables:
        if any(
            t.startswith(("finance_journal_", "finance_risk_", "finance_closure", "finance_book_"))
            for t in tables
        ):
            raise ValueError("缺少凭证表")
        return 0, 0, 0
    ledger = Journal(desk)
    periods = verified_history(db, book, archives_out={})
    cutoff = closed_through(db, book) or ""
    count = locked = events = 0
    accounts: set[tuple[str, str]] = set()
    ledger.verify_salaries(periods)
    for month, rows in periods.items():
        count += len(rows)
        locked += int(month <= cutoff)
        accounts.update((line["account"], line["kind"]) for row in rows for line in row["lines"])
    saved = db.execute("SELECT account,kind FROM finance_accounts WHERE book=?", (book,))
    if accounts != set(saved):
        raise ValueError("凭证科目索引不一致")
    if "finance_risk_events" in tables:
        risk_months = db.execute(
            """SELECT month FROM finance_risk_events WHERE book=?
               UNION SELECT month FROM finance_risk_heads WHERE book=?""",
            (book, book),
        )
        for (month,) in risk_months:
            if month not in periods:
                raise ValueError("审计记录缺少凭证月份")
            events += len(risk_history(db, book, month))
    return count, locked, events


def validate(db: sqlite3.Connection) -> Report:
    """全库检查不补表、不写业务日志。允许尚未启用凭证或交付功能的旧工资库。"""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "payroll_access" not in tables:
        raise ValueError("不是 Warden 财务账库")
    books: dict[str, dict[str, str]] = defaultdict(dict)
    for book, actor, role, token_hash in db.execute(
        "SELECT book,actor,role,token_hash FROM payroll_access"
    ):
        if not book or not actor or not re.fullmatch("[0-9a-f]{64}", token_hash):
            raise ValueError("账套身份信息不完整")
        books[book][role] = actor
    if not books:
        raise ValueError("财务账库没有有效账套")
    for name, query in _OWNER_QUERIES.items():
        if name in tables and any(r[0] not in books for r in db.execute(query)):
            raise ValueError("财务记录所属账套缺失")
    batches = posted = closed = reviews = outstanding = 0
    for book, roles in books.items():
        if (
            set(roles) != {"maker", "reviewer", "auditor"}
            or len({s.casefold() for s in roles.values()}) != 3
        ):
            raise ValueError("账套岗位配置不完整")
        desk = Payroll(db, book, roles["reviewer"], "reviewer")
        batches += _payroll(desk)
        vouchers, locks, events = _journals(desk, tables)
        posted += vouchers
        closed += locks
        reviews += events
    if "finance_risk_heads" in tables and "finance_risk_events" not in tables:
        raise ValueError("缺少风险事件表")
    if "finance_delivery" in tables:
        verify_delivery(db)
        for owner, actor, role, done in db.execute(
            "SELECT book,actor,role,done FROM finance_delivery"
        ):
            if books[owner].get(role) != actor:
                raise ValueError("交付任务所属身份无效")
            outstanding += int(not done)
    return {
        "账套数": len(books),
        "工资批次": batches,
        "凭证数": posted,
        "已结月份": closed,
        "风险事件": reviews,
        "待交付": outstanding,
    }


def check(path: Path) -> Report:
    """允许 SQLite 打开已有库恢复热日志，业务查询使用同一只读事务。"""
    uri = path.resolve(strict=True).as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, timeout=10)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        mode = db.execute("PRAGMA journal_mode").fetchone()[0]
        if (
            db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()
        ):
            raise ValueError("SQLite 完整性检查失败")
        return {"完整性": "通过", "日志模式": mode, **validate(db)}
