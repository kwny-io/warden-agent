"""工资后台。调用者提供已认证的 Payroll 和账套事务，负责提交、回滚及请求审计。

区间查询只读，每月仅取最新修订。员工行和批次列表各自最多返回 500 条，
count 和金额仍覆盖所有匹配记录。查看历史修订须指定批次，沿用工资审计流程。
"""

from typing import Any

from warden_agent.finance import journal_store as store
from warden_agent.finance.batches import _check_month, get_batch
from warden_agent.finance.book_archive import archives
from warden_agent.finance.controls import audit_log, authorize, status_for
from warden_agent.finance.ha_dispatch import CSV_SIZE_ERROR, MAX_CSV, _write_csv
from warden_agent.finance.journal_controls import authorize_journal
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.organization import validate_org
from warden_agent.finance.payroll_posting import replay_payroll
from warden_agent.finance.tables import CsvUpload, Row, money
from warden_agent.finance.workflow import Payroll

type Data = dict[str, Any]
_LIMIT = 500
_FIELDS = {
    "view": {"batch"},
    "replay": {"batch"},
    "approve": {"batch"},
    "reconcile": {"batch", "csv"},
    "post-payroll": {"batch", "date"},
}


def _permit(desk: Payroll, action: str) -> None:
    authorize(desk.role, "view")
    if action == "post-payroll":
        authorize_journal(desk.role, "post")
    else:
        authorize(desk.role, action)
    if not desk.db.execute(
        "SELECT 1 FROM payroll_access WHERE book=? AND actor=? AND role=?",
        (desk.book, desk.actor, desk.role),
    ).fetchone():
        raise PermissionError("当前账套工资岗位授权已失效")


def _index(desk: Payroll) -> dict[str, int]:
    # 摘要同时绑定账套、月份和修订号，不能删掉最新批次来恢复旧审批。
    log = audit_log(desk.db, desk.book)
    submitted = {e["batch_id"]: e for e in log if e["action"] == "submit"}
    months: dict[str, int] = {}
    for key, month, revision, digest in desk.db.execute(
        "SELECT id,month,revision,digest FROM finance_batches WHERE book=? "
        "ORDER BY month DESC,revision DESC",
        (desk.book,),
    ):
        ref = {"id": key, "book": desk.book, "month": month, "revision": revision, "digest": digest}
        event = submitted.pop(key, None)
        if not event or event["digest"] != digest or event["evidence"] != desk._binding(ref):
            raise ValueError("工资批次与提交记录不一致")
        months.setdefault(month, key)
    if submitted:
        raise ValueError("工资批次清单不完整")
    rules = [
        store._hash({"规则版本": v, "生效月": month, "单人净薪上限": money(limit)})
        for v, month, limit in desk.db.execute(
            "SELECT version,effective,limit_cents FROM finance_pay_rules "
            "WHERE book=? ORDER BY version",
            (desk.book,),
        )
    ]
    if rules != [e["digest"] for e in log if e["action"] == "rule"]:
        raise ValueError("工资规则与审批日志不一致")
    return months


def _people(desk: Payroll) -> list[tuple[str, dict[str, Data]]]:
    # 只从本账套已核验的组织版本中提取姓名，工资原表没有姓名字段。
    people: list[tuple[str, dict[str, Data]]] = []
    for item in archives(desk.db, desk.book).values():
        if item["kind"] != "organization":
            continue
        config = item.get("config", {})
        store._date(item.get("as_of", ""))
        if store._hash(validate_org(config, desk.book)) != store._hash(item.get("result")):
            raise ValueError("组织档案校验失败")
        people.append((item["as_of"][:7], {p["id"]: p for p in config["people"]}))
    return people


def _display(text: str) -> str:
    # 工号或姓名字段有时误填证件、电话或银行卡号，不向浏览器返回完整长号码。
    if len(text) > 128 or sum(ch.isdecimal() for ch in text) >= 10:
        return "***" + text[-4:]
    return text


def _posted(desk: Payroll, key: int) -> bool:
    prefix = f"payroll:{key}:"
    months = desk.db.execute(
        "SELECT DISTINCT month FROM finance_vouchers WHERE book=? "
        "AND (source GLOB ? OR number IN (?,?)) ORDER BY month",
        (desk.book, prefix + "*", f"PAY-{key}-1", f"PAY-{key}-2"),
    ).fetchall()
    if not months:
        return False
    journal = Journal(desk)
    history = {
        m: [v for v in journal._checked(m)[0] if v["source"].startswith(prefix)] for (m,) in months
    }
    journal.verify_salaries(history, required=key)
    return True


def _status(desk: Payroll, batch: Data) -> tuple[str, int]:
    key = batch["id"]
    checks = desk._checks(batch)
    state = status_for(desk.db, desk.book, key, batch["digest"])
    issues = len(batch["payload"]["工资试算"]["待复核"])
    if checks:
        issues += len(checks[-1]["待复核"])
    if not batch["current"]:
        return "已被修订", issues
    if not desk._effective(batch):
        return "规则已失效", issues
    if issues:
        return ("对账待复核" if checks else "工资待复核"), issues
    if checks:
        desk.verified_payment(key)
        return ("已入账" if _posted(desk, key) else "对账通过"), 0
    if state not in ("submitted", "approved"):
        raise ValueError("工资批次缺少提交记录")
    return ("已审批" if state == "approved" else "待审批"), 0


def _report(batch: Data) -> Data:
    try:
        return replay_payroll(batch["payload"], batch["month"])
    except (ValueError, TypeError, KeyError, IndexError, OverflowError):
        raise ValueError("历史工资试算重放校验失败") from None


def _empty() -> Data:
    return {"rows": [], "count": 0, "gross": 0, "net": 0, "tax": 0, "batches": []}


def _append(
    out: Data,
    batch: Data,
    report: Data,
    status: str,
    query: str,
    versions: list[tuple[str, dict[str, Data]]],
) -> None:
    month, key = batch["month"], batch["id"]
    people = next((data for m, data in reversed(versions) if m <= month), {})
    count = net_total = 0
    for source, detail in zip(batch["payload"]["来源行"], report["工资明细"], strict=True):
        code = source["employee"]
        name = ""
        person = people.get(code)
        if person and person["start"][:7] <= month <= (person.get("end") or "9999-12")[:7]:
            name = _display(person["name"])
        employee = _display(code)
        if query and query not in employee.casefold() and query not in name.casefold():
            continue
        row = Row(0, detail)
        gross = row.amount("应发")
        net = row.amount("试算实发", signed=True)
        tax = source["tax"]
        count += 1
        net_total += net
        out["gross"] += gross
        out["tax"] += tax
        if len(out["rows"]) < _LIMIT:
            out["rows"].append(
                {
                    "month": month,
                    "employee": employee,
                    "name": name,
                    "gross": gross,
                    "net": net,
                    "tax": tax,
                    "batch": key,
                    "status": status,
                }
            )
    out["count"] += count
    out["net"] += net_total
    if count and len(out["batches"]) < _LIMIT:
        out["batches"].append(
            {"batch": key, "month": month, "status": status, "count": count, "net": net_total}
        )


def salary(desk: Payroll, start: str, end: str, query: str = "") -> dict[str, Any]:
    """按所属年月闭区间、可见姓名或工号子串查询，按月倒序并保留批次内原顺序。"""
    _permit(desk, "view")
    _check_month(start)
    _check_month(end)
    if start > end:
        raise ValueError("工资查询起始月份不得晚于截止月份")
    if not isinstance(query, str) or len(query) > 128 or (query and not query.isprintable()):
        raise ValueError("姓名或工号查询须为不超过 128 字符的文本")
    needle = query.strip().casefold()
    out = _empty()
    months = _index(desk)
    people = _people(desk)
    for month, key in months.items():
        if start <= month <= end:
            batch = get_batch(desk.db, desk.book, key)
            report = _report(batch)
            status, _ = _status(desk, batch)
            _append(out, batch, report, status, needle, people)
    return out


def _upload(stream: CsvUpload, value: Any) -> None:
    if not isinstance(value, str) or not value or len(value) > 4 * ((MAX_CSV + 2) // 3):
        raise ValueError(CSV_SIZE_ERROR)
    if "," not in value:
        if not value.isascii() or len(value) % 4:
            raise ValueError("银行回单须为 CSV 文本或有效的 Base64")
        _write_csv(stream, value)
        if stream.tell() > MAX_CSV:
            raise ValueError(CSV_SIZE_ERROR)
        return
    if len(value) > MAX_CSV:
        raise ValueError(CSV_SIZE_ERROR)
    try:
        data = value.encode("utf-8")
    except UnicodeError:
        raise ValueError("回单须为 UTF-8 文本") from None
    if len(data) > MAX_CSV:
        raise ValueError(CSV_SIZE_ERROR)
    stream.write(data)


def salary_action(desk: Payroll, op: str, body: dict[str, Any]) -> dict[str, Any]:
    """只接受批次、回单内容或记账日期。所有操作均使用原工作流，禁止导出及付款。"""
    if op == "post":
        op = "post-payroll"
    if not isinstance(op, str) or op not in _FIELDS:
        raise ValueError("不支持的工资操作")
    _permit(desk, op)
    if isinstance(body, dict):
        if op == "reconcile" and body.keys() == {"batch", "file"}:
            body = {"batch": body["batch"], "csv": body["file"]}
        elif op == "post-payroll" and body.keys() == {"batch", "day"}:
            body = {"batch": body["batch"], "date": body["day"]}
    if not isinstance(body, dict) or body.keys() != _FIELDS[op]:
        raise ValueError("工资操作字段缺失或多余")
    if not desk.db.in_transaction:
        raise ValueError("工资操作需要账套事务")
    key = body["batch"]
    batch = get_batch(desk.db, desk.book, key)
    _index(desk)
    report = _report(batch)
    result: Data = {"batch": key, "month": batch["month"]}
    if op == "reconcile":
        with CsvUpload() as receipts:
            _upload(receipts, body["csv"])
            desk.process(op, key, receipts=receipts)
    elif op == "post-payroll":
        store._date(body["date"])
        posted = Journal(desk).post_payroll(key, body["date"])
        result["posted"] = posted["新增凭证数"]
    else:
        desk.process(op, key)
    status, issues = _status(desk, batch)
    result.update(status=status, issues=issues)
    if op in ("view", "replay"):
        details = _empty()
        _append(details, batch, report, status, "", _people(desk))
        result.update(details)
    return result
