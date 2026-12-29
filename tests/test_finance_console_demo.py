"""演示账套在全新临时目录中通过实际制单、复核、审计与报表服务验收。"""

from pathlib import Path

import pytest

from warden_agent.finance.audit_cases import Assurance
from warden_agent.finance.batches import current_batch
from warden_agent.finance.book_archive import archives
from warden_agent.finance.books_service import BooksService
from warden_agent.finance.console_demo import BOOK, DAY, classifications, seed
from warden_agent.finance.console_plans import inventory_report, pending, plan
from warden_agent.finance.health import check
from warden_agent.finance.workflow import open_payroll


def test_seed_only_uses_empty_directory(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="空目录"):
        seed(tmp_path / "missing")
    sentinel = tmp_path / "demo.db"
    sentinel.write_bytes(b"keep")
    with pytest.raises(ValueError, match="空目录"):
        seed(tmp_path)
    assert sentinel.read_bytes() == b"keep"
    assert not (tmp_path / "keys").exists()


def test_seed_matches_financial_statements_every_month(tmp_path: Path) -> None:
    seed(tmp_path)
    db = tmp_path / "demo.db"
    health = check(db)
    assert health["账套数"] == health["工资批次"] == 1 and health["凭证数"] == 50
    assert health["完整性"] == "通过" and health["待交付"] == 0
    with open_payroll(db, BOOK, tmp_path / "keys" / "reviewer.key") as desk:
        service = BooksService(desk)
        months = [f"2026-{m:02d}" for m in range(4, 10)]
        revenue = []
        expenses = []
        for month in months:
            labels = classifications(month, month)
            assert len(labels) == 6 and labels[f"{month}/记-{month[-2:]}01"] == "经营"
            report = service.report("statements", month, month, {"classifications": labels})["结果"]
            assert report["汇总"]["全部通过"]
            assert report["现金流量表"]["流入"] > 0 and report["现金流量表"]["流出"] > 0
            revenue.append(report["利润表"]["收入"])
            expenses.append(report["利润表"]["费用"])
        assert len(set(revenue)) == len(set(expenses)) == 6
        full = service.report(
            "statements",
            months[0],
            months[-1],
            {"classifications": classifications(months[0], months[-1])},
        )["结果"]
        assert full["台账核对"]["核对状态"] == "一致"
        assert full["汇总"]["全部通过"] and full["汇总"]["本期凭证数"] == 49
        assert sum(revenue) == full["利润表"]["收入"] == 315310900
        assert sum(expenses) == full["利润表"]["费用"] == 227655334
        assert full["利润表"]["净利润"] == 87655566
        assert full["现金流量表"]["期末现金"] == 88459798
        assert {"管理费用", "主营业务成本", "研发费用", "销售费用", "采购费用"} <= {
            row["科目"] for row in full["利润表"]["明细"]
        }
        assert {row["kind"] for row in archives(desk.db, BOOK).values()} >= {
            "opening",
            "policy",
            "asset",
            "trade",
            "salary",
            "cost",
            "budget",
            "stockbook",
            "audit",
            "case",
            "proposal",
        }
        stock = inventory_report(desk, "stock", {}, DAY, None)
        assert stock["summary"]["inventory"] == 1206 and stock["summary"]["balanced"]
    with pytest.raises(ValueError, match="空目录"):
        seed(tmp_path)
    assert check(db)["凭证数"] == 50


def test_demo_workflows_can_continue(tmp_path: Path) -> None:
    seed(tmp_path)
    db = tmp_path / "demo.db"
    keys = tmp_path / "keys"
    with open_payroll(db, BOOK, keys / "auditor.key") as desk:
        cases = Assurance(desk).cases(DAY)["工单"]
        assert len(cases) == 1 and cases[0]["状态"] == "open"
        assert cases[0]["历史"][0]["code"] == "DUPLICATE_INVOICE"
    with open_payroll(db, BOOK, keys / "reviewer.key") as desk:
        batch = current_batch(desk.db, BOOK, "2026-09")
        assert batch and desk.process("view", batch["id"])["审批状态"] == "submitted"
        rows = pending(desk)["rows"]
        assert len(rows) == 1 and rows[0]["kind"] == "budget" and not rows[0]["reviewed"]
        body = rows[0]
        inspected = plan(desk, "inspect", body, DAY)
        assert inspected["规则结论"] == "review" and inspected["摘要"] == body["digest"]
    with pytest.raises(PermissionError), open_payroll(db, BOOK, keys / "maker.key") as desk:
        plan(desk, "finish", body, DAY)
    with open_payroll(db, BOOK, keys / "reviewer.key") as desk:
        assert plan(desk, "approve", body, DAY)["复核通过"]
    with open_payroll(db, BOOK, keys / "maker.key") as desk:
        assert pending(desk)["rows"][0]["reviewed"]
        result = plan(desk, "finish", body, DAY)
        assert result["新增凭证数"] == 0 and not pending(desk)["rows"]
        assert plan(desk, "finish", body, DAY)["重复确认"]
        assert BooksService(desk).replay(result["档案序号"])["历史校验"] == "重算一致"
