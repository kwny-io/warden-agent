"""多账套本地凭证与月结。使用 open_payroll 已认证的账套和同一写事务。"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from warden_agent.finance.batches import current_batch
from warden_agent.finance.data import load_books
from warden_agent.finance.journal_controls import (
    authorize_journal,
    journal_audit,
    journal_status,
    record_journal,
)
from warden_agent.finance.journal_report import dashboard, monthly_report
from warden_agent.finance.journal_store import (
    close_month,
    closed_through,
    months,
    post_voucher,
    vouchers,
)
from warden_agent.finance.payroll_posting import payroll_vouchers
from warden_agent.finance.tables import CsvSource, CsvUpload, Row, money
from warden_agent.finance.verified_history import verified_history
from warden_agent.finance.workflow import Payroll

type Data = dict[str, Any]
type Voucher = tuple[str, str, list[Data], str]


def _digest(items: list[Data]) -> str:
    raw = json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _source_label(source: str) -> str:
    if source.startswith("payroll:"):
        return "工资批次 " + source.split(":")[1]
    if source.startswith("erp:"):
        _, system, number = source.split(":", 2)
        return f"ERP {system} 单号 {number}"
    for prefix, label in (
        ("trade:", "往来"),
        ("asset:", "固定资产"),
        ("opening:", "建账"),
        ("cost:", "成本"),
        ("adjust:", "调整"),
    ):
        if source.startswith(prefix):
            return f"{label} {source[len(prefix) :]}"
    return "手工凭证"


def _display_lines(lines: list[Data]) -> list[Data]:
    return [
        {
            "科目": line["account"],
            "类别": line["kind"],
            "借方": money(line["debit"]),
            "贷方": money(line["credit"]),
        }
        for line in lines
    ]


class Journal:
    def __init__(self, desk: Payroll):
        self.desk = desk
        self.db = desk.db
        self.book = desk.book

    def _checked(self, month: str) -> tuple[list[Data], str, str]:
        rows = vouchers(self.db, self.book, month)
        digest = _digest(rows)
        state = journal_status(self.db, self.book, month, digest, require_post=bool(rows))
        cutoff = closed_through(self.db, self.book)
        locked = bool(cutoff and month <= cutoff)
        if rows and locked != (state == "closed"):
            raise ValueError("账套锁定月份与审计记录不一致")
        return rows, digest, "locked" if not rows and locked else state

    def _record(self, month: str, digest: str, action: str, *, evidence: str = "") -> str:
        return record_journal(
            self.db,
            self.book,
            month,
            digest,
            self.desk.actor,
            self.desk.role,
            action,
            evidence=evidence,
        )

    def _post(self, month: str, entries: list[Voucher]) -> Data:
        _, digest, state = self._checked(month)
        if state in ("closed", "locked"):
            raise ValueError("该月份已锁定，不能入账")
        # 结转后禁止向该期或以前期间补写业务。年度结转可在本月损益结转后执行。
        last = self.db.execute(
            """SELECT max(month) FROM finance_vouchers WHERE book=?
               AND (source LIKE ? OR source LIKE ?)""",
            (self.book, "adjust:period:%", "adjust:year:%"),
        ).fetchone()[0]
        if (
            last
            and month <= last
            and not all(
                month == last and source.startswith("adjust:year:") for _, _, _, source in entries
            )
        ):
            raise ValueError("该期间已结转，不得补记业务")
        # 已核定的银行余额和未达项是下一期的期初依据，禁止回填该科目。
        if self.db.execute(
            "SELECT 1 FROM finance_journal_audit_log "
            "WHERE book=? AND action=? AND month>=? LIMIT 1",
            (self.book, "bank_save", month),
        ).fetchone():
            from warden_agent.finance.book_archive import archives

            frozen = {
                record["result"]["account"]
                for record in archives(self.db, self.book).values()
                if record["kind"] == "bank" and record["result"]["end"] >= month
            }
            if any(line["account"] in frozen for _, _, lines, _ in entries for line in lines):
                raise ValueError("该科目已完成银行对账，请在未对账期间办理调整")
        ids = []
        added = 0
        for day, number, lines, source in entries:
            key, created = post_voucher(self.db, self.book, day, number, lines, source)
            ids.append(key)
            added += int(created)
        if added:
            digest = _digest(vouchers(self.db, self.book, month))
            state = self._record(month, digest, "post")
        result = {
            "账套": self.book,
            "月份": month,
            "凭证编号": ids,
            "新增凭证数": added,
            "月结状态": state,
            "凭证集摘要": digest,
        }

        if added:
            from warden_agent.finance.monitor import Monitor

            result["持续审计"] = Monitor(self).refresh_from(month)
        return result

    def erp(self, csv: Path, mapping: Path, action: str, *, expected: str | None = None) -> Data:
        """同一份输入先试写并回滚，确认后重新解析，按来源单号保护重复提交。"""
        from warden_agent.finance.erp import read_erp

        if action not in ("erp_preview", "erp_import"):
            raise ValueError("未知 ERP 操作")
        authorize_journal(self.desk.role, action)
        package = read_erp(csv, mapping, self.book)
        month, fingerprint = package["month"], package["digest"]
        _, digest, state = self._checked(month)
        if state in ("closed", "locked"):
            raise ValueError("该月份已锁定，不能导入")
        entries: list[Voucher] = [
            (v["day"], v["number"], v["lines"], f"erp:{package['system']}:{v['external_id']}")
            for v in package["vouchers"]
        ]
        info = {
            "账套": self.book,
            "月份": month,
            "来源系统": package["system"],
            "文件摘要": fingerprint,
            "分录数": package["rows"],
            "凭证数": len(entries),
        }
        if action == "erp_preview":
            self.db.execute("SAVEPOINT preview_erp")
            try:
                details = []
                for day, number, lines, source in entries:
                    _, added = post_voucher(self.db, self.book, day, number, lines, source)
                    details.append(
                        {
                            "凭证号": number,
                            "日期": day,
                            "来源单号": source.split(":", 2)[2],
                            "处理": "新增" if added else "已存在",
                            "分录": _display_lines(lines),
                        }
                    )
            finally:
                self.db.execute("ROLLBACK TO preview_erp")
                self.db.execute("RELEASE preview_erp")
            self._record(month, digest, action, evidence=fingerprint)
            return {**info, "预览": details, "预计新增": sum(v["处理"] == "新增" for v in details)}
        if expected != fingerprint or not any(
            e["action"] == "erp_preview"
            and e["month"] == month
            and e.get("evidence") == fingerprint
            for e in journal_audit(self.db, self.book)
        ):
            raise ValueError("缺少匹配的预览，或 ERP 文件及映射已变更，请重新预览")
        result = self._post(month, entries)
        self._record(month, result["凭证集摘要"], action, evidence=fingerprint)
        return {**result, **info}

    def import_journal(self, path: CsvSource) -> Data:
        return self.import_many([path])

    def import_many(self, paths: Sequence[CsvSource]) -> Data:
        """同一账套、同一月份，一次提交并统一复查。各文件须独立成凭证。"""
        authorize_journal(self.desk.role, "post")
        if not 1 <= len(paths) <= 128:
            raise ValueError("每批需要 1 至 128 个凭证文件")
        period, entries = self._manual(paths[0])
        for path in paths[1:]:
            month, more = self._manual(path)
            if month != period:
                raise ValueError("整批凭证必须属于同一月份")
            entries.extend(more)
        return self._post(period, entries)

    @staticmethod
    def _manual(path: CsvSource) -> tuple[str, list[Voucher]]:
        if isinstance(path, CsvUpload) or path.suffix.lower() == ".csv":
            books = load_books(journal=path)
        elif path.suffix.lower() == ".xlsx":
            books = load_books(excel=path)
        else:
            raise ValueError("凭证仅支持 CSV 或 XLSX")
        entries = books.entries
        if books.draft or not entries or len({e.day[:7] for e in entries}) != 1:
            raise ValueError("请每次提交单月正式凭证表")
        if books.opening or len(books.imported) > 1:
            raise ValueError("凭证工作簿只允许一张凭证表，其他工作表请单独处理")
        period = entries[0].day[:7]
        grouped: dict[str, list[Data]] = defaultdict(list)
        dates: dict[str, str] = {}
        for e in entries:
            if e.account in {"工资费用", "应付职工薪酬"} or e.voucher.upper().startswith("PAY-"):
                raise ValueError("工资专用科目及 PAY- 凭证号须通过已对账工资批次入账")
            if dates.setdefault(e.voucher, e.day) != e.day:
                raise ValueError("同一凭证号不能跨日")
            grouped[e.voucher].append(
                {"account": e.account, "kind": e.kind, "debit": e.debit, "credit": e.credit}
            )
        return (
            period,
            [(dates[num], num, lines, f"manual:{period}:{num}") for num, lines in grouped.items()],
        )

    def _salary(self, batch_id: int, day: str) -> list[Voucher]:
        batch, evidence = self.desk.verified_payment(batch_id)
        pair = payroll_vouchers(batch["payload"], batch["month"])
        dates = [day, day]
        if "薪资计划" in batch["payload"]:
            posting = batch["payload"]["薪资计划"]["posting"]
            dates = [posting["accrual"]["day"], posting["payment"]["day"]]
            if day != dates[1]:
                raise ValueError("发放日期必须与工资计划一致")
        elif day[:7] != batch["month"]:
            raise ValueError("记账日期必须在工资所属月份内")
        source = f"payroll:{batch_id}:{batch['digest']}:{evidence}"
        return [
            (dates[idx - 1], f"PAY-{batch_id}-{idx}", lines, f"{source}:{idx}")
            for idx, lines in enumerate(pair, 1)
        ]

    def post_payroll(self, batch_id: int, day: str) -> Data:
        authorize_journal(self.desk.role, "post")
        Row(0, {"日期": day}).day()
        pair = self._salary(batch_id, day)
        period = pair[0][0][:7]
        if period == day[:7]:
            return self._post(period, pair)
        # 两期计提与发放共用外层账套事务，第二张失败时第一张也必须回滚。
        first = self._post(period, [pair[0]])
        second = self._post(day[:7], [pair[1]])
        return {
            "账套": self.book,
            "计提": first,
            "发放": second,
            "新增凭证数": first["新增凭证数"] + second["新增凭证数"],
            "凭证编号": first["凭证编号"] + second["凭证编号"],
        }

    def verify_salaries(self, history: dict[str, list[Data]], required: int | None = None) -> None:
        """按来源批次核对整对凭证，支持上期支付和本期计提在同一月份。"""
        grouped: dict[int, list[Voucher]] = defaultdict(list)
        for rows in history.values():
            for row in rows:
                if row["source"].startswith("payroll:"):
                    batch_id = int(row["source"].split(":")[1])
                    grouped[batch_id].append(
                        (row["day"], row["number"], row["lines"], row["source"])
                    )
        if required is not None and required not in grouped:
            raise ValueError("当月有工资批次，须先完成审批、回单核对并生成两张工资凭证")
        for batch_id, pair in grouped.items():
            if len(pair) != 2 or pair != self._salary(batch_id, pair[1][0]):
                raise ValueError("工资凭证与已审批工资及银行回单不一致")

    def _posted_months(self) -> list[str]:
        # 只读凭证表现有月份会漏掉被整月删除的未结凭证。
        recorded = months(self.db, self.book)
        events = journal_audit(self.db, self.book)
        posted = {e["month"] for e in events if e["action"] == "post"}
        if set(recorded) != posted:
            raise ValueError("凭证月份与入账审计记录不一致，暂停报表和结账")
        cutoff = closed_through(self.db, self.book) or ""
        closed = {e["month"] for e in events if e["action"] == "close"}
        if closed != {m for m in recorded if m <= cutoff}:
            raise ValueError("锁定月份与月结审计记录不一致")
        return recorded

    def _ready(self, month: str, rows: list[Data]) -> None:
        if not rows:
            raise ValueError("没有凭证，不能申请或执行月结")
        cutoff = closed_through(self.db, self.book) or ""
        if any(cutoff < m < month for m in self._posted_months()):
            raise ValueError("请先结清更早的凭证月份")
        earlier = self.db.execute(
            "SELECT 1 FROM finance_batches WHERE book=? AND month>? AND month<? LIMIT 1",
            (self.book, cutoff, month),
        ).fetchone()
        if earlier:
            raise ValueError("更早月份的工资仍未结账")
        from warden_agent.finance.subledger import reconcile

        records: dict[int, Data] = {}
        history = verified_history(self.db, self.book, archives_out=records)
        bounded = {m: group for m, group in history.items() if m <= month}
        report = reconcile(bounded, records, month, detail=False)
        if report["核对状态"] == "有差异":
            raise ValueError("业务台账与总账不一致，请先核查折旧、核销及成本")
        # 月结前再次核对来源、回单、金额和日期，不能用手工录入的金额代替。
        batch = current_batch(self.db, self.book, month)
        if batch or any(r["source"].startswith("payroll:") for r in rows):
            self.verify_salaries(history, batch["id"] if batch else None)

    def _history(self, month: str, rows: list[Data]) -> dict[str, list[Data]]:
        history = verified_history(self.db, self.book, cutoff=month)
        history.setdefault(month, rows)
        return history

    def period(
        self, month: str, action: str, html: Path | None = None, *, expected: str | None = None
    ) -> Data:
        if action not in {"request_close", "close", "audit", "review", "report"}:
            raise ValueError("未知月度操作")
        authorize_journal(self.desk.role, action)
        Row(0, {"月份": month}).month()
        rows, digest, state = self._checked(month)
        if action == "close" and expected != digest:
            raise ValueError("复核摘要缺失或凭证已变化，请重新核对本月凭证")
        if action in {"request_close", "close"}:
            if state in {"locked", "closed"}:
                raise ValueError("月份已锁定")
            self._ready(month, rows)
        changed = self._record(month, digest, action)
        if action == "close" and close_month(self.db, self.book, month) != digest:
            raise ValueError("结账摘要与已复核凭证不一致")
        result = {
            "账套": self.book,
            "月份": month,
            "凭证数": len(rows),
            "月结状态": changed if action in {"close", "request_close"} else state,
            "锁定至": closed_through(self.db, self.book),
            "凭证集摘要": digest,
        }
        if action == "audit":
            result["月结审计"] = [
                e for e in journal_audit(self.db, self.book) if e["month"] == month
            ]
        elif action == "review":
            result["凭证明细"] = [
                {
                    "凭证号": r["number"],
                    "日期": r["day"],
                    "摘要校验值": r["digest"],
                    "来源": _source_label(r["source"]),
                    "分录": _display_lines(r["lines"]),
                }
                for r in rows
            ]
        elif action == "report":
            result = monthly_report(result, self._history(month, rows))
            if html is not None:
                if html.suffix.lower() != ".html":
                    raise ValueError("请使用 .html 文件名")
                self.desk.queue_export(html, dashboard(result))
                result["看板文件"] = str(html)
        return result
