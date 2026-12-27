"""对照独立手算结果，验证开户、入账、规则、回单、锁期、回放和正式 CLI。"""

import json
import runpy
import socket
import sqlite3
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

import pytest

from warden_agent import cli
from warden_agent.finance.books_service import BooksService
from warden_agent.finance.health import check
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.rule_engine import example_policy
from warden_agent.finance.tables import CsvUpload
from warden_agent.finance.workflow import Payroll, init_book, open_payroll

type Data = dict[str, Any]
ROOT = Path(__file__).parents[1]
EX = ROOT / "src/warden_agent/finance/examples"
DAY = "2026-09-30"
PAID = "2026-10-08"


def _read(kind: str) -> Data:
    obj = json.loads((EX / f"books_{kind}.json").read_text(encoding="utf8"))
    assert isinstance(obj, dict)
    return obj


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "模拟.db"
    init_book(path, "测试", tmp_path / "keys", "甲", "乙", "丙")
    return path


def _open(db: Path, role: str = "maker") -> AbstractContextManager[Payroll]:
    return open_payroll(db, "测试", db.parent / "keys" / f"{role}.key")


def _publish(db: Path, policy: Data) -> None:
    with _open(db, "reviewer") as desk:
        BooksService(desk).publish(policy, DAY)


def test_all_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(*args: Any, **kwargs: Any) -> None:
        pytest.fail("核算不应连接网络")

    monkeypatch.setattr(socket.socket, "connect", offline)
    monkeypatch.setattr(socket, "getaddrinfo", offline)
    script = runpy.run_path(str(ROOT / "scripts/finance_books_demo.py"))
    result = script["demo"](tmp_path)
    assert result["账库校验"]["凭证数"] == 10
    assert result["账库校验"]["已结月份"] == 3
    assert result["重试新增凭证数"] == 0 and result["回放一致数"] == 4
    assert result["三表勾稽"] and result["试算平衡"]["平衡"]
    assert result["试算平衡"]["借方发生"] == 3952972
    assert [line["差额"] for line in result["台账核对"]] == [0] * 5
    assert result["净利润"] == 1500000 - 30000 - 20000 - 1039336
    assert result["应发"] == 828636 and result["实发"] == 699952
    cash = 2000000 + 400000 - 15000 - 120000 - 699952
    assert result["现金流量表"]["期末现金"] == cash
    assert result["期末"]["资产合计"] == cash + 1100000 + 100000
    assert result["期末"]["负债合计"] == 15000 + 1039336 - 699952
    assert result["期末"]["权益合计"] == 2000000 + result["净利润"]
    ending = {row["科目"]: row["期末余额"] for row in result["总账"]}
    assert ending["银行存款"] == cash
    assert ending["应收账款"] == result["应收"] == 1100000
    assert -ending["应付账款"] == result["应付"] == 15000
    assert ending["固定资产"] + ending["累计折旧"] == result["固定资产净值"] == 100000


def _submit(db: Path) -> int:
    data = _read("salary")
    with _open(db) as desk:
        service = BooksService(desk)
        digest = service.transact("salary", data, DAY, "preview")["摘要"]
        result = service.transact("salary", data, DAY, "confirm", expected=digest)
        return int(result["批次"])


def test_salary_one_cent_and_cross_month_rollback(db: Path) -> None:
    _publish(db, example_policy())
    batch = _submit(db)
    with _open(db, "reviewer") as desk:
        desk.process("approve", batch)
        wrong = (EX / "books_receipts.csv").read_bytes().replace(b"6999.52", b"6999.53")
        report = desk.process("reconcile", batch, receipts=CsvUpload(wrong))["银行对账"]
        assert report["待复核"] and report["规则检查"][0]["result"]["action"] == "review"
        assert report["规则检查"][0]["event"] == {
            "kind": "salary",
            "expected_fen": 699952,
            "paid_fen": 699953,
        }
    with pytest.raises(ValueError, match="回单"), _open(db) as desk:
        Journal(desk).post_payroll(batch, PAID)
    with _open(db, "reviewer") as desk:
        result = desk.process("reconcile", batch, receipts=EX / "books_receipts.csv")
        assert result["待复核项数"] == 0
        assert desk.process("replay", batch)["历史校验"] == "重算一致"
    with pytest.raises(ValueError, match="日期"), _open(db) as desk:
        Journal(desk).post_payroll(batch, DAY)
    with pytest.raises(sqlite3.IntegrityError, match="模拟中断"), _open(db) as desk:
        desk.db.execute("""CREATE TEMP TRIGGER interrupt_pay BEFORE INSERT ON finance_vouchers
                     WHEN NEW.day='2026-10-08' BEGIN SELECT RAISE(ABORT,'模拟中断'); END""")
        Journal(desk).post_payroll(batch, PAID)
    assert check(db)["凭证数"] == 0
    with _open(db) as desk:
        assert Journal(desk).post_payroll(batch, PAID)["新增凭证数"] == 2
        service = BooksService(desk)
        sep = service.report("ledger", "2026-09", "2026-09", {})["结果"]
        oct_result = service.report("ledger", "2026-10", "2026-10", {})["结果"]
        assert "银行存款" not in sep["科目表"]
        assert next(i["期末余额"] for i in sep["总账"] if i["科目"] == "应付职工薪酬") == -828636
        assert next(i["期末余额"] for i in oct_result["总账"] if i["科目"] == "应付职工薪酬") == 0
        assert next(i["期末余额"] for i in oct_result["总账"] if i["科目"] == "银行存款") == -699952
    assert check(db)["凭证数"] == 2


def test_csv_invalidates_prior_plan_preview(db: Path) -> None:
    config = _read("salary")
    with _open(db) as desk:
        svc = BooksService(desk)
        digest = svc.transact("salary", config, DAY, "preview")["摘要"]
        desk.submit("2026-09", EX / "payroll_ready.csv")
    with pytest.raises(ValueError, match="预览"), _open(db) as desk:
        BooksService(desk).transact("salary", config, DAY, "confirm", expected=digest)
    assert check(db)["工资批次"] == 1


def test_revision_cannot_reuse_approval_even_when_net_is_equal(db: Path) -> None:
    first = _submit(db)
    with _open(db, "reviewer") as desk:
        desk.process("approve", first)
    with _open(db) as desk:
        changed = _read("salary")
        changed["pay_day"] = "2026-10-09"
        service = BooksService(desk)
        preview = service.transact("salary", changed, DAY, "preview")
        second = service.transact("salary", changed, DAY, "confirm", expected=preview["摘要"])
        assert second["修订"] == 2 and second["批次"] != first
        assert not desk.process("view", first)["当前有效"]
    with pytest.raises(ValueError), _open(db, "reviewer") as desk:
        desk.process("reconcile", first, receipts=EX / "books_receipts.csv")


@pytest.mark.parametrize("decision", ["review", "block"])
def test_rule_gate_and_bound_replay(db: Path, decision: str) -> None:
    policy = example_policy()
    rule = policy["versions"][0]["rules"][1]
    rule.update(value=100000, action=decision)
    _publish(db, policy)
    asset = _read("asset")
    with _open(db) as desk:
        preview = BooksService(desk).transact("asset", asset, DAY, "preview")
        assert preview["规则结论"] == decision
        digest = preview["摘要"]
    with pytest.raises(ValueError if decision == "block" else PermissionError), _open(db) as desk:
        BooksService(desk).transact("asset", asset, DAY, "confirm", expected=digest)
    assert check(db)["凭证数"] == 0
    if decision == "block":
        with pytest.raises(ValueError), _open(db, "reviewer") as desk:
            BooksService(desk).transact("asset", asset, DAY, "review", expected=digest)
        return
    with _open(db, "reviewer") as desk:
        svc = BooksService(desk)
        assert svc.transact("asset", asset, DAY, "inspect")["摘要"] == digest
        svc.transact("asset", asset, DAY, "review", expected=digest)
    with _open(db) as desk:
        svc = BooksService(desk)
        posted = svc.transact("asset", asset, DAY, "confirm", expected=digest)
        assert posted["新增凭证数"] == 2
    policy["versions"].append(
        {"version": 2, "effective": "2026-10-01", "rules": [{**rule, "action": "block"}]}
    )
    _publish(db, policy)
    with _open(db, "reviewer") as desk:
        replay = BooksService(desk).replay(posted["档案序号"])
        assert replay["规则检查"][0]["result"]["version"] == 1
        assert replay["历史校验"] == "重算一致"
    with pytest.raises(PermissionError), _open(db, "auditor") as desk:
        BooksService(desk).replay(posted["档案序号"])


def test_subledger_difference_and_privacy(db: Path) -> None:
    cfg = _read("asset")
    with _open(db) as desk:
        svc = BooksService(desk)
        digest = svc.transact("asset", cfg, DAY, "preview")["摘要"]
        svc.transact("asset", cfg, DAY, "confirm", expected=digest)
        sep = svc.report("ledger", "2026-09", "2026-09", {})["结果"]["台账核对"]
        assert sep["核对状态"] == "一致" and sep["资产明细"][0]["net"] == 110000
    with _open(db, "auditor") as desk:
        result = BooksService(desk).report("statements", "2026-10", "2026-10", {})["结果"]
        assert not result["汇总"]["全部通过"]
        assert result["台账核对"]["核对状态"] == "有差异"
        assert "资产明细" not in result["台账核对"]
        assert result["台账核对"]["科目核对"][1]["差额"] == -10000


def test_cli_strict_input_and_replay(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = tmp_path / "rules.json"
    config.write_text(json.dumps(example_policy()), encoding="utf8")
    args = [
        "finance-books",
        "rules-test",
        "--config",
        str(config),
        "--as-of",
        PAID,
        "--event",
        str(EX / "books_event.json"),
    ]
    cli.main(args)
    saved = capsys.readouterr().out
    assert json.loads(saved)["action"] == "review"
    expected = tmp_path / "expected.json"
    expected.write_text(saved, encoding="utf8")
    cli.main([*args, "--expected", str(expected)])
    assert capsys.readouterr().out == saved
    for raw in ('{"versions":[],"versions":[]}', '{"rate":1.1}', '{"rate":NaN}'):
        config.write_text(raw, encoding="utf8")
        with pytest.raises(SystemExit) as err:
            cli.main(args)
        assert err.value.code == 2 and not capsys.readouterr().out
