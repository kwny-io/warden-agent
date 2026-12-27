"""通过 finance-books 解析参数和读取本地配置。账套、薪资、流水、合同皆为虚构。"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from warden_agent import cli
from warden_agent.finance.journal_controls import journal_audit
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.tables import CsvUpload
from warden_agent.finance.workflow import init_book, open_payroll

type Data = dict[str, Any]
PERIOD = ("--start", "2026-09", "--end", "2026-09")
AS_OF = ("--as-of", "2026-09-30")


@dataclass
class _Command:
    folder: Path
    capture: pytest.CaptureFixture[str]

    @property
    def db(self) -> Path:
        return self.folder / "books.db"

    def create(self, name: str) -> None:
        init_book(self.db, name, self.folder / name, "制单甲", "复核乙", "审计丙")

    def post(self, book: str, rows: str) -> int:
        payload = "日期,凭证号,科目,类别,借方,贷方\n" + rows
        with open_payroll(self.db, book, self.folder / book / "maker.key") as desk:
            result = Journal(desk).import_journal(CsvUpload(payload.encode()))
        return int(result["凭证编号"][0])

    def run(self, op: str, config: Data, *args: str, role: str = "maker", reject: str = "") -> Data:
        path = self.folder / "模拟设置.json"
        path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        argv = [
            "finance-books",
            "--db",
            str(self.db),
            "--book",
            "甲",
            "--key",
            str(self.folder / "甲" / f"{role}.key"),
            op,
            "--config",
            str(path),
            *args,
        ]
        if reject:
            with pytest.raises(SystemExit) as exc:
                cli.main(argv)
            captured = self.capture.readouterr()
            assert exc.value.code == 2 and not captured.out
            assert reject in captured.err
            return {}
        cli.main(argv)
        captured = self.capture.readouterr()
        assert not captured.err
        result = json.loads(captured.out)
        assert isinstance(result, dict)
        return result


@pytest.fixture
def command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> _Command:
    cmd = _Command(tmp_path, capsys)
    cmd.create("甲")
    return cmd


def test_organization_archive_versions_and_privacy(command: _Command) -> None:
    org: Data = {
        "book": "甲",
        "name": "示例公司",
        "currency": "CNY",
        "version": 1,
        "departments": [{"id": "D", "name": "业务部"}],
        "positions": [{"id": "P", "name": "销售", "department": "D"}],
        "people": [{"id": "E", "name": "虚构员工一号", "position": "P", "start": "2026-01-01"}],
        "salaries": [{"id": "S", "person": "E", "base_fen": 123456, "start": "2026-01-01"}],
    }
    first = command.run("organization", org, *AS_OF)
    assert first["已归档"] and first["结果"]["summary"] == {
        "people": 1,
        "departments": 1,
        "positions": 1,
        "salaries": 1,
    }
    printable = json.dumps(first, ensure_ascii=False)
    assert "虚构员工一号" not in printable and "base_fen" not in printable
    assert command.run("organization", org, *AS_OF) == first
    org["salaries"][0]["base_fen"] += 10
    command.run("organization", org, *AS_OF, reject="版本")
    second = command.run("organization", {**org, "version": 2}, *AS_OF)
    assert second["档案序号"] > first["档案序号"]
    assert second["结果"]["digest"] != first["结果"]["digest"]
    command.run("organization", org, *AS_OF, reject="版本")


def test_consolidate_dual_authorization_fx_and_elimination(command: _Command) -> None:
    command.create("乙")
    command.post("甲", "2026-09-01,1,应收乙,资产,7,\n2026-09-01,1,服务收入,收入,,7\n")
    command.post("乙", "2026-09-01,1,研发费用,费用,1,\n2026-09-01,1,应付甲,负债,,1\n")
    command.post("乙", "2026-09-02,2,现金,资产,2.01,\n2026-09-02,2,资本,权益,,2.01\n")
    plan: Data = {
        "currency": "CNY",
        "books": {
            "甲": {"currency": "CNY", "rate_num": 1, "rate_den": 1},
            "乙": {
                "currency": "USD",
                "rate_num": 7,
                "rate_den": 1,
                "accounts": {"现金": "银行存款"},
            },
        },
        "eliminations": [
            {
                "id": "X1",
                "receivable": {"book": "甲", "account": "应收乙"},
                "payable": {"book": "乙", "account": "应付甲"},
                "amount_fen": 700,
            }
        ],
    }
    args = (*PERIOD, "--member", "乙")
    reviewer = str(command.folder / "乙" / "reviewer.key")
    command.run("consolidate", plan, *args, reviewer, reject="无权")
    command.run(
        "consolidate",
        plan,
        *args,
        str(command.folder / "乙" / "maker.key"),
        role="reviewer",
        reject="无权",
    )
    command.run(
        "consolidate",
        plan,
        *args,
        str(command.folder / "甲" / "reviewer.key"),
        role="reviewer",
        reject="无权",
    )
    result = command.run("consolidate", plan, *args, reviewer, role="reviewer")
    summary = result["summary"]
    assert result["trial"]["balanced"] and summary["book_count"] == 2
    assert summary["voucher_count"] == 3 and summary["eliminated_fen"] == 700
    assert summary["assets_fen"] == summary["equity_fen"] == 1407
    assert summary["profit_fen"] == summary["liabilities_fen"] == 0
    rows = {row["account"]: row for row in result["accounts"]}
    assert rows["银行存款"]["closing_fen"] == 1407
    assert rows["应收乙"]["closing_fen"] == rows["应付甲"]["closing_fen"] == 0
    for name in ("甲", "乙"):
        with open_payroll(command.db, name, command.folder / name / "reviewer.key") as desk:
            assert sum(e["action"] == "report" for e in journal_audit(desk.db, name)) == 1


def test_dimensions_follow_voucher(command: _Command) -> None:
    key = command.post("甲", "2026-09-03,3,银行存款,资产,8.15,\n2026-09-03,3,服务收入,收入,,8.15\n")
    cfg: Data = {
        "accounts": [
            {"name": "资产类", "code": "1", "kind": "资产"},
            {"name": "银行存款", "code": "1002", "kind": "资产", "parent": "1"},
            {"name": "服务收入", "code": "6001", "kind": "收入"},
        ],
        "dimensions": [{"voucher": key, "department": "销售部", "project": "项目甲"}],
    }
    result = command.run("dimensions", cfg, *PERIOD)["结果"]
    assert result["勾稽"]["平衡"] and result["科目层级"][0]["期末余额"] == 815
    assert {x["凭证编号"] for x in result["辅助明细"]} == {key}
    assert {(r["部门"], r["项目"]) for r in result["部门项目辅助账"]} == {("销售部", "项目甲")}
    cfg["dimensions"][0]["voucher"] += 1
    command.run("dimensions", cfg, *PERIOD, reject="原凭证")


def test_template_check_only_archives_valid_input(command: _Command) -> None:
    file = command.folder / "流水.csv"
    config: Data = {
        "name": "模拟银行",
        "version": "v1",
        "kind": "bank",
        "mapping": {"交易日": "日期", "发生额": "金额", "编号": "流水号"},
    }
    args = (*AS_OF, "--file", str(file))
    file.write_text("交易日,发生额,编号\n2026-09-01,2.345,B01\n", encoding="utf-8-sig")
    bad = command.run("template-check", config, *args)
    assert not bad["已归档"] and "档案序号" not in bad and bad["结果"]["errors"][0]["row"] == 2
    file.write_text("交易日,发生额,编号\n2026-09-01,2.34,B01\n", encoding="utf-8-sig")
    passed = command.run("template-check", config, *args)
    assert passed["已归档"] and passed["结果"]["ok"] and passed["结果"]["row_count"] == 1
    assert passed["结果"]["source_sha256"] == hashlib.sha256(file.read_bytes()).hexdigest()
    assert "normalized_csv" not in passed["结果"]
    assert command.run("template-check", config, *args) == passed


def test_outlook_contract_and_backtest(command: _Command) -> None:
    command.post("甲", "2026-08-03,1,银行存款,资产,1.01,\n2026-08-03,1,服务收入,收入,,1.01\n")
    command.post("甲", "2026-09-03,2,银行存款,资产,2.02,\n2026-09-03,2,服务收入,收入,,2.02\n")
    cfg: Data = {
        "window": 2,
        "season": 0,
        "horizon": 2,
        "contracts": [{"id": "合同甲", "month": "2026-10", "revenue": 800, "collection": 300}],
    }
    result = command.run("outlook", cfg, "--start", "2026-08", "--end", "2026-09")["结果"]
    october, november = result["预测月度"]
    assert october["月份"] == "2026-10" and october["收入"] == 952
    assert october["现金净流量"] == 452 and november["现金净流量"] == 152
    assert november["期末现金"] == 907
    assert result["滚动回测"]["指标"]["收入"]["平均绝对误差"] == 101
