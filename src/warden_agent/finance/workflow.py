"""单机版工资复核。每个入口共用同一 SQLite 事务、账套身份和批次版本检查。"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from warden_agent.finance.batches import (
    add_rule,
    current_batch,
    get_batch,
    init_batches,
    rule_for,
    save_batch,
)
from warden_agent.finance.controls import (
    audit_log,
    authorize,
    init_controls,
    record_action,
    status_for,
)
from warden_agent.finance.data import load_books
from warden_agent.finance.delivery import deliver, enqueue, init_delivery, pending
from warden_agent.finance.export_policy import describe_pending, ensure_new_export, validate_retry
from warden_agent.finance.journal_controls import init_journal_controls
from warden_agent.finance.journal_store import closed_through, init_journal
from warden_agent.finance.payroll_bank import reconcile_batch
from warden_agent.finance.payroll_posting import build_planned, build_snapshot, replay_payroll
from warden_agent.finance.receipt_rules import screen, verify
from warden_agent.finance.tables import CsvSource, CsvUpload, money
from warden_agent.finance.transactions import transaction as _transaction

type Report = dict[str, Any]


def _canonical(data: Report) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _private_file(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def init_book(path: Path, book: str, keys: Path, maker: str, reviewer: str, auditor: str) -> None:
    """只允许可信管理员初始化。每个账套的三个角色各有一份独立的随机凭据。"""
    actors = {"maker": maker, "reviewer": reviewer, "auditor": auditor}
    if any(not s or not s.isprintable() or s != s.strip() for s in (book, *actors.values())):
        raise ValueError("账套和人员标识必须非空且无控制字符及首尾空格")
    if len({name.casefold() for name in actors.values()}) != len(actors):
        raise ValueError("制单、审批和审计人员必须各不相同")
    with suppress(FileExistsError):
        _private_file(path, b"")
    with _transaction(path) as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS payroll_access(
                book TEXT NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE, PRIMARY KEY(book, actor), UNIQUE(book, role)
            )"""
        )
        if db.execute("SELECT 1 FROM payroll_access WHERE book=?", (book,)).fetchone():
            raise ValueError("已有账套不能重新初始化")
        init_batches(db)
        init_controls(db)
        db.execute(
            """CREATE TABLE IF NOT EXISTS payroll_checks(
                book TEXT NOT NULL, batch_id INTEGER NOT NULL, check_no INTEGER NOT NULL,
                result TEXT NOT NULL, PRIMARY KEY(book, batch_id, check_no)
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS payroll_receipts(
                book TEXT NOT NULL, reference TEXT NOT NULL, batch_id INTEGER NOT NULL,
                PRIMARY KEY(book, reference)
            )"""
        )
        keys.mkdir(mode=0o700)
        for role, actor in actors.items():
            key = secrets.token_bytes(32)
            _private_file(keys / f"{role}.key", key)
            db.execute(
                "INSERT INTO payroll_access VALUES (?,?,?,?)", (book, actor, role, _digest(key))
            )


@contextmanager
def _authenticated(path: Path, book: str, key: Path) -> Iterator[Payroll]:
    """一条命令一个事务。身份来自账套内已登记的随机凭据，不接受自报角色。"""
    with key.open("rb") as stream:
        token = stream.read(33)
    with _transaction(path) as db:
        yield authenticate(db, book, token)


def authenticate(db: sqlite3.Connection, book: str, token: bytes) -> Payroll:
    """本机与服务入口共用同一份账套授权和旧库升级逻辑。"""
    access = db.execute(
        "SELECT actor,role FROM payroll_access WHERE book=? AND token_hash=?",
        (book, _digest(token)),
    ).fetchone()
    if access is None or len(token) != 32:
        raise PermissionError("工资凭据无效或无权访问此账套")
    # 旧工资库完成身份验证后按需升级，失败时与业务事务一同回滚。
    init_journal(db)
    init_journal_controls(db)
    init_delivery(db)
    return Payroll(db, book, *access)


@contextmanager
def open_payroll(path: Path, book: str, key: Path) -> Iterator[Payroll]:
    """先提交业务与任务，再以新事务核验授权、发布文件、确认交付。"""
    with _authenticated(path, book, key) as desk:
        yield desk
    for job, target in desk._exports:
        try:
            with _authenticated(path, book, key) as current:
                current.retry_export(job, target)
        except (OSError, ValueError, sqlite3.Error) as exc:
            raise OSError(
                f"业务已提交，导出任务 {job} 尚未确认。请用 ledger pending-exports 核对，"
                f"再用 retry-export 补交，勿重复执行业务。原因是 {exc}"
            ) from exc


def _snapshot(month: str, source: CsvSource, version: int, limit: int | None) -> Report:
    if isinstance(source, CsvUpload) or source.suffix.lower() == ".csv":
        books = load_books(payroll=source)
    elif source.suffix.lower() == ".xlsx":
        books = load_books(excel=source)
    else:
        raise ValueError("请提供 .csv 或 .xlsx 工资表")
    return build_snapshot(books, month, version, limit)


@dataclass(frozen=True)
class Payroll:
    """每次从数据库取真实批次、规则、问题数和状态，调用方只指定业务输入。"""

    db: sqlite3.Connection
    book: str
    actor: str
    role: str
    _exports: list[tuple[int, Path]] = field(default_factory=list, init=False, repr=False)

    def set_limit(self, month: str, cents: int) -> Report:
        authorize(self.role, "rule")
        if month <= (closed_through(self.db, self.book) or ""):
            raise ValueError("已锁定月份不能变更工资规则")
        version = add_rule(self.db, self.book, month, cents)
        # 回单核对通过后不能再覆盖工资，也不能用追溯规则让它永久失效。
        settled = self.db.execute(
            """SELECT DISTINCT b.month FROM finance_batches b JOIN payroll_receipts r
               ON b.book=r.book AND b.id=r.batch_id WHERE b.book=? AND b.month>=?""",
            (self.book, month),
        )
        if any(rule_for(self.db, self.book, m)[0] == version for (m,) in settled):
            raise ValueError("新规则会影响已完成对账的工资，请选择后续月份")
        rule = {"规则版本": version, "生效月": month, "单人净薪上限": money(cents)}
        self._log_book("rule", _digest(_canonical(rule).encode()))
        return rule

    def _log_book(self, action: str, digest: str) -> None:
        record_action(
            self.db, self.book, 0, digest, self.actor, self.role, action, current=True, issues=0
        )

    def audit(self) -> Report:
        authorize(self.role, "audit")
        self._log_book("audit", _digest(self.book.encode()))
        return {"账套": self.book, "审计日志": audit_log(self.db, self.book)}

    def submit(self, month: str, source: CsvSource) -> Report:
        authorize(self.role, "submit")
        return self._submit(month, _snapshot(month, source, *rule_for(self.db, self.book, month)))

    def submit_plan(self, config: Report, as_of: str) -> Report:
        authorize(self.role, "submit")
        month = config["month"]
        payload = build_planned(config, as_of, *rule_for(self.db, self.book, month))
        return self._submit(month, payload)

    def _submit(self, month: str, payload: Report) -> Report:
        previous = current_batch(self.db, self.book, month)
        if month <= (closed_through(self.db, self.book) or "") and (
            not previous or previous["payload"] != payload
        ):
            raise ValueError("该月已锁定，不能补录或修改工资")
        if previous and previous["payload"] != payload:
            checks = self._checks(previous)
            if checks and not checks[-1]["待复核"]:
                raise ValueError("本月已对账通过，不能覆盖已归档工资")
        batch_id, created = save_batch(self.db, self.book, month, payload)
        batch = get_batch(self.db, self.book, batch_id)
        if created:
            state = self._record(batch, "submit", self._binding(batch))
        else:
            state = status_for(self.db, self.book, batch_id, batch["digest"])
            if state == "new":
                raise ValueError("工资批次缺少提交记录")
        return {**self._summary(batch, state), "新建": created}

    def _effective(self, batch: Report) -> bool:
        payload = batch["payload"]
        return bool(batch["current"]) and (payload["规则版本"], payload["上限分"]) == rule_for(
            self.db, self.book, batch["month"]
        )

    def _record(
        self, batch: Report, action: str, evidence: str = "", count: int | None = None
    ) -> str:
        if count is None:
            count = len(batch["payload"]["工资试算"]["待复核"])
        return record_action(
            self.db,
            self.book,
            batch["id"],
            batch["digest"],
            self.actor,
            self.role,
            action,
            current=self._effective(batch),
            issues=count,
            evidence=evidence,
        )

    def _summary(self, batch: Report, state: str, checks: list[Report] | None = None) -> Report:
        payload = batch["payload"]
        if checks is None:
            checks = self._checks(batch)
        pay_issues = len(payload["工资试算"]["待复核"])
        bank_issues = len(checks[-1]["待复核"]) if checks else 0
        return {
            "账套": self.book,
            "月份": batch["month"],
            "批次": batch["id"],
            "修订": batch["revision"],
            "批次摘要": batch["digest"],
            "规则版本": payload["规则版本"],
            "当前有效": self._effective(batch),
            "审批状态": state,
            "待复核项数": pay_issues + bank_issues,
            "对账状态": checks[-1]["汇总"]["状态"] if checks else "未对账",
        }

    @staticmethod
    def _binding(batch: Report) -> str:
        # 将发生月份和修订号一起绑定，防止只改元数据就让旧审批重新有效。
        identity = {k: batch[k] for k in ("book", "month", "id", "revision", "digest")}
        return _digest(_canonical(identity).encode())

    def _checks(self, batch: Report) -> list[Report]:
        batch_id = batch["id"]
        events = [event for event in audit_log(self.db, self.book) if event["batch_id"] == batch_id]
        if (
            not events
            or events[0]["action"] != "submit"
            or (events[0]["evidence"] != self._binding(batch))
        ):
            raise ValueError("工资批次与原提交记录不符")
        rows = self.db.execute(
            """SELECT result FROM payroll_checks
               WHERE book=? AND batch_id=? ORDER BY check_no""",
            (self.book, batch_id),
        ).fetchall()
        evidence = [item["evidence"] for item in events if item["action"] == "reconcile"]
        if [_digest(row[0].encode()) for row in rows] != evidence:
            raise ValueError("银行对账结果与审计记录不符")
        reports = [json.loads(row[0]) for row in rows]
        verify(self.db, self.book, reports)
        return reports

    def _reconcile(self, batch: Report, receipts: CsvSource, checks: list[Report]) -> Report:
        result = reconcile_batch(batch["payload"], batch["month"], receipts, checks)
        screen(self.db, self.book, batch, result, checks)
        batch_id = batch["id"]
        if not checks or checks[-1] != result:
            if checks and not checks[-1]["待复核"]:
                raise ValueError("批次已对账通过，不允许更换回单")
            encoded = _canonical(result)
            self._record(batch, "reconcile", _digest(encoded.encode()), len(result["待复核"]))
            if not result["待复核"]:
                # 仅成功的对账占用流水号。插入失败时与本次审计记录一起回滚。
                try:
                    self.db.executemany(
                        "INSERT INTO payroll_receipts VALUES (?,?,?)",
                        ((self.book, ref, batch_id) for ref in result["流水号"]),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError("回单流水号已被本账套其他批次使用") from exc
            self.db.execute(
                "INSERT INTO payroll_checks VALUES (?,?,?,?)",
                (self.book, batch_id, len(checks) + 1, encoded),
            )
        return {
            "账套": self.book,
            "批次": batch_id,
            "待复核项数": len(result["待复核"]),
            "银行对账": result,
        }

    def verified_payment(self, batch_id: int) -> tuple[Report, str]:
        """仅向已获工资明细授权的制单或复核流程提供经核验的来源和回单摘要。"""
        authorize(self.role, "view")
        batch = get_batch(self.db, self.book, batch_id)
        checks = self._checks(batch)
        state = status_for(self.db, self.book, batch_id, batch["digest"])
        if state != "approved" or not self._effective(batch):
            raise ValueError("入账需要当前有效的已审批工资批次")
        if not checks or checks[-1]["待复核"] or checks[-1]["汇总"]["状态"] != "通过":
            raise ValueError("独立银行回单尚未核对通过")
        refs = self.db.execute(
            "SELECT reference FROM payroll_receipts WHERE book=? AND batch_id=?",
            (self.book, batch_id),
        )
        if sorted(r[0] for r in refs) != sorted(checks[-1]["流水号"]):
            raise ValueError("已登记流水与回单证据不一致")
        return batch, _digest(_canonical(checks[-1]).encode())

    def queue_export(self, output: Path, data: bytes, *, batch: int | None = None) -> None:
        """事务提交后才允许写出正式文件。"""
        if output.exists() or output.is_symlink():
            raise FileExistsError("导出目标已存在，禁止覆盖")
        if not output.parent.is_dir():
            raise FileNotFoundError("导出目录不存在")
        if self._exports:
            raise ValueError("每次事务只允许导出一个文件")
        target = output.absolute()
        job = enqueue(self.db, self.book, self.actor, self.role, target, data, batch=batch)
        self._exports.append((job, target))

    def pending_exports(self) -> list[Report]:
        return describe_pending(self)

    def retry_export(self, job: int, target: Path) -> Report:
        """补交须给出本机目标。恢复后绝不自动使用旧机路径。"""
        tasks = pending(self.db, self.book, self.actor, self.role, job=job)
        task = next((row for row in tasks if row["id"] == job), None)
        if task is None:
            raise ValueError("没有该待交付任务或已完成")
        validate_retry(self, task)
        if task["batch"] is None and target.suffix.lower() != ".html":
            raise ValueError("看板补交请使用 .html 文件名")
        return deliver(self.db, self.book, self.actor, self.role, job, target=target.absolute())

    def process(
        self,
        action: str,
        batch_id: int,
        *,
        receipts: CsvSource | None = None,
        output: Path | None = None,
    ) -> Report:
        if action not in {"view", "approve", "export", "reconcile", "replay"}:
            raise ValueError("未知的工资批次操作")
        authorize(self.role, action)
        batch = get_batch(self.db, self.book, batch_id)
        checks = self._checks(batch)
        if action == "reconcile":
            if not receipts:
                raise ValueError("需要银行回单")
            state = status_for(self.db, self.book, batch_id, batch["digest"])
            if state != "approved" or not self._effective(batch):
                raise ValueError("只有当前有效且已审批的批次才能对账")
            return self._reconcile(batch, receipts, checks)
        if action == "export":
            if output is None or checks:
                raise ValueError("请提供新文件路径，已进入银行对账的批次不能再次导出")
            ensure_new_export(self.db, self.book, batch_id)
            document = {
                **self._summary(batch, "approved", checks),
                "工资明细": batch["payload"]["工资试算"]["工资明细"],
            }
            data = (_canonical(document) + "\n").encode()
            self._record(batch, "export", _digest(data))
            self.queue_export(output, data, batch=batch_id)
            return {"批次": batch_id, "输出文件": str(output), "文件摘要": _digest(data)}
        state = self._record(batch, action)
        summary = self._summary(batch, state, checks)
        if action == "replay":
            summary["重算结果"] = replay_payroll(batch["payload"], batch["month"])
            summary["历史校验"] = "重算一致"
        if action == "view":
            summary.update(batch["payload"])
            summary["对账历史"] = checks
        return summary
