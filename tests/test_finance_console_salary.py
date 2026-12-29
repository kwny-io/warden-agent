"""后台工资入口仅用临时账套、合成人员和内存回单。"""

import base64
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance import console_salary as console
from warden_agent.finance.book_archive import archive
from warden_agent.finance.console_salary import salary, salary_action
from warden_agent.finance.controls import audit_log
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.organization import validate_org
from warden_agent.finance.tables import SCHEMAS, CsvUpload
from warden_agent.finance.workflow import Payroll, init_book, open_payroll

type Data = dict[str, Any]
A = "2025-12"
B = "2026-01"
C = "2026-02"
DAY = B + "-30"
RECEIPT = f"\ufeff月份,工号,流水号,金额\n{B},E001,机密回单,96.00\n"


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "demo.db"
    init_book(path, "甲", tmp_path / "keys", "小甲", "小乙", "小丙")
    return path


def _key(path: Path, role: str) -> Path:
    return path.parent / "keys" / (role + ".key")


def _submit(desk: Payroll, month: str = B, *ids: str, base: str = "100.01") -> int:
    rows = [",".join(SCHEMAS["payroll"][1].split())]
    rows.extend(f"{month},{eid},{base},20,20,0,0,0,0,1,2,1.01,0" for eid in ids or ("E001",))
    with CsvUpload(("\n".join(rows) + "\n").encode()) as stream:
        return int(desk.submit(month, stream)["批次"])


def _org(desk: Payroll, month: str, version: int, name: str) -> None:
    config = {
        "book": desk.book,
        "name": "模拟",
        "version": version,
        "currency": "CNY",
        "departments": [{"id": "D", "name": "研发组"}],
        "positions": [{"id": "P", "name": "工程师", "department": "D"}],
        "people": [{"id": "E001", "name": name, "position": "P", "start": A + "-01"}],
        "salaries": [{"id": "S", "person": "E001", "start": A + "-01", "base_fen": 923473}],
    }
    archive(
        Journal(desk),
        month,
        {
            "book": desk.book,
            "kind": "organization",
            "as_of": month + "-01",
            "config": config,
            "result": validate_org(config, desk.book),
        },
    )


def test_query_and_revisions(db: Path) -> None:
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        assert salary(desk, A, C) == {
            "count": 0,
            "rows": [],
            "batches": [],
            "net": 0,
            "gross": 0,
            "tax": 0,
        }
        _org(desk, A, 1, "陈小明")
        _org(desk, B, 2, "陈小林")
        first = _submit(desk, A)
        old = _submit(desk, B, base="150.22")
        current = _submit(desk, B, "E001", "0002")
        _submit(desk, C)
        writes = desk.db.total_changes
        result = salary(desk, A, B)
        assert result["count"] == 3 and result["tax"] == 303
        assert result["net"] == 28800 and result["gross"] == 30003
        assert [b["batch"] for b in result["batches"]] == [current, first]
        assert result["rows"][0] == {
            "month": B,
            "employee": "E001",
            "name": "陈小林",
            "gross": 10001,
            "net": 9600,
            "tax": 101,
            "batch": current,
            "status": "待审批",
        }
        assert result["rows"][1]["employee"] == "0002" and result["rows"][1]["name"] == ""
        assert salary(desk, A, B, "小明")["rows"][0]["month"] == A
        assert salary(desk, A, B, "陈小林") == salary(desk, A, B, "小林")
        assert salary(desk, A, B, "e00")["count"] == 2
        assert salary(desk, A, B, "%")["count"] == 0
        assert salary(desk, A, B, "' OR 1=1 --")["batches"] == []
        assert desk.db.total_changes == writes
        assert salary_action(desk, "view", {"batch": old})["status"] == "已被修订"
        hidden = json.dumps(result, ensure_ascii=False)
        assert all(x not in hidden for x in ("923473", "来源行", "凭据", "银行账户", "薪资计划"))


@pytest.mark.parametrize("encoded", [False, True])
def test_complete_cycle(db: Path, encoded: bool) -> None:
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        batch = _submit(desk)
        body = {"batch": batch}
        assert salary_action(desk, "view", body)["rows"][0]["net"] == 9600
        assert salary_action(desk, "replay", body)["tax"] == 101
        assert [e["action"] for e in audit_log(desk.db, "甲")] == ["submit", "view", "replay"]
        with pytest.raises(ValueError):
            salary_action(desk, "post-payroll", {**body, "date": DAY})
    with open_payroll(db, "甲", _key(db, "reviewer")) as desk:
        assert salary_action(desk, "approve", body)["status"] == "已审批"
        bad = RECEIPT.replace("96.00", "96.01")
        pending = salary_action(desk, "reconcile", {**body, "csv": bad})
        assert pending["issues"] and pending["status"] == "对账待复核"
        csv = base64.b64encode(RECEIPT.encode()).decode() if encoded else RECEIPT
        upload = {"file": csv} if encoded else {"csv": csv}
        passed = salary_action(desk, "reconcile", {**body, **upload})
        assert passed["issues"] == 0 and passed["status"] == "对账通过"
        view = salary_action(desk, "view", body)
        public = json.dumps([pending, passed, view], ensure_ascii=False)
        for field in ("机密回单", "流水号", "来源行", "摘要", "对账明细", "原单", "回单行"):
            assert field not in public
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        posted = salary_action(desk, "post-payroll", {**body, "date": DAY})
        assert posted["posted"] == 2 and posted["status"] == "已入账"
        assert salary_action(desk, "post", {**body, "day": DAY})["posted"] == 0
        assert salary(desk, A, B)["rows"][0]["status"] == "已入账"
        assert desk.db.execute("SELECT COUNT(*) FROM finance_vouchers").fetchone() == (2,)
        assert not desk._exports and desk.db.in_transaction
        desk.db.execute("DELETE FROM finance_vouchers WHERE number=?", (f"PAY-{batch}-1",))
        with pytest.raises(ValueError):
            salary(desk, B, B)


def test_split_and_cross_month(db: Path) -> None:
    plan = {
        "version": "模拟",
        "month": B,
        "pay_day": C + "-08",
        "contributions": {
            k: [0, 0]
            for k in ("pension", "medical", "unemployment", "injury", "maternity", "housing")
        },
        "tax_brackets": [{"up_to": None, "rate_bp": 0}],
        "employees": [
            {
                "id": "X",
                "base": 10000,
                "scheduled": 2000,
                "paid": 2000,
                "overtime": [],
                "bonus": 0,
                "allowance": 0,
                "other": 0,
                "social_base": 0,
                "housing_base": 0,
                "tax_deduction": 0,
                "prior_income": 0,
                "prior_deductions": 0,
                "prior_tax": 0,
                "allocations": {"研发": 10000},
                "payouts": {"私有账户一": 6000, "私有账户二": 4000},
            }
        ],
    }
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        key = desk.submit_plan(plan, DAY)["批次"]
        assert salary(desk, B, C)["net"] == 10000
    with open_payroll(db, "甲", _key(db, "reviewer")) as desk:
        salary_action(desk, "approve", {"batch": key})
        csv = f"月份,工号,账户别名,流水号,金额\n{B},X,私有账户一,A1,60\n{B},X,私有账户二,A2,40\n"
        result = salary_action(desk, "reconcile", {"batch": key, "csv": csv})
        view = salary_action(desk, "replay", {"batch": key})
        assert "私有账户" not in json.dumps([result, view], ensure_ascii=False)
        assert result["status"] == "对账通过"
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        report = salary_action(desk, "post-payroll", {"batch": key, "date": C + "-08"})
        assert report["posted"] == 2 and report["status"] == "已入账"
        assert salary(desk, C, C)["count"] == 0


def test_wrong_book_and_role(db: Path) -> None:
    init_book(db, "乙", db.parent / "other", "同名甲", "同名乙", "同名丙")
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        key = _submit(desk)
        with pytest.raises(PermissionError):
            salary(desk=replace(desk, role="reviewer"), start=A, end=B)
        for op in ("approve", "reconcile"):
            with pytest.raises(PermissionError):
                salary_action(desk, op, {"batch": key})
    with open_payroll(db, "乙", db.parent / "other" / "maker.key") as desk:
        assert salary(desk, A, C)["count"] == 0
        with pytest.raises(ValueError):
            salary_action(desk, "view", {"batch": key})
    with open_payroll(db, "甲", _key(db, "auditor")) as desk:
        with pytest.raises(PermissionError):
            salary(desk, A, B)
        for op in ("view", "replay", "approve", "reconcile", "post-payroll"):
            with pytest.raises(PermissionError):
                salary_action(desk, op, {"batch": key})
    with open_payroll(db, "甲", _key(db, "reviewer")) as desk, pytest.raises(PermissionError):
        salary_action(desk, "post-payroll", {"batch": key, "date": DAY})


def test_limit_and_mask(db: Path) -> None:
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        number = "123456789012345678"
        _org(desk, A, 1, number)
        _submit(desk, B, "E001", number, *(f"E{i}" for i in range(2, 503)))
        result = salary(desk, A, B)
        assert len(result["rows"]) == 500 and result["count"] == 503
        assert result["net"] == 503 * 9600 and result["batches"][0]["count"] == 503
        assert number not in json.dumps(result)
        assert salary(desk, B, B, number)["count"] == 0
        assert salary(desk, B, B, "E502")["count"] == 1


@pytest.mark.parametrize(
    ("start", "end", "query"),
    [
        ("2026-1", B, ""),
        (B, A, ""),
        (A, "2026-13", ""),
        (A, C, None),
        (A, C, "x" * 129),
        (A, C, "x\n"),
    ],
)
def test_invalid_query(db: Path, start: str, end: str, query: Any) -> None:
    with open_payroll(db, "甲", _key(db, "maker")) as desk, pytest.raises(ValueError):
        salary(desk, start, end, query)


@pytest.mark.parametrize(
    ("op", "body"),
    [
        ("export", {"batch": 1}),
        ("pay", {"batch": 1}),
        ("view", {"batch": True}),
        ("replay", {"batch": 1.0}),
        ("approve", {"batch": 1, "approved": True}),
        ("approve", {"batch": 1, "key": "secret"}),
        ("approve", {"batch": 1, "book": "乙"}),
        ("reconcile", {"batch": 1, "path": "C:/secret"}),
        ("reconcile", {"batch": 1, "csv": "C:/secret"}),
        ("reconcile", {"batch": 1, "csv": ""}),
        ("reconcile", {"batch": 1, "csv": b"not text"}),
        ("reconcile", {"batch": 1, "csv": "回单文本"}),
        ("reconcile", {"batch": 1, "csv": "!!!!"}),
        ("reconcile", {"batch": 1, "csv": "ZmFrZQ=="}),
    ],
)
def test_reject_untrusted_input(db: Path, op: str, body: Data) -> None:
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        _submit(desk)
    with open_payroll(db, "甲", _key(db, "reviewer")) as desk:
        if op == "reconcile":
            salary_action(desk, "approve", {"batch": 1})
        before = desk.db.total_changes
        with pytest.raises(ValueError):
            salary_action(desk, op, body)
        assert desk.db.total_changes == before


def test_csv_limit_and_rollback(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        batch = _submit(desk)
    monkeypatch.setattr(console, "MAX_CSV", 10)
    with pytest.raises(ValueError), open_payroll(db, "甲", _key(db, "reviewer")) as desk:
        salary_action(desk, "approve", {"batch": batch})
        salary_action(desk, "reconcile", {"batch": batch, "csv": RECEIPT})
    with open_payroll(db, "甲", _key(db, "reviewer")) as desk:
        assert salary(desk, A, C)["batches"][0]["status"] == "待审批"


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE finance_batches SET payload='{}'",
        "UPDATE finance_batches SET revision=3",
        "UPDATE finance_batches SET month='2027-01'",
        "DELETE FROM finance_batches",
        "UPDATE finance_audit_log SET actor='改'",
        "UPDATE finance_book_archives SET payload='{}'",
    ],
)
def test_tampering(db: Path, sql: str) -> None:
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        _org(desk, A, 1, "测试姓名")
        _submit(desk)
        desk.db.execute(sql)
        with pytest.raises(ValueError):
            salary(desk, A, C)


def test_broken_receipt_index(db: Path) -> None:
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        key = _submit(desk)
    with open_payroll(db, "甲", _key(db, "reviewer")) as desk:
        salary_action(desk, "approve", {"batch": key})
        salary_action(desk, "reconcile", {"batch": key, "csv": RECEIPT})
        desk.db.execute("DELETE FROM payroll_receipts")
        with pytest.raises(ValueError):
            salary(desk, B, B)


def test_rule_expiry_and_negative_net(db: Path) -> None:
    with open_payroll(db, "甲", _key(db, "maker")) as desk:
        key = _submit(desk)
        _submit(desk, A, base="1.00")
        negative = salary(desk, A, A)["rows"][0]
        assert negative["net"] == -301 and negative["status"] == "工资待复核"
    with open_payroll(db, "甲", _key(db, "reviewer")) as desk:
        desk.set_limit(B, 100)
        assert salary(desk, B, B)["rows"][0]["status"] == "规则已失效"
        with pytest.raises(ValueError):
            salary_action(desk, "approve", {"batch": key})
        desk.db.execute("DELETE FROM finance_pay_rules")
        with pytest.raises(ValueError):
            salary(desk, B, B)
