"""表单、只读中文查询、文件导入与调度器共用的受权业务入口。"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import re
from calendar import monthrange
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from warden_agent.finance.audit_cases import Assurance
from warden_agent.finance.books_cli import _invalid_number, _unique
from warden_agent.finance.books_service import BooksService
from warden_agent.finance.books_tools import _bank, _documents, _model
from warden_agent.finance.console_plans import inventory_report, pending, plan, subbook
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.journal_store import _date, _hash
from warden_agent.finance.rule_engine import evaluate_rules, example_policy
from warden_agent.finance.tables import CsvUpload
from warden_agent.finance.workflow import Payroll

type Data = dict[str, Any]
BASE = {
    "overview",
    "ledger",
    "statements",
    "dimensions",
    "outlook",
    "scenarios",
    "compare",
    "stock",
    "cases",
    "subbook",
    "ask",
    "examples",
    "rule-test",
    "identity",
    "jobs",
    "job-config",
    "logout",
}
M = {
    "preview",
    "confirm",
    "propose",
    "finish",
    "withdraw",
    "case",
    "stock-preview",
    "stock-save",
    "journal-preview",
    "journal-import",
    "template",
    "organization",
    "request_close",
    "bank-register",
}
R = {
    "inspect",
    "approve",
    "case",
    "publish",
    "model-train",
    "model-activate",
    "close",
    "bank-save",
    "month-review",
}
A = {"schedule-audit", "case"}
MR = {"pending", "salary", "salary-action", "bank-register"}
RA = {"operations", "monitor", "smart-audit", "audit-show", "case-verify", "drift", "model-score"}
PERMISSIONS = {"maker": BASE | M | MR, "reviewer": BASE | R | MR | RA, "auditor": BASE | A | RA}
MODELS = {"model-train", "model-activate", "model-score"}
HERE = Path(__file__).with_name("examples")


def parse(data: bytes) -> Data:
    obj = json.loads(
        data.decode("utf-8-sig"),
        object_pairs_hook=_unique,
        parse_float=_invalid_number,
        parse_constant=_invalid_number,
    )
    if not isinstance(obj, dict):
        raise ValueError("请提交 JSON 对象")
    return obj


def period_end(month: str) -> str:
    _date(month, True)
    d = date.fromisoformat(month + "-01")
    return f"{month}-{monthrange(d.year, d.month)[1]}"


def _file(body: Data) -> bytes:
    raw = body.get("file")
    if not isinstance(raw, str) or not raw.isascii():
        raise ValueError("请先选择文件")
    try:
        data = base64.b64decode(raw, validate=True)
    except ValueError:
        raise ValueError("文件编码无效") from None
    if not 0 < len(data) <= 8 * 1024 * 1024:
        raise ValueError("文件应非空且不超过 8 MiB")
    return data


def _journal(desk: Payroll, op: str, body: Data) -> Data:
    data = _file(body)
    journal = Journal(desk)
    with TemporaryDirectory() as temp:
        source: Path | CsvUpload
        if body.get("format") == "xlsx":
            source = Path(temp) / "journal.xlsx"
            source.write_bytes(data)
        elif body.get("format") == "csv":
            source = CsvUpload(data)
        else:
            raise ValueError("只接受 CSV 或 XLSX 凭证表")
        month, entries = journal._manual(source)
        _, digest, state = journal._checked(month)
        sha = _hash([desk.book, month, entries, digest, state, hashlib.sha256(data).hexdigest()])
        if op == "journal-preview":
            if state in {"locked", "closed"}:
                raise ValueError("该月份已锁定")
            journal._record(month, digest, "book_preview", evidence=sha)
            return {
                "摘要": sha,
                "月份": month,
                "凭证数": len(entries),
                "借方合计": sum(x["debit"] for e in entries for x in e[2]),
                "预览": [{"日期": e[0], "凭证号": e[1], "分录": e[2]} for e in entries[:50]],
            }
        from warden_agent.finance.journal_controls import journal_audit

        if sha != body.get("digest") or not any(
            e["action"] == "book_preview" and e["actor"] == desk.actor and e.get("evidence") == sha
            for e in journal_audit(desk.db, desk.book)
        ):
            raise ValueError("文件或凭证已变化，请重新预览")
        return journal.import_journal(CsvUpload(data) if body["format"] == "csv" else source)


def examples(kind: str, book: str) -> Data:
    from warden_agent.finance.assurance_tools import drift_example
    from warden_agent.finance.inventory import inventory_example

    if kind == "stock":
        return inventory_example()
    if kind == "drift":
        return drift_example()
    if kind == "policy":
        return example_policy()
    if kind == "organization":
        return {
            "name": book,
            "book": book,
            "currency": "CNY",
            "version": 1,
            "departments": [{"id": "D1", "name": "制造部"}],
            "positions": [{"id": "P1", "name": "专员", "department": "D1"}],
            "people": [{"id": "E1", "name": "模拟员工", "position": "P1", "start": "2026-01-01"}],
            "salaries": [],
        }
    if kind == "model-train":
        return {
            "version": 1,
            "features": ["amount_fen"],
            "train": [{"id": f"t{i}", "values": [i * 100]} for i in range(24)],
            "calibration": [
                {"id": "c1", "values": [900], "label": False},
                {"id": "c2", "values": [100000], "label": True},
            ],
            "validation": [
                {"id": "v1", "values": [1010], "label": False},
                {"id": "v2", "values": [80000], "label": True},
            ],
        }
    if kind == "model-score":
        return {"samples": [{"id": "s1", "values": [12345]}]}
    if kind == "adjust":
        return {"action": "period_close"}
    if kind == "template":
        return {
            "name": "银行流水",
            "version": "v1",
            "kind": "bank",
            "mapping": {"交易日": "日期", "发生额": "金额", "编号": "流水号"},
        }
    if kind == "bank":
        return {
            "account": "银行存款",
            "opening": 0,
            "closing": 0,
            "transactions": [],
            "matches": [],
        }
    if kind in ("cost", "budget", "audit", "forecast"):
        return parse((HERE / f"management_{kind}.json").read_bytes())
    if kind in ("opening", "asset", "salary", "trade", "event"):
        return parse((HERE / f"books_{kind}.json").read_bytes())
    raise ValueError("没有此类样例")


def question(text: str, start: str, end: str) -> tuple[str, Data]:
    if (
        not text
        or len(text) > 128
        or re.search("删除|修改|改写|执行|入账|确认|转账|打款|发放|批准|通过|关闭", text)
    ):
        raise ValueError("此处只查账。例如，查 2026年4月 到 2026年9月 的利润")
    text = re.sub(r"(?<=\d)\s+(?=年|月)|(?<=年)\s+(?=\d)", "", text)
    months = re.findall(r"(?<!\d)(\d{4})[-年/.](\d{1,2})月?(?!\d)", text)
    if len(months) > 2:
        raise ValueError("最多提供两个年月")
    if months:
        start, end = [f"{y}-{int(m):02d}" for y, m in (months[0], months[-1])]
    args: Data = {"start": start, "end": end, "day": period_end(end)}
    if re.search("工资|薪资|个税|薪酬", text):
        employee = re.sub(
            r"\d{4}[-年/.]\d{1,2}月?|请帮我|帮我|我想|查询|查看|查一下|看看|显示|员工|工资|薪资|个税|薪酬|查|的|到|至|从|[，、？?~\s]",
            "",
            text,
        )
        args["query"] = employee
        return "salary", args
    for key, op in (
        ("现金流预测|预测|压力", "scenarios"),
        ("预算", "compare"),
        ("凭证|明细|总账", "ledger"),
        ("工单|整改", "cases"),
        ("利润表|现金流量表|资产负债表|三表|报表", "statements"),
        ("收入|利润|现金|应收|应付|成本|费用|经营", "overview"),
    ):
        if re.search(key, text):
            return op, args
    raise ValueError("支持查询工资、经营收支、凭证、报表、预算、工单和预测")


def _range(body: Data) -> tuple[str, str, str]:
    start, end = body["start"], body["end"]
    day = body.get("day") or period_end(end)
    _date(start, True)
    _date(end, True)
    _date(day)
    a, b = (date.fromisoformat(x + "-01") for x in (start, end))
    if a > b or 12 * (b.year - a.year) + b.month - a.month >= 120:
        raise ValueError("日期范围须正序且不超过 120 个月")
    return start, end, day


def execute(
    desk: Payroll, op: str, body: Data, *, directory: Path | None = None, demo: bool = False
) -> Data:
    if op not in PERMISSIONS[desk.role]:
        raise PermissionError("当前岗位没有此操作权限")
    start, end, day = _range(body)
    if op == "ask":
        target, args = question(body["query"], start, end)
        return {
            "action": target,
            **args,
            "result": execute(desk, target, args, directory=directory, demo=demo),
        }
    config = body.get("config", {})
    if not isinstance(config, dict):
        raise ValueError("配置须为 JSON 对象")
    result = _action(desk, op, body, start, end, day, config, directory, demo)
    journal = Journal(desk)
    _, digest, _ = journal._checked(end)
    journal._record(
        end,
        digest,
        "report",
        evidence=_hash(["finance-console", op, start, end, day, _hash(result)]),
    )
    return result


def _action(
    desk: Payroll,
    op: str,
    b: Data,
    start: str,
    end: str,
    day: str,
    c: Data,
    directory: Path | None,
    demo: bool,
) -> Data:
    if op == "overview":
        from warden_agent.finance.console_overview import overview

        if demo:
            from warden_agent.finance.console_demo import classifications

            return overview(desk, start, end, classifications(start, end))
        return overview(desk, start, end)
    if op == "ledger":
        from warden_agent.finance.console_overview import ledger_rows

        return ledger_rows(desk, start, end, b.get("query", ""), b.get("page", 1))
    if op in {"monitor", "operations"}:
        from warden_agent.finance.console_monitor import monitor, operations

        return operations(desk, directory) if op == "operations" else monitor(desk, start, end)
    if op in {"salary", "salary-action"}:
        from warden_agent.finance.console_salary import salary, salary_action

        if op == "salary":
            return salary(desk, start, end, b.get("query", ""))
        return salary_action(desk, b["action"], c)
    if op in {"scenarios", "compare"}:
        from warden_agent.finance.scenarios import budget_compare, scenarios

        return (
            scenarios(desk, start, end, c)
            if op == "scenarios"
            else budget_compare(desk, start, end)
        )
    if op in {"statements", "dimensions", "outlook"}:
        if op == "statements" and demo:
            from warden_agent.finance.console_demo import classifications

            c = {"classifications": classifications(start, end), **c}
        report: dict[str, Any] = BooksService(desk).report(op, start, end, c)["结果"]
        return report
    if op == "pending":
        return pending(desk)
    if op == "subbook":
        return subbook(desk, b["kind"], day)
    if op in {"preview", "propose", "approve", "confirm", "inspect", "finish", "withdraw"}:
        return plan(desk, op, b, day)
    if op in {"stock", "stock-preview", "stock-save"}:
        return inventory_report(desk, op, c, day, b.get("digest"))
    if op in {"journal-preview", "journal-import"}:
        return _journal(desk, op, b)
    if op == "examples":
        return examples(b["kind"], desk.book)
    if op == "rule-test":
        return evaluate_rules(c, b["event"], as_of=day)
    if op == "publish":
        return BooksService(desk).publish(c, day)
    if op == "organization":
        return _documents(argparse.Namespace(as_of=day, operation=op), desk, c)
    if op == "template":
        if b.get("format") not in ("csv", "xlsx"):
            raise ValueError("只接受 CSV 或 XLSX 表格")
        with TemporaryDirectory() as folder:
            path = Path(folder) / ("table.xlsx" if b.get("format") == "xlsx" else "table.csv")
            path.write_bytes(_file(b))
            return _documents(
                argparse.Namespace(as_of=day, operation="template-check", file=path), desk, c
            )
    if op in {"bank-register", "bank-save"}:
        return _bank(
            argparse.Namespace(start=start, end=end, operation=op, digest=b.get("digest")), desk, c
        )
    if op == "month-review":
        return Journal(desk).period(end, "review")
    if op in {"request_close", "close"}:
        return Journal(desk).period(end, op, expected=b.get("digest"))
    if op in MODELS:
        return _model(desk, op, day, c)
    audit = Assurance(desk)
    if op == "smart-audit":
        return audit.scan(start, end, c)
    if op == "audit-show":
        return audit.snapshot(b["seq"])
    if op == "cases":
        return audit.cases(day)
    if op == "case":
        proof = hashlib.sha256(_file(b)).hexdigest() if "file" in b else None
        return audit.change(c, day, proof)
    from warden_agent.finance.assurance_tools import drift, scheduled_audit, verify_case_file

    if op == "drift":
        return drift(c)
    if op == "case-verify":
        return verify_case_file(desk, b["case"], _file(b))
    if op == "schedule-audit":
        return scheduled_audit(desk, start, end, day, c)
    raise ValueError("无此操作")
