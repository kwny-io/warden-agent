"""F810 参数为虚构演示规则，测试工资计划和原有审批对账链路。"""

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance.health import check
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.salary_plan import plan_salary, replay_salary
from warden_agent.finance.tables import CsvUpload
from warden_agent.finance.workflow import init_book, open_payroll

type Data = dict[str, Any]
AS_OF = "2026-09-30"


@pytest.fixture
def config() -> Data:
    return {
        "version": "demo-v1",
        "month": "2026-09",
        "pay_day": "2026-10-08",
        "contributions": {
            "pension": [800, 1600],
            "medical": [200, 600],
            "unemployment": [50, 50],
            "injury": [0, 20],
            "maternity": [0, 40],
            "housing": [700, 700],
        },
        "tax_brackets": [{"up_to": 3000000, "rate_bp": 300}, {"up_to": None, "rate_bp": 1000}],
        "employees": [
            {
                "id": "E001",
                "base": 800000,
                "scheduled": 2200,
                "paid": 2100,
                "overtime": [{"hours": 200, "rate": 5000, "multiplier_bp": 15000}],
                "bonus": 30000,
                "allowance": 20000,
                "other": 0,
                "social_base": 700000,
                "housing_base": 700000,
                "tax_deduction": 500000,
                "prior_income": 0,
                "prior_deductions": 0,
                "prior_tax": 0,
                "allocations": {"研发": 6000, "管理": 4000},
            }
        ],
    }


def test_plan_cross_month_wages_and_fund(config: Data) -> None:
    initial = deepcopy(config)
    result = plan_salary(config, AS_OF)
    assert result["totals"] == {
        "headcount": 1,
        "base_pay": 763636,
        "overtime_pay": 15000,
        "bonus": 30000,
        "allowance": 20000,
        "gross": 828636,
        "employee_social": 73500,
        "employee_housing": 49000,
        "tax": 6184,
        "other": 0,
        "deducted": 128684,
        "net": 699952,
        "employer_social": 161700,
        "employer_housing": 49000,
        "employer_cost": 1039336,
    }
    row = result["employees"][0]
    assert row["contributions"]["pension"] == {
        "base": 700000,
        "employee_bp": 800,
        "employee": 56000,
        "employer_bp": 1600,
        "employer": 112000,
    }
    assert row["payouts"] == {"E001": 699952}
    assert row["allocations"] == {"研发": 623602, "管理": 415734}
    posting = result["posting_plan"]
    assert posting["cross_month"]
    assert posting["accrual"]["day"] == "2026-09-30"
    assert posting["payment"]["day"] == "2026-10-08"
    for event, expected in (("accrual", 1039336), ("payment", 828636)):
        lines = posting[event]["lines"]
        assert (
            sum(line["debit"] for line in lines)
            == sum(line["credit"] for line in lines)
            == expected
        )
    assert result["declaration"]["period"] == "2026-10"
    assert result["declaration"]["planned"]
    assert result["declaration"]["requires_review"]
    assert config == initial
    config["contributions"]["pension"][0] = 0
    assert result["source"] == initial
    assert replay_salary(json.loads(json.dumps(result))) == result


def test_submit_approve_reconcile_and_book(config: Data, tmp_path: Path) -> None:
    config["pay_day"] = "2026-09-28"
    plan = plan_salary(config, AS_OF)
    assert not plan["posting_plan"]["cross_month"]
    assert not plan["declaration"]["planned"]
    path, keys = tmp_path / "journal.db", tmp_path / "keys"
    init_book(path, "示例", keys, "制单", "复核", "审计")
    month = plan["month"]
    with open_payroll(path, "示例", keys / "maker.key") as maker:
        batch = maker.submit(month, CsvUpload(plan["payroll_csv"].encode()))["批次"]
        assert not maker.submit(month, CsvUpload(plan["payroll_csv"].encode()))["新建"]
    with open_payroll(path, "示例", keys / "reviewer.key") as reviewer:
        reviewer.process("approve", batch)
        receipt = "月份,工号,流水号,金额\n2026-09,E001,R001,6999.52\n"
        result = reviewer.process("reconcile", batch, receipts=CsvUpload(receipt.encode()))
        assert result["待复核项数"] == 0
    with open_payroll(path, "示例", keys / "maker.key") as maker:
        result = Journal(maker).post_payroll(batch, plan["pay_day"])
        assert result["新增凭证数"] == 2
    assert check(path)["凭证数"] == 2


def test_marginal_tax_and_overpayment(config: Data) -> None:
    e = config["employees"][0]
    e.update(prior_income=3500000, prior_deductions=600000, prior_tax=87000, prior_year=2026)
    result = plan_salary(config, AS_OF)
    tax = result["declaration"]["people"][0]
    assert tax["taxable"] == 3106136
    assert [band["tax"] for band in tax["bands"]] == [90000, 10614]
    assert tax["assessed"] == 100614
    assert tax["tax"] == 13614
    assert tax["next_cumulative"] == {
        "prior_income": 4328636,
        "prior_deductions": 1222500,
        "prior_tax": 100614,
        "prior_year": 2026,
    }
    e["prior_tax"] = 110000
    overpaid = plan_salary(config, AS_OF)
    assert overpaid["totals"]["tax"] == 0
    assert overpaid["declaration"]["credit_pending_review"] == 9386


def test_tax_one_round_and_share_remainder(config: Data) -> None:
    e = config["employees"][0]
    e["tax_deduction"] = 706134
    e["payouts"] = {"B": 5000, "A": 5000}
    config["tax_brackets"] = [{"up_to": 1, "rate_bp": 5000}, {"up_to": None, "rate_bp": 5000}]
    result = plan_salary(config, AS_OF)
    assert result["totals"]["tax"] == 1
    assert [b["tax"] for b in result["declaration"]["people"][0]["bands"]] == [1, 0]
    assert result["employees"][0]["payouts"] == {"A": 353068, "B": 353067}


def test_two_employees_and_weighted_rate(config: Data) -> None:
    e = config["employees"][0]
    extra = deepcopy(e)
    extra["id"] = "E,002"
    extra["paid"] = 2125
    extra["overtime"].append({"hours": 200, "rate": 5000, "multiplier_bp": 20000})
    config["employees"].append(extra)
    plan = plan_salary(config, AS_OF)
    second = plan["employees"][1]
    assert second["overtime_hours"] == 400
    assert second["overtime_rate"] == 8750
    assert second["overtime_pay"] == 35000
    assert plan["totals"]["net"] == 699952 + second["net"]
    assert '"E,002"' in plan["payroll_csv"]
    assert plan["totals"]["headcount"] == 2


def test_effective_dates_and_year_check(config: Data) -> None:
    config.update(
        month="2026-12",
        pay_day="2027-01-03",
        effective_from="2027-01-03",
        effective_to="2027-01-03",
    )
    plan = plan_salary(config, "2027-01-02")
    assert plan["declaration"]["people"][0]["year"] == 2027
    assert plan["posting_plan"]["accrual"]["day"] == "2026-12-31"
    e = config["employees"][0]
    e["prior_year"] = 2026
    with pytest.raises(ValueError, match="发薪年度"):
        plan_salary(config, AS_OF)
    e["prior_year"] = 2027
    config["pay_day"] = "2027-01-04"
    with pytest.raises(ValueError, match="生效区间"):
        plan_salary(config, AS_OF)


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("base", True),
        ("scheduled", 0),
        ("paid", 2201),
        ("other", 10000000),
        ("id", "=A1"),
        ("id", " 张三"),
        ("base", 1.5),
        ("tax_deduction", -1),
        ("housing_base", 2**63),
        ("overtime", [{"hours": 74400, "rate": 1, "multiplier_bp": 10000}]),
        ("overtime", [{"hours": 100, "rate": 1}]),
        ("allocations", {}),
        ("payouts", {"A": 100, "B": 9800}),
        ("unknown", 1),
    ],
)
def test_invalid_employee_rejected(config: Data, key: str, bad: Any) -> None:
    config["employees"][0][key] = bad
    with pytest.raises(ValueError):
        plan_salary(config, AS_OF)


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("month", "2026-13"),
        ("pay_day", "2026-08-31"),
        ("pay_day", "2026-09-31"),
        ("version", ""),
        ("employees", []),
        ("contributions", {}),
        ("tax_brackets", []),
        ("tax_brackets", [{"up_to": 100, "rate_bp": 300}]),
        ("tax_brackets", [{"up_to": 0, "rate_bp": 300}, {"up_to": None, "rate_bp": 400}]),
        ("tax_brackets", [{"up_to": 300, "rate_bp": 300}, {"up_to": None, "rate_bp": 200}]),
    ],
)
def test_invalid_config_rejected(config: Data, key: str, bad: Any) -> None:
    config[key] = bad
    with pytest.raises(ValueError):
        plan_salary(config, AS_OF)


def test_inconsistent_and_unsafe_inputs(config: Data) -> None:
    with pytest.raises(ValueError):
        plan_salary(config, "2026-11-31")
    config["employees"].append(deepcopy(config["employees"][0]))
    with pytest.raises(ValueError, match="工号重复"):
        plan_salary(config, AS_OF)
    config["employees"].pop()
    config["contributions"]["housing"][0] = True
    with pytest.raises(ValueError):
        plan_salary(config, AS_OF)
    config["contributions"]["housing"] = [0]
    with pytest.raises(ValueError):
        plan_salary(config, AS_OF)


def test_replay_detects_change(config: Data) -> None:
    plan = plan_salary(config, AS_OF)
    edited = deepcopy(plan)
    edited["employees"][0]["net"] += 1
    with pytest.raises(ValueError, match="重算"):
        replay_salary(edited)
    edited = deepcopy(plan)
    edited["source"]["version"] = "changed"
    with pytest.raises(ValueError, match="重算"):
        replay_salary(edited)
    edited = deepcopy(plan)
    edited["totals"]["headcount"] = True
    with pytest.raises(ValueError, match="重算"):
        replay_salary(edited)
    plan["algorithm"] = "unknown"
    with pytest.raises(ValueError, match="版本"):
        replay_salary(plan)
