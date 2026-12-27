"""九阶段联合验收。通过真实命令行验证审批、错账拦截、审计证据和模型回滚。"""

import json
import runpy
import socket
from pathlib import Path
from typing import Any

import pytest

from warden_agent import cli
from warden_agent.finance.books_service import BooksService
from warden_agent.finance.health import check
from warden_agent.finance.workflow import init_book, open_payroll

type Data = dict[str, Any]
ROOT = Path(__file__).parents[1]
EX = ROOT / "src/warden_agent/finance/examples"
DAY = "2026-09-30"


def example(name: str) -> Data:
    result = json.loads((EX / f"management_{name}.json").read_text(encoding="utf8"))
    assert isinstance(result, dict)
    return result


def test_demo_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def deny(*args: Any, **kwargs: Any) -> None:
        pytest.fail("离线核算不应访问网络")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    data = runpy.run_path(str(ROOT / "scripts/finance_management_demo.py"))["demo"](tmp_path)
    assert data["净利润"] == 566 and data["三表勾稽"]
    assert [r["差额"] for r in data["台账核对"]] == [0] * 5
    assert data["cost"]["difference"] == 0
    assert data["cost"]["inventory"] + data["cost"]["wip"] + data["cost"]["cogs"] == 1102
    assert data["budget"]["executed_fen"] == 334 and data["budget"]["available_fen"] == 166
    assert data["budget"]["规则结论"] == "review"
    assert data["cost"]["重试新增凭证数"] == data["budget"]["新增凭证数"] == 0
    assert "DUPLICATE_INVOICE" in data["审计线索"] and "FUND_CYCLE" in data["审计线索"]
    assert data["工单状态"] == "closed" and data["预测首月"]["收入"] == 100450
    assert data["账库校验"]["凭证数"] == 7


class Runner:
    def __init__(self, root: Path, cap: pytest.CaptureFixture[str]):
        self.cap = cap
        self.db = root / "demo.db"
        self.keys = root / "keys"
        self.config = root / "input.json"
        init_book(self.db, "甲", self.keys, "制单", "复查", "审计")

    def run(
        self, role: str, op: str, *args: str, cfg: Data | None = None, fail: bool = False
    ) -> Data:
        argv = [
            "finance-books",
            "--db",
            str(self.db),
            "--book",
            "甲",
            "--key",
            str(self.keys / f"{role}.key"),
            op,
            *args,
        ]
        if cfg is not None:
            self.config.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf8")
            argv.extend(["--config", str(self.config)])
        if fail:
            with pytest.raises(SystemExit) as err:
                cli.main(argv)
            out = self.cap.readouterr()
            assert err.value.code == 2 and out.err and not out.out
            return {}
        cli.main(argv)
        data = json.loads(self.cap.readouterr().out)
        assert isinstance(data, dict)
        return data

    def cost(self) -> None:
        args = ("cost", "--as-of", DAY)
        data = example("cost")
        sha = self.run("maker", "preview", *args, cfg=data)["摘要"]
        result = self.run("maker", "confirm", *args, "--digest", sha, cfg=data)
        assert result["新增凭证数"] == 7


@pytest.fixture
def ledger(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Runner:
    return Runner(tmp_path, capsys)


def test_budget_evidence_and_approval(ledger: Runner) -> None:
    data = example("budget")
    args = ("budget", "--as-of", DAY)
    run = ledger.run
    run("maker", "preview", *args, cfg=data, fail=True)
    ledger.cost()
    bad = example("budget")
    bad["events"][2]["amount_fen"] = 333
    run("maker", "preview", *args, cfg=bad, fail=True)
    preview = run("maker", "preview", *args, cfg=data)
    assert preview["规则结论"] == "review"
    assert preview["计划"]["voucher_evidence"][0]["voucher_id"] == 7
    digest = ("--digest", preview["摘要"])
    run("maker", "review", *args, *digest, cfg=data, fail=True)
    run("maker", "confirm", *args, *digest, cfg=data, fail=True)
    run("reviewer", "review", *args, *digest, cfg=data)
    changed = example("budget")
    changed["events"][0]["amount_fen"] = 700
    run("maker", "confirm", *args, *digest, cfg=changed, fail=True)
    result = run("maker", "confirm", *args, *digest, cfg=data)
    assert result["新增凭证数"] == 0 and check(ledger.db)["凭证数"] == 7
    assert run("maker", "confirm", *args, *digest, cfg=data)["重复确认"]
    original = run("reviewer", "replay", "--seq", str(result["档案序号"]))
    assert original["结果"]["summary"]["available_fen"] == 166
    data["events"][0]["amount_fen"] = 550
    run("maker", "preview", *args, cfg=data, fail=True)
    cost = example("cost")
    cost["events"].append(
        {"id": "I2", "type": "issue", "day": DAY, "order": "A", "sku": "MAT", "qty": 5}
    )
    run("maker", "preview", "cost", "--as-of", DAY, cfg=cost, fail=True)
    assert check(ledger.db)["凭证数"] == 7


def test_audit_return_recheck_evidence_and_tamper(ledger: Runner, tmp_path: Path) -> None:
    ledger.cost()
    run = ledger.run
    args = ("--start", "2026-08", "--end", "2026-09")
    run("maker", "smart-audit", *args, cfg=example("audit"), fail=True)
    scan = run("auditor", "smart-audit", *args, cfg=example("audit"))
    seq = scan["档案序号"]
    assert run("reviewer", "audit-show", "--seq", str(seq))["凭证未变化"]
    run("maker", "audit-show", "--seq", str(seq), fail=True)
    assert not scan["结果"]["benford"]["applicable"]
    opening = {
        "action": "open",
        "scan": seq,
        "finding": scan["结果"]["findings"][0]["id"],
        "due": "2026-10-01",
        "request_id": "a",
        "note": "复核模拟单据",
    }
    day = ("--as-of", DAY)
    run("reviewer", "case", *day, cfg=opening, fail=True)
    run("auditor", "case", *day, cfg={**opening, "finding": "伪造"}, fail=True)
    first = run("auditor", "case", *day, cfg=opening)
    assert run("auditor", "case", *day, cfg=opening)["重复"]
    assert run("maker", "cases", "--as-of", "2026-10-02")["逾期数"] == 1
    state = first
    evidence = tmp_path / "proof.txt"
    evidence.write_bytes(b"evidence")
    for i, (actor, op) in enumerate(
        [
            ("maker", "submit"),
            ("reviewer", "return"),
            ("maker", "submit"),
            ("reviewer", "verify"),
            ("auditor", "close"),
        ]
    ):
        event = {
            "action": op,
            "case": first["工单"],
            "request_id": f"step{i}",
            "expected_seq": state["序号"],
            "note": "人工核验",
        }
        proof = ["--evidence", str(evidence)] if op == "submit" else []
        if op == "submit":
            run("maker", "case", *day, cfg=event, fail=True)
        wrong = "auditor" if actor != "auditor" else "maker"
        run(wrong, "case", *day, *proof, cfg=event, fail=True)
        state = run(actor, "case", *day, *proof, cfg=event)
        run(actor, "case", *day, *proof, cfg={**event, "request_id": f"late{i}"}, fail=True)
    result = run("auditor", "cases", "--as-of", "2026-10-02")
    history = result["工单"][0]["历史"]
    assert len(history) == 6 and state["状态"] == "closed" and not result["逾期数"]
    assert len(history[1]["proof_sha256"]) == 64 and first["责任人"] == "制单"
    with open_payroll(ledger.db, "甲", ledger.keys / "maker.key") as desk:
        desk.db.execute("DELETE FROM finance_book_archives WHERE seq=?", (seq,))
    with pytest.raises(ValueError, match="档案"):
        check(ledger.db)


def test_model_lifecycle(ledger: Runner) -> None:
    run = ledger.run
    args = ("--as-of", DAY)
    params = {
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
    samples = {"samples": [{"id": "x", "values": [12345]}]}
    run("maker", "model-train", *args, cfg=params, fail=True)
    run("auditor", "model-score", *args, cfg=samples, fail=True)
    models = []
    for v in (1, 2):
        if v == 2:
            params.update(version=2, feedback=[{"id": "t3", "label": True}])
        trained = run("reviewer", "model-train", *args, cfg=params)
        models.append({"version": v, "digest": trained["模型摘要"]})
        run("reviewer", "model-activate", *args, cfg={"version": v, "digest": "bad"}, fail=True)
        run("reviewer", "model-activate", *args, cfg=models[-1])
        assert run("auditor", "model-score", *args, cfg=samples)["version"] == v
    run("reviewer", "model-train", *args, cfg=params, fail=True)
    run("auditor", "model-activate", *args, cfg=models[0], fail=True)
    run("reviewer", "model-activate", *args, cfg=models[0])
    assert run("auditor", "model-score", *args, cfg=samples)["version"] == 1
    assert check(ledger.db)["完整性"] == "通过"


def test_bank_approval_and_roll_forward(ledger: Runner) -> None:
    ledger.cost()
    run = ledger.run
    args = ("--start", "2026-08", "--end", "2026-09")
    cfg: Data = {
        "account": "银行存款",
        "opening": 0,
        "closing": -1102,
        "transactions": [
            {"id": "B1", "day": "2026-08-01", "amount": -1001},
            {"id": "B2", "day": "2026-08-03", "amount": -101},
        ],
        "matches": [
            {"transaction": "B1", "voucher": 1, "line": 2},
            {"transaction": "B2", "voucher": 3, "line": 2},
        ],
    }
    before = run("reviewer", "bank-register", *args, cfg=cfg)
    approve = (*args, "--digest", before["摘要"])
    run("reviewer", "bank-save", *approve, cfg=cfg, fail=True)
    assert run("maker", "bank-register", *args, cfg=cfg)["摘要"] == before["摘要"]
    run("maker", "bank-save", *approve, cfg=cfg, fail=True)
    assert not run("reviewer", "bank-save", *approve, cfg=cfg)["重复确认"]
    assert run("reviewer", "bank-save", *approve, cfg=cfg)["重复确认"]
    assert not before["结果"]["summary"]["cleared"]
    from warden_agent.finance.journal_service import Journal
    from warden_agent.finance.tables import CsvUpload

    with (
        open_payroll(ledger.db, "甲", ledger.keys / "maker.key") as desk,
        pytest.raises(ValueError, match="已完成银行对账"),
    ):
        Journal(desk).import_journal(
            CsvUpload(
                "日期,凭证号,科目,类别,借方,贷方\n2026-09-29,X,银行存款,资产,1,\n2026-09-29,X,销售,收入,,1\n".encode()
            )
        )
    args = ("--start", "2026-10", "--end", "2026-10")
    cfg = {
        "account": "银行存款",
        "opening": -1102,
        "closing": -202,
        "transactions": [{"id": "B1", "day": "2026-10-01", "amount": 900}],
        "matches": [{"transaction": "B1", "voucher": 7, "line": 1}],
        "carry": before["结果"]["carry"],
    }
    run("maker", "bank-register", *args, cfg=cfg, fail=True)
    cfg["transactions"][0]["id"] = cfg["matches"][0]["transaction"] = "B3"
    cleared = run("maker", "bank-register", *args, cfg=cfg)
    assert cleared["结果"]["summary"]["cleared"]
    run("reviewer", "bank-save", *args, "--digest", cleared["摘要"], cfg=cfg)
    assert check(ledger.db)["完整性"] == "通过"


def test_attachment_link_and_duplicate(ledger: Runner, tmp_path: Path) -> None:
    ledger.cost()
    proof = tmp_path / "proof.txt"
    proof.write_bytes(b"evidence")
    args = ("maker", "attachments", "--as-of", DAY, "--file", str(proof))
    cfg = {"attachments": [{"id": "att", "voucher": 1, "number": "COST-P"}]}
    saved = ledger.run(*args, cfg=cfg)
    assert saved["结果"]["total_size"] == 8 and "evidence" not in json.dumps(saved)
    assert ledger.run(*args, cfg=cfg) == saved
    cfg["attachments"][0]["id"] = "duplicate"
    ledger.run(*args, cfg=cfg, fail=True)
    assert check(ledger.db)["完整性"] == "通过"


def test_layout_from_book(ledger: Runner) -> None:
    from warden_agent.finance.journal_service import Journal
    from warden_agent.finance.tables import CsvUpload

    with open_payroll(ledger.db, "甲", ledger.keys / "maker.key") as desk:
        Journal(desk).import_journal(
            CsvUpload(
                "日期,凭证号,科目,类别,借方,贷方\n2026-09-01,J1,银行存款,资产,12,\n2026-09-01,J1,销售,收入,,12\n".encode()
            )
        )
    cfg = {
        "settings": {"classifications": {"2026-09/J1": "经营"}},
        "layout": {
            "rows": [
                {"name": "货币资金", "accounts": ["银行存款"]},
                {"name": "营业收入", "accounts": ["销售"]},
            ],
            "cash_rows": [
                {"name": "销售收款", "activity": "经营", "direction": "流入", "accounts": ["销售"]}
            ],
        },
    }
    data = ledger.run("auditor", "layout", "--start", "2026-09", "--end", "2026-09", cfg=cfg)
    assert data["利润表"]["净利润"] == data["现金流量表"]["明细"][0]["本期"] == 1200


def test_close_requires_due_depreciation(ledger: Runner) -> None:
    from warden_agent.finance.journal_service import Journal

    cfg = json.loads((EX / "books_asset.json").read_text(encoding="utf8"))
    with open_payroll(ledger.db, "甲", ledger.keys / "maker.key") as desk:
        for day in ("2026-09-26", DAY):
            svc = BooksService(desk)
            digest = svc.transact("asset", cfg, day, "preview")["摘要"]
            svc.transact("asset", cfg, day, "confirm", expected=digest)
            if day != DAY:
                with pytest.raises(ValueError, match="折旧"):
                    Journal(desk).period("2026-09", "request_close")
        Journal(desk).period("2026-09", "request_close")


def test_no_post_after_material_change(ledger: Runner) -> None:
    with open_payroll(ledger.db, "甲", ledger.keys / "maker.key") as desk:
        service = BooksService(desk)
        config = example("cost")
        sha = service.transact("cost", config, DAY, "preview")["摘要"]
        config["events"][0]["amount"] += 1
        with pytest.raises(ValueError, match="预览"):
            service.transact("cost", config, DAY, "confirm", expected=sha)
    assert not check(ledger.db)["凭证数"]
