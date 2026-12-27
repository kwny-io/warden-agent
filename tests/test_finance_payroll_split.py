"""只允许已审批计划明确指定的拆分，各账户分厘核对和跨批次流水登记。"""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance.books_service import BooksService
from warden_agent.finance.health import check
from warden_agent.finance.payroll_bank import reconcile_batch, reconcile_payroll
from warden_agent.finance.payroll_posting import build_planned
from warden_agent.finance.rule_engine import example_policy
from warden_agent.finance.tables import CsvUpload
from warden_agent.finance.workflow import init_book, open_payroll

type Data = dict[str, Any]
MONTH = "2026-09"
DAY = "2026-09-30"
HEAD = "月份,工号,账户别名,流水号,金额\n"
GOOD = "2026-09,E001,A,001,4199.71\n2026-09,E001,B,002,2799.81\n"
OLD = "月份,工号,流水号,金额\n2026-09,E001,001,6999.52\n"


@pytest.fixture
def config() -> Data:
    src = (
        Path(__file__).resolve().parents[1] / "src/warden_agent/finance/examples/books_salary.json"
    )
    result: Data = json.loads(src.read_text(encoding="utf8"))
    result["employees"][0]["payouts"] = {"A": 6000, "B": 4000}
    return result


def _csv(rows: str = GOOD) -> CsvUpload:
    return CsvUpload((HEAD + rows).encode("utf-8-sig"))


def _payload(config: Data) -> Data:
    return build_planned(config, DAY, 0, None)


def test_split_and_implicit_default_account(config: Data) -> None:
    second = deepcopy(config["employees"][0])
    second["id"] = "E002"
    del second["payouts"]
    config["employees"].append(second)
    source = _csv(GOOD + "2026-09,E002,E002,003,6999.52\n")
    result = reconcile_batch(_payload(config), MONTH, source)
    assert result["流水号"] == ["001", "002", "003"]
    assert not result["待复核"]
    assert result["汇总"]["银行笔数"] == 3
    assert result["汇总"]["计薪人次"] == 2
    assert result["汇总"]["银行合计"] == "13999.04"
    assert [a["计划金额"] for a in result["对账明细"][0]["分账明细"]] == ["4199.71", "2799.81"]


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        (GOOD.replace("4199.71", "4199.70").replace("2799.81", "2799.82"), "疑似少发"),
        (GOOD.replace("B,002", "C,002"), "计划外账户"),
        (GOOD.replace("B,002", "A,002"), "同账户多笔"),
        (GOOD.replace("B,002", "B,001"), "重复流水号"),
        (GOOD.replace("B,002", "B,"), "缺少流水号"),
        (GOOD.replace("B,002", ",002"), "缺少账户别名"),
        (GOOD.replace("E001,B", "E002,B"), "工资表无此工号"),
        (GOOD.replace("09,E001,B", "10,E001,B"), "跨月"),
        (GOOD.splitlines()[0], "漏付"),
        (GOOD + "2026-09,E001,B,003,0.01", "个人合计多发"),
        ("", "漏付"),
    ],
)
def test_split_errors(config: Data, rows: str, reason: str) -> None:
    result = reconcile_batch(_payload(config), MONTH, _csv(rows))
    assert result["汇总"]["状态"] == "待复核"
    assert any(reason in r["问题"] for r in result["待复核"])
    if "4199.70" in rows:
        assert result["汇总"]["银行减试算"] == "0.00"
        assert [a["差额"] for a in result["待复核"][0]["分账明细"]] == ["-0.01", "0.01"]


def test_no_downgrade_or_snapshot_change(config: Data) -> None:
    data = _payload(config)
    with pytest.raises(ValueError, match="账户别名"):
        reconcile_batch(data, MONTH, CsvUpload(OLD.encode()))
    archived = reconcile_payroll(data["工资试算"], MONTH, CsvUpload(OLD.encode()))
    assert reconcile_batch(data, MONTH, CsvUpload(OLD.encode()), [archived]) == archived
    with pytest.raises(ValueError, match="归档"):
        reconcile_batch(
            data, MONTH, CsvUpload(OLD.replace("001,6999", "006,6999").encode()), [archived]
        )
    data["薪资计划"]["config"]["employees"][0]["payouts"] = {"B": 10000}
    with pytest.raises(ValueError, match="快照"):
        reconcile_batch(data, MONTH, _csv())


def test_legacy_csv_rules_keep_rejecting_splits(config: Data) -> None:
    del config["employees"][0]["payouts"]
    data = _payload(config)
    old = deepcopy(data)
    old.pop("薪资计划")
    old["算法版本"] = "payroll-v1"
    split = HEAD.replace("账户别名,", "") + GOOD.replace(",A,", ",").replace(",B,", ",")
    for payload in (old, data):
        with pytest.raises(ValueError, match="表头"):
            reconcile_batch(payload, MONTH, _csv())
        result = reconcile_batch(payload, MONTH, CsvUpload(split.encode()))
        assert "多笔" in result["待复核"][0]["问题"]
        assert reconcile_batch(payload, MONTH, CsvUpload(OLD.encode()))["汇总"]["状态"] == "通过"


def test_registered_references_and_policy(config: Data, tmp_path: Path) -> None:
    db = tmp_path / "live.db"
    keys = tmp_path / "keys"
    init_book(db, "demo", keys, "甲", "乙", "丙")
    with open_payroll(db, "demo", keys / "reviewer.key") as desk:
        BooksService(desk).publish(example_policy(), DAY)
    with open_payroll(db, "demo", keys / "maker.key") as maker:
        batch = maker.submit_plan(config, DAY)["批次"]
    with open_payroll(db, "demo", keys / "reviewer.key") as desk:
        desk.process("approve", batch)
        fail = desk.process("reconcile", batch, receipts=_csv(GOOD.replace("2799.81", "2799.80")))
        assert fail["待复核项数"] == 1
        assert desk.db.execute("SELECT count(*) FROM payroll_receipts").fetchone() == (0,)
        success = desk.process("reconcile", batch, receipts=_csv())
        assert success["待复核项数"] == 0
        events = success["银行对账"]["规则检查"]
        assert len(events) == 1
        assert events[0]["event"] == {"kind": "salary", "expected_fen": 699952, "paid_fen": 699952}
        assert desk.process("reconcile", batch, receipts=_csv()) == success
        desk.verified_payment(batch)
        assert desk.db.execute(
            "SELECT reference FROM payroll_receipts ORDER BY reference"
        ).fetchall() == [("001",), ("002",)]
    config.update(month="2026-10", pay_day="2026-11-08")
    with open_payroll(db, "demo", keys / "maker.key") as maker:
        second = maker.submit_plan(config, "2026-10-31")["批次"]
    with open_payroll(db, "demo", keys / "reviewer.key") as desk:
        desk.process("approve", second)
    with (
        pytest.raises(ValueError, match="其他批次"),
        open_payroll(db, "demo", keys / "reviewer.key") as desk,
    ):
        desk.process("reconcile", second, receipts=_csv(GOOD.replace("09", "10")))
    assert check(db)["工资批次"] == 2
