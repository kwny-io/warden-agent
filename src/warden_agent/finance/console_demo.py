"""仅向新建的演示目录写入衡川智造的虚构账套，通过正式业务入口生成档案。"""

import json
from pathlib import Path
from typing import Any

from warden_agent.finance.audit_cases import Assurance
from warden_agent.finance.books_service import BooksService
from warden_agent.finance.console_plans import inventory_report, plan
from warden_agent.finance.inventory import inventory_example
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.rule_engine import example_policy
from warden_agent.finance.tables import CsvUpload
from warden_agent.finance.workflow import init_book, open_payroll

type Data = dict[str, Any]

BOOK = "衡川智造"
DAY = "2026-09-30"
_START = "2026-04"
_END = "2026-09"

# 月度现销收入、直接成本、管理、研发、销售、财务费用，均以元填制手工凭证。
_MONTHS = {
    "2026-04": (416800, 196700, 32850, 45200, 27200, 3800),
    "2026-05": (485600, 212400, 37500, 52900, 35800, 5200),
    "2026-06": (463200, 214500, 34600, 56100, 33900, 4100),
    "2026-07": (559800, 246700, 43600, 65400, 37200, 6700),
    "2026-08": (534100, 251300, 41200, 58600, 41800, 5100),
    "2026-09": (678600, 307200, 46100, 72600, 52300, 7600),
}
_ACCOUNTS = ("主营业务收入", "主营业务成本", "管理费用", "研发费用", "销售费用", "财务费用")
_DAYS = (2, 7, 10, 15, 20, 25)


def _number(month: str, index: int) -> str:
    return f"记-{month[-2:]}{index:02d}"


def classifications(start: str, end: str) -> dict[str, str]:
    """仅为演示账套选定期间的手工收支提供现金流分类。"""
    return {
        f"{month}/{_number(month, index)}": "经营"
        for month in _MONTHS
        if start <= month <= end
        for index in range(1, len(_ACCOUNTS) + 1)
    }


def _manual(month: str) -> CsvUpload:
    rows = ["日期,凭证号,科目,类别,借方,贷方"]
    for i, (account, day, amount) in enumerate(
        zip(_ACCOUNTS, _DAYS, _MONTHS[month], strict=True), 1
    ):
        prefix = f"{month}-{day:02d},{_number(month, i)}"
        if i == 1:
            rows.extend((f"{prefix},银行存款,资产,{amount},", f"{prefix},{account},收入,,{amount}"))
        else:
            rows.extend((f"{prefix},{account},费用,{amount},", f"{prefix},银行存款,资产,,{amount}"))
    return CsvUpload(("\n".join(rows) + "\n").encode())


def _example(name: str) -> Data:
    path = Path(__file__).with_name("examples") / f"{name}.json"
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("账套演示样例格式错误")
    return value


def _save(folder: Path, kind: str, config: Data, day: str = DAY) -> None:
    db = folder / "demo.db"
    maker = folder / "keys" / "maker.key"
    args = (kind, config, day)
    with open_payroll(db, BOOK, maker) as desk:
        preview = BooksService(desk).transact(*args, "preview")
    digest = preview["摘要"]
    if preview["规则结论"] == "review":
        with open_payroll(db, BOOK, folder / "keys" / "reviewer.key") as desk:
            BooksService(desk).transact(*args, "review", expected=digest)
    with open_payroll(db, BOOK, maker) as desk:
        BooksService(desk).transact(*args, "confirm", expected=digest)


def _budget() -> Data:
    budget = _example("management_budget")
    # 研发预算再绑定当月真实入账的手工研发支出，留出跨月调剂空间。
    base = {"department": "研发部", "account": "研发费用", "period": _END}
    setting = {**base, "type": "set", "day": "2026-09-01", "amount_fen": 10_000_000}
    budget["events"].extend(
        [
            {**setting, "id": "RD09"},
            {**setting, "id": "RD10", "period": "2026-10"},
            {
                **base,
                "id": "RD-X",
                "type": "execute",
                "day": "2026-09-15",
                "amount_fen": _MONTHS[_END][3] * 100,
                "voucher": f"{_END}/{_number(_END, 4)}",
            },
        ]
    )
    budget["events"].sort(key=lambda row: row["day"])
    return budget


def seed(folder: Path) -> None:
    """创建独立演示账套，包括待审批工资、待整改审计工单与待复核预算调剂。"""
    if not folder.is_dir() or any(folder.iterdir()):
        raise ValueError("仅可在已有的空目录中创建演示账套")
    db = folder / "demo.db"
    keys = folder / "keys"
    init_book(db, BOOK, keys, "林晓澄", "顾景川", "沈知遥")
    maker = keys / "maker.key"
    with open_payroll(db, BOOK, keys / "reviewer.key") as desk:
        BooksService(desk).publish(example_policy(), "2026-03-31")
    _save(folder, "opening", _example("books_opening"), "2026-03-31")
    with open_payroll(db, BOOK, maker) as desk:
        journal = Journal(desk)
        for month in _MONTHS:
            with _manual(month) as upload:
                journal.import_journal(upload)
    for kind in ("trade", "asset", "salary"):
        _save(folder, kind, _example("books_" + kind))
    _save(folder, "cost", _example("management_cost"))
    budget = _budget()
    _save(folder, "budget", budget)
    with open_payroll(db, BOOK, maker) as desk:
        cfg = inventory_example()
        preview = inventory_report(desk, "stock-preview", cfg, DAY, None)
        inventory_report(desk, "stock-save", cfg, DAY, preview["摘要"])
    with open_payroll(db, BOOK, keys / "auditor.key") as desk:
        audit = Assurance(desk)
        scan = audit.scan(_START, _END, _example("management_audit"))
        duplicate = next(r for r in scan["结果"]["findings"] if r["code"] == "DUPLICATE_INVOICE")
        audit.change(
            {
                "action": "open",
                "request_id": "demo-invoice-review",
                "scan": scan["档案序号"],
                "finding": duplicate["id"],
                "due": "2026-10-08",
                "note": "请核对同号同额采购发票 NO0001 的原件与报销记录，确认是否重复入账。",
            },
            DAY,
        )
    budget["events"].append(
        {
            "type": "adjust",
            "id": "RD-A",
            "day": DAY,
            "department": "研发部",
            "account": "研发费用",
            "period": _END,
            "to_period": "2026-10",
            "amount_fen": 800_000,
        }
    )
    with open_payroll(db, BOOK, maker) as desk:
        body = {"kind": "budget", "config": budget}
        pending = plan(desk, "preview", body, DAY)
        plan(desk, "propose", {**body, "digest": pending["摘要"]}, DAY)
