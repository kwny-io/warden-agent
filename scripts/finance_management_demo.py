"""第九阶段独立演练，创建临时账套，业务输入一律来自虚构样例。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from warden_agent.finance.audit_cases import Assurance
from warden_agent.finance.books_service import BooksService
from warden_agent.finance.health import check
from warden_agent.finance.rule_engine import example_policy
from warden_agent.finance.workflow import init_book, open_payroll

EX = Path(__file__).resolve().parents[1] / "src/warden_agent/finance/examples"
type Data = dict[str, Any]


def _config(name: str) -> Data:
    result = json.loads((EX / f"management_{name}.json").read_text(encoding="utf8"))
    if not isinstance(result, dict):
        raise ValueError("样例无效")
    return result


def demo(folder: Path) -> Data:
    db = folder / "demo.db"
    keys = folder / "keys"
    book = "模拟工厂"
    day = "2026-09-30"
    init_book(db, book, keys, "制单甲", "复核乙", "审计丙")
    maker, reviewer, auditor = (keys / f"{r}.key" for r in ("maker", "reviewer", "auditor"))
    with open_payroll(db, book, reviewer) as desk:
        BooksService(desk).publish(example_policy(), day)
    output: Data = {"说明": "整数分，演示数据仅用于软件核验"}
    for kind in ("cost", "budget"):
        args = (kind, _config(kind), day)
        with open_payroll(db, book, maker) as desk:
            preview = BooksService(desk).transact(*args, "preview")
        sha = preview["摘要"]
        if preview["规则结论"] == "review":
            with open_payroll(db, book, reviewer) as desk:
                BooksService(desk).transact(*args, "review", expected=sha)
        with open_payroll(db, book, maker) as desk:
            service = BooksService(desk)
            result = service.transact(*args, "confirm", expected=sha)
            retry = service.transact(*args, "confirm", expected=sha)
            saved = service.replay(result["档案序号"])
            output[kind] = {
                **saved["结果"]["summary"],
                "规则结论": preview["规则结论"],
                "档案核验": saved["历史校验"],
                "新增凭证数": result["新增凭证数"],
                "重试新增凭证数": retry["新增凭证数"],
            }
    with open_payroll(db, book, auditor) as desk:
        audit = Assurance(desk)
        scan = audit.scan("2026-08", "2026-09", _config("audit"))
        findings = scan["结果"]["findings"]
        output["审计线索"] = [f["code"] for f in findings]
        case = audit.change(
            {
                "action": "open",
                "request_id": "open1",
                "scan": scan["档案序号"],
                "finding": findings[0]["id"],
                "due": "2026-10-02",
                "note": "模拟重复单据核查",
            },
            day,
        )
    with open_payroll(db, book, maker) as desk:
        svc = BooksService(desk)
        report = svc.report("statements", "2026-08", "2026-09", {})["结果"]
        output["三表勾稽"] = report["汇总"]["全部通过"]
        output["台账核对"] = report["台账核对"]["科目核对"]
        output["净利润"] = report["利润表"]["净利润"]
        outlook = svc.report("outlook", "2026-08", "2026-09", _config("forecast"))["结果"]
        output["预测首月"] = outlook["预测月度"][0]
    for action, key, note in (
        ("submit", maker, "提交模拟核查资料"),
        ("verify", reviewer, "已独立复核"),
        ("close", auditor, "关闭模拟工单"),
    ):
        import hashlib

        with open_payroll(db, book, key) as desk:
            proof = hashlib.sha256((EX / "management_audit.json").read_bytes()).hexdigest()
            case = Assurance(desk).change(
                {
                    "request_id": action,
                    "action": action,
                    "case": case["工单"],
                    "expected_seq": case["序号"],
                    "note": note,
                },
                "2026-10-01",
                proof if action == "submit" else None,
            )
    output["工单状态"] = case["状态"]
    output["账库校验"] = check(db)
    return output


if __name__ == "__main__":
    with TemporaryDirectory(prefix="warden-management-") as tmp:
        print(json.dumps(demo(Path(tmp)), ensure_ascii=False, indent=2))
