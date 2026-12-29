"""通过工作台的受权业务入口操作真实临时账套，不使用 HTTP 或真实凭据。"""

import base64
import json
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook

from warden_agent.finance.book_archive import archives
from warden_agent.finance.console_demo import BOOK, DAY, seed
from warden_agent.finance.console_service import execute, parse
from warden_agent.finance.health import check
from warden_agent.finance.journal_controls import journal_audit
from warden_agent.finance.journal_store import _hash
from warden_agent.finance.workflow import init_book, open_payroll

type Data = dict[str, Any]
MAKER = "maker"
REVIEW = "reviewer"
AUDIT = "auditor"


class Console:
    def __init__(self, root: Path, *, demo: bool):
        self.db = root / "demo.db"
        self.keys = root / "keys"
        self.demo = demo
        if demo:
            seed(root)
        else:
            init_book(self.db, BOOK, self.keys, "制单甲", "复核乙", "审计丙")

    def run(self, role: str, op: str, **body: Any) -> Data:
        data = {"start": "2026-04", "end": "2026-09", **body}
        with open_payroll(self.db, BOOK, self.keys / f"{role}.key") as desk:
            result = execute(desk, op, data, demo=self.demo)
            assert json.loads(json.dumps(result, allow_nan=False)) == result
            return result

    def example(self, kind: str) -> Data:
        return self.run(MAKER, "examples", kind=kind)


@pytest.fixture
def demo(tmp_path: Path) -> Console:
    return Console(tmp_path, demo=True)


@pytest.fixture
def desk(tmp_path: Path) -> Console:
    return Console(tmp_path, demo=False)


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _sheet(fmt: str, title: str, lines: list[list[str]]) -> str:
    if fmt == "csv":
        return _encode(("\n".join(",".join(cells) for cells in lines) + "\n").encode())
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = title
    for row in lines:
        sheet.append(row)
    raw = BytesIO()
    book.save(raw)
    book.close()
    return _encode(raw.getvalue())


def _voucher(fmt: str = "csv", amount: str = "100.01") -> Data:
    content = _sheet(
        fmt,
        "凭证表",
        [
            ["日期", "凭证号", "科目", "类别", "借方", "贷方"],
            ["2026-09-18", "追加1", "银行存款", "资产", amount, ""],
            ["2026-09-18", "追加1", "利息收入", "收入", "", amount],
        ],
    )
    return {"format": fmt, "file": content}


def test_parse_denies_ambiguous_payloads() -> None:
    assert parse(b'\xef\xbb\xbf{"x":1}') == {"x": 1}
    for invalid in [b"[]", b'{"x":{"a":1,"a":2}}', b'{"x":1.1}', b'{"x":NaN}']:
        with pytest.raises(ValueError):
            parse(invalid)


def test_permissions_and_range_precede_business_actions(desk: Console) -> None:
    for role, actions in [
        (MAKER, ["smart-audit", "close", "model-activate", "publish", "approve", "bank-save"]),
        (REVIEW, ["journal-import", "withdraw", "propose", "schedule-audit", "organization"]),
        (AUDIT, ["confirm", "stock-save", "template", "pending", "model-train", "salary"]),
    ]:
        for op in actions:
            with pytest.raises(PermissionError):
                desk.run(role, op)
    invalid: list[dict[str, Any]] = [
        {"day": "2026-02-29"},
        {"start": "2026-10"},
        {"start": "2016-09"},
        {"config": []},
    ]
    for bad in invalid:
        with pytest.raises(ValueError):
            desk.run(MAKER, "cases", **bad)
    for text in ["确认入账", "帮我转账", "查2026年1月2026年2月2026年3月的工单", "其他问题"]:
        with pytest.raises(ValueError):
            desk.run(MAKER, "ask", query=text)
    with pytest.raises(PermissionError):
        desk.run(AUDIT, "ask", query="查2026年9月工资")
    with pytest.raises(ValueError):
        desk.example("missing")
    with open_payroll(desk.db, BOOK, desk.keys / "maker.key") as session:
        assert not journal_audit(session.db, BOOK)


def test_read_only_queries_reports_and_audit_trail(demo: Console) -> None:
    report = demo.run(AUDIT, "ask", query="查2026年4月至2026年9月利润表")
    assert report["action"] == "statements" and report["day"] == DAY
    assert report["result"]["利润表"]["净利润"] == 87655566
    assert report["result"]["汇总"]["全部通过"]
    assert "资产明细" not in report["result"]["台账核对"]
    assert demo.run(MAKER, "ask", query="2026年9月工单")["result"]["工单"][0]["状态"] == "open"
    budget = demo.run(REVIEW, "ask", query="查2026年9月预算")["result"]
    assert budget["汇总"]["执行"] == 7260334
    projection = demo.run(REVIEW, "ask", query="现金流预测")["result"]
    assert len(projection["情景"]) == 4 and projection["期初现金"] == 88459798
    assert demo.run(AUDIT, "outlook")["预测月度"][0]["月份"] == "2026-10"
    assert demo.run(REVIEW, "operations")["database"]["integrity"] == "通过"
    assert demo.run(AUDIT, "monitor")["policies"]
    with open_payroll(demo.db, BOOK, demo.keys / "auditor.key") as session:
        records = journal_audit(session.db, BOOK)
        assert records[-1]["action"] == "report" and records[-1]["evidence"]
        assert records[-1]["actor"] == session.actor


def test_subbooks_and_new_accounts_payable_settlement(demo: Console) -> None:
    def read(kind: str) -> Data:
        return demo.run(MAKER, "subbook", kind=kind)

    assert read("asset")["summary"]["net"] == 110000
    assert read("cost")["summary"]["balanced"] and read("policy")["policy"] == demo.example(
        "policy"
    )
    assert read("budget")["config"]["events"]
    assert read("organization") == {"summary": {}}
    assert demo.run(MAKER, "subbook", kind="trade", end="2026-08") == {"summary": {}}
    with pytest.raises(ValueError):
        read("salary")
    before = read("trade")
    assert before["summary"]["AP"]["outstanding"] == 15000
    cfg = before["config"]
    cfg["payments"].append(
        {
            "id": "P3",
            "party": "S1",
            "day": DAY,
            "amount": 15000,
            "allocations": [{"invoice": "I2", "amount": 15000}],
        }
    )
    body = {"kind": "trade", "config": cfg}
    preview = demo.run(MAKER, "preview", **body)
    assert preview["预计新增"] == 1
    with pytest.raises(ValueError):
        demo.run(MAKER, "confirm", **body, digest="0" * 64)
    result = demo.run(MAKER, "confirm", **body, digest=preview["摘要"])
    assert result["新增凭证数"] == 1
    assert demo.run(MAKER, "confirm", **body, digest=preview["摘要"])["重复确认"]
    assert read("trade")["summary"]["AP"]["outstanding"] == 0
    assert demo.run(REVIEW, "statements")["台账核对"]["核对状态"] == "一致"
    # 新凭证会使此前的预算送审快照过期。
    pending = demo.run(MAKER, "pending")["rows"][0]
    with pytest.raises(ValueError):
        demo.run(REVIEW, "inspect", **pending)


def test_revoke_approved_proposal_and_resubmit_needs_fresh_review(desk: Console) -> None:
    config = {
        "events": [
            {
                "type": "set",
                "id": "S",
                "day": DAY,
                "department": "制造部",
                "account": "差旅费",
                "period": "2026-09",
                "amount_fen": 50000,
            }
        ]
    }
    body = {"kind": "budget", "config": config}
    digest = desk.run(MAKER, "preview", **body)["摘要"]
    proposal = desk.run(MAKER, "propose", **body, digest=digest)
    assert desk.run(MAKER, "propose", **body, digest=digest)["重复"]
    pending = {"seq": proposal["送审序号"], "digest": digest}
    assert desk.run(REVIEW, "inspect", **pending)["摘要"] == digest
    assert desk.run(REVIEW, "approve", **pending)["复核通过"]
    assert desk.run(MAKER, "withdraw", **pending)["撤回序号"]
    assert not desk.run(MAKER, "pending")["rows"]
    for op in ("withdraw", "finish"):
        with pytest.raises(ValueError):
            desk.run(MAKER, op, **pending)
    with pytest.raises((PermissionError, ValueError)):
        desk.run(MAKER, "confirm", **body, digest=digest)
    current = desk.run(MAKER, "preview", **body)["摘要"]
    second = desk.run(MAKER, "propose", **body, digest=current)
    assert second["送审序号"] != pending["seq"]
    row = desk.run(REVIEW, "pending")["rows"][0]
    assert not row["reviewed"]
    with pytest.raises((PermissionError, ValueError)):
        desk.run(MAKER, "finish", **row)
    assert desk.run(REVIEW, "approve", **row)["复核通过"]
    assert desk.run(MAKER, "finish", **row)["档案序号"]
    assert desk.run(MAKER, "finish", **row)["重复确认"]
    assert not desk.run(MAKER, "pending")["rows"]
    with pytest.raises(ValueError):
        desk.run(MAKER, "withdraw", **row)


def test_stock_preview_append_conflict_and_duplicate(desk: Console) -> None:
    assert desk.run(AUDIT, "stock")["inventory"] == []
    cfg = desk.example("stock")
    with pytest.raises(ValueError):
        desk.run(MAKER, "stock-save", config=cfg, digest="a" * 64)
    first = desk.run(MAKER, "stock-preview", config=cfg)
    body = {"config": cfg, "digest": first["摘要"]}
    assert desk.run(MAKER, "stock-save", **body)["新增凭证数"] == 0
    assert desk.run(MAKER, "stock-save", **body)["重复"]
    assert desk.run(REVIEW, "stock") == {**first["结果"], "config": cfg}
    with pytest.raises(ValueError):
        desk.run(MAKER, "stock-save", config=cfg, digest="b" * 64)
    cfg["events"][0]["amount"] += 1
    with pytest.raises(ValueError):
        desk.run(MAKER, "stock-preview", config=cfg)
    cfg = desk.example("stock")
    cfg["events"].append({**cfg["events"][0], "id": "NEW", "day": "2026-10-01"})
    with pytest.raises(ValueError):
        desk.run(MAKER, "stock-preview", config=cfg)
    next_preview = desk.run(MAKER, "stock-preview", config=cfg, end="2026-10")
    desk.run(MAKER, "stock-save", config=cfg, end="2026-10", digest=next_preview["摘要"])
    assert desk.run(MAKER, "stock")["summary"]["inventory"] == 1206
    assert desk.run(MAKER, "stock", end="2026-10")["summary"]["inventory"] == 2207
    assert check(desk.db)["凭证数"] == 0


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_journal_import_after_preview_tamper_detection_and_lock(desk: Console, fmt: str) -> None:
    upload = _voucher(fmt)
    digest = desk.run(MAKER, "journal-preview", **upload)["摘要"]
    assert check(desk.db)["凭证数"] == 0
    with pytest.raises(ValueError):
        desk.run(MAKER, "journal-import", **_voucher(fmt, "100.02"), digest=digest)
    posted = desk.run(MAKER, "journal-import", **upload, digest=digest)
    assert posted["新增凭证数"] == 1
    with pytest.raises(ValueError):
        desk.run(MAKER, "journal-import", **upload, digest=digest)
    refreshed = desk.run(MAKER, "journal-preview", **upload)
    assert refreshed["借方合计"] == 10001
    assert desk.run(MAKER, "journal-import", **upload, digest=refreshed["摘要"])["新增凭证数"] == 0
    assert check(desk.db)["凭证数"] == 1
    accounts = [
        {"code": "1002", "name": "银行存款", "kind": "资产"},
        {"code": "6011", "name": "利息收入", "kind": "收入"},
    ]
    assert (
        desk.run(MAKER, "dimensions", config={"accounts": accounts})["台账核对"]["核对状态"]
        == "无已启用台账"
    )
    closing = desk.run(MAKER, "request_close")["凭证集摘要"]
    with pytest.raises(ValueError):
        desk.run(REVIEW, "close", digest="a" * 64)
    desk.run(REVIEW, "close", digest=closing)
    with pytest.raises(ValueError, match="锁定"):
        desk.run(MAKER, "journal-preview", **upload)


def test_bank_register_payment_match_and_freeze(desk: Console) -> None:
    upload = _voucher()
    digest = desk.run(MAKER, "journal-preview", **upload)["摘要"]
    posted = desk.run(MAKER, "journal-import", **upload, digest=digest)
    key = posted["凭证编号"][0]
    cfg = desk.example("bank")
    cfg.update(
        closing=10001,
        transactions=[{"id": "T1", "amount": 10001, "day": "2026-09-18"}],
        matches=[{"transaction": "T1", "voucher": key, "line": 1}],
    )
    view = desk.run(MAKER, "bank-register", config=cfg)
    assert view["结果"]["summary"]["cleared"]
    with pytest.raises(ValueError):
        desk.run(REVIEW, "bank-save", config=cfg, digest="f" * 64)
    body = {"config": cfg, "digest": view["摘要"]}
    assert not desk.run(REVIEW, "bank-save", **body)["重复确认"]
    assert desk.run(REVIEW, "bank-save", **body)["重复确认"]
    with pytest.raises(ValueError):
        desk.run(MAKER, "bank-register", config=cfg)
    assert check(desk.db)["凭证数"] == 1


@pytest.mark.parametrize("fmt", ["csv", "xlsx"])
def test_template_validation_and_organization_history(desk: Console, fmt: str) -> None:
    cfg = desk.example("template")
    if fmt == "xlsx":
        cfg["sheet"] = "银行流水"
    header = ["交易日", "发生额", "编号"]

    def inspect(amount: str) -> Data:
        content = _sheet(fmt, "银行流水", [header, [DAY, amount, "T1"]])
        return desk.run(MAKER, "template", config=cfg, format=fmt, file=content)

    invalid = inspect("错")
    assert not invalid["已归档"] and invalid["结果"]["errors"]
    valid = inspect("112.00")
    assert valid["已归档"] and valid["结果"]["ok"] and "normalized_csv" not in valid["结果"]
    org = desk.example("organization")
    saved = desk.run(MAKER, "organization", config=org)
    assert saved["已归档"] and desk.run(MAKER, "organization", config=org) == saved
    data = desk.run(REVIEW, "subbook", kind="organization")
    assert data["summary"]["people"] == 1 and "people" not in data and "salaries" not in data
    org["departments"][0]["name"] = "新部门"
    with pytest.raises(ValueError):
        desk.run(MAKER, "organization", config=org)
    org["version"] = 2
    assert desk.run(MAKER, "organization", config=org)["档案序号"] > saved["档案序号"]
    assert check(desk.db)["凭证数"] == 0


def test_rejected_files_preserve_existing_book(desk: Console) -> None:
    for data in ["", None, "无效", "!?%=", _encode(b"x" * (8 * 1024 * 1024 + 1))]:
        with pytest.raises(ValueError):
            desk.run(MAKER, "journal-preview", file=data, format="csv")
    with pytest.raises(ValueError):
        desk.run(MAKER, "journal-preview", file=_encode(b"binary"), format="exe")
    with pytest.raises(ValueError):
        desk.run(
            MAKER,
            "template",
            config=desk.example("template"),
            format="txt",
            file=_encode("交易日,发生额,编号\n2026-09-30,1,T1\n".encode()),
        )
    assert check(desk.db)["凭证数"] == 0


def test_policy_version_and_salary_rule_simulation(desk: Console) -> None:
    cfg = desk.example("policy")
    event = desk.example("event")
    checked = desk.run(MAKER, "rule-test", config=cfg, event=event)
    assert checked["action"] == "review" and checked["matches"][0]["id"] == "salary_overpaid"
    saved = desk.run(REVIEW, "publish", config=cfg)
    assert saved["规则摘要"] == _hash(cfg)
    policy = desk.run(MAKER, "subbook", kind="policy")["policy"]
    assert desk.run(MAKER, "rule-test", config=policy, event=event) == checked
    with pytest.raises(ValueError):
        desk.run(REVIEW, "publish", config=cfg)
    cfg["versions"].append({**cfg["versions"][0], "version": 2, "effective": "2026-10-01"})
    desk.run(REVIEW, "publish", config=cfg, end="2026-10")
    assert len(desk.run(MAKER, "subbook", kind="policy")["policy"]["versions"]) == 1
    assert desk.run(MAKER, "rule-test", config=cfg, event=event, end="2026-10")["version"] == 2


def test_model_training_activation_drift_and_date_scope(desk: Console) -> None:
    train = desk.example("model-train")
    score = desk.example("model-score")
    saved = desk.run(REVIEW, "model-train", config=train)
    assert not saved["已激活"] and saved["评估"]["count"] == 2
    with pytest.raises(ValueError):
        desk.run(REVIEW, "model-train", config=train)
    with pytest.raises(ValueError):
        desk.run(AUDIT, "model-score", config=score)
    with pytest.raises(ValueError):
        desk.run(REVIEW, "model-activate", config={"version": 1, "digest": "0" * 64})
    activation = {"version": 1, "digest": saved["模型摘要"]}
    assert desk.run(REVIEW, "model-activate", config=activation)["已激活"]
    with pytest.raises(ValueError):
        desk.run(AUDIT, "model-score", config=score, end="2026-08")
    scored = desk.run(AUDIT, "model-score", config=score)
    assert scored["model_digest"] == saved["模型摘要"] and scored["rows"][0]["id"] == "s1"
    assert desk.run(REVIEW, "model-score", config=score) == scored
    drift = desk.run(AUDIT, "drift", config=desk.example("drift"))
    assert drift["漂移"] and [r["漂移"] for r in drift["特征明细"]] == [False, True]


def test_scheduled_audit_existing_findings_and_snapshot(demo: Console) -> None:
    cfg = demo.example("audit")
    scan = demo.run(REVIEW, "smart-audit", config=cfg)
    seq = scan["档案序号"]
    snap = demo.run(AUDIT, "audit-show", seq=seq)
    assert snap["凭证未变化"] and snap["结果"] == scan["结果"]
    options = {"context": cfg, "limit": 1, "due_days": 2}
    first = demo.run(AUDIT, "schedule-audit", config=options)
    assert first["档案序号"] == seq and first["新增工单数"] == 1
    assert first["新增工单"][0]["线索类型"] != "DUPLICATE_INVOICE"
    again = demo.run(AUDIT, "schedule-audit", config=options)
    assert again["重复"] and not again["新增工单数"]
    assert len(demo.run(AUDIT, "cases")["工单"]) == 2
    upload = _voucher()
    digest = demo.run(MAKER, "journal-preview", **upload)["摘要"]
    demo.run(MAKER, "journal-import", **upload, digest=digest)
    assert not demo.run(AUDIT, "audit-show", seq=seq)["凭证未变化"]


def test_case_return_resubmit_verify_original_and_close(demo: Console) -> None:
    row = demo.run(MAKER, "cases")["工单"][0]
    case = row["工单"]
    config: Data = {
        "case": case,
        "action": "submit",
        "request_id": "submit1",
        "expected_seq": row["序号"],
        "note": "模拟整改凭据",
    }
    original = _encode(b"private-proof-one")
    with pytest.raises(ValueError):
        demo.run(MAKER, "case", config=config)
    with pytest.raises(PermissionError):
        demo.run(REVIEW, "case", config=config, file=original)
    sent = demo.run(MAKER, "case", config=config, file=original)
    assert sent["状态"] == "submitted"
    assert demo.run(MAKER, "case", config=config, file=original)["重复"]
    corrected = _encode(b"private-proof-two")
    with pytest.raises(ValueError):
        demo.run(MAKER, "case", config=config, file=corrected)
    assert demo.run(REVIEW, "case-verify", case=case, file=original)["一致"]
    assert not demo.run(AUDIT, "case-verify", case=case, file=corrected)["一致"]
    config.update(action="return", request_id="return1", expected_seq=sent["序号"])
    returned = demo.run(REVIEW, "case", config=config)
    assert returned["状态"] == "returned"
    config.update(action="submit", request_id="submit2", expected_seq=returned["序号"])
    second = demo.run(MAKER, "case", config=config, file=corrected)
    config.update(action="verify", request_id="verify1")
    with pytest.raises(ValueError):
        demo.run(REVIEW, "case", config=config)
    config["expected_seq"] = second["序号"]
    verified = demo.run(REVIEW, "case", config=config)
    config.update(action="close", request_id="close1", expected_seq=verified["序号"])
    assert demo.run(AUDIT, "case", config=config)["状态"] == "closed"
    assert demo.run(AUDIT, "case-verify", case=case, file=corrected)["一致"]
    with open_payroll(demo.db, BOOK, demo.keys / "auditor.key") as session:
        stored = json.dumps(archives(session.db, BOOK))
        assert original not in stored and corrected not in stored
