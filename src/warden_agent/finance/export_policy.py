"""工资导出防重和补交资格。检查与后续操作共用调用方的 BEGIN IMMEDIATE。"""

from __future__ import annotations

from sqlite3 import Connection
from typing import TYPE_CHECKING, Any

from warden_agent.finance import delivery
from warden_agent.finance.batches import _check_book, get_batch
from warden_agent.finance.controls import audit_log, authorize, status_for
from warden_agent.finance.tables import money

if TYPE_CHECKING:
    from warden_agent.finance.workflow import Payroll

type Task = dict[str, Any]


def ensure_new_export(db: Connection, book: str, batch: int) -> None:
    """工资批次在整个账套内防重，不依赖操作者、目标路径或后缀。"""
    _check_book(book)
    delivery._number(batch)
    for row in db.execute(
        """SELECT id,book,actor,role,batch,target,digest,done,seal,data IS NOT NULL
           FROM finance_delivery WHERE book=? AND batch=?""",
        (book, batch),
    ):
        if row[7] != 1 or row[9]:
            raise ValueError(
                "本工资批次已有未完成的导出任务，请原操作人用 ledger pending-exports 查看，"
                "按提示用 ledger retry-export --id 任务编号 --output 本机路径 补交，勿换名重发"
            )
        # 已清空正文的历史任务也要核对完成标记，防止伪造完成后换名重发。
        delivery._check(tuple(row[:9]))


def _history(desk: Payroll, events: list[Task]) -> None:
    # 仅校验本批次会漏掉被删除的后续修订或追溯规则，导致旧批次重新生效。
    from warden_agent.finance.workflow import _canonical, _digest

    submitted = {e["batch_id"]: e["evidence"] for e in events if e["action"] == "submit"}
    rows = desk.db.execute(
        "SELECT id,book,month,revision,digest FROM finance_batches WHERE book=?", (desk.book,)
    )
    columns = ("id", "book", "month", "revision", "digest")
    saved = {r[0]: desk._binding(dict(zip(columns, r, strict=True))) for r in rows}
    if submitted != saved:
        raise ValueError("工资修订历史与提交记录不符，禁止补交")
    rules = []
    for version, month, cents in desk.db.execute(
        """SELECT version,effective,limit_cents FROM finance_pay_rules
           WHERE book=? ORDER BY version""",
        (desk.book,),
    ):
        rule = {"规则版本": version, "生效月": month, "单人净薪上限": money(cents)}
        rules.append(_digest(_canonical(rule).encode()))
    if rules != [e["digest"] for e in events if e["action"] == "rule"]:
        raise ValueError("工资规则与审计记录不符，禁止补交")


def validate_retry(desk: Payroll, task: Task) -> None:
    """只接受当前身份的真实未完成任务。忽略旧列表的结论，重新检查正文与授权。"""
    if not isinstance(task, dict) or "id" not in task:
        raise ValueError("交付任务格式无效")
    delivery._identity(desk.book, desk.actor, desk.role)
    delivery._number(task["id"])
    row = desk.db.execute(
        delivery._JOB_SQL, (desk.book, desk.actor, desk.role, task["id"])
    ).fetchone()
    if row is None:
        raise PermissionError("无权访问此交付任务")
    actual = delivery._check(tuple(row))
    if row[7]:
        raise ValueError("交付任务已完成")
    if any(
        k not in task or type(task[k]) is not type(v) or task[k] != v for k, v in actual.items()
    ):
        raise ValueError("交付任务元数据不一致，请刷新任务列表")
    batch_id = actual["batch"]
    if batch_id is None:
        return

    authorize(desk.role, "export")
    batch = get_batch(desk.db, desk.book, batch_id)
    if desk._checks(batch):
        raise ValueError("工资已进入银行对账，禁止补交")
    if not batch["current"]:
        raise ValueError("工资已有更新修订，原批次已失效，禁止补交")
    if not desk._effective(batch):
        raise ValueError("工资规则已变更，原批次已失效，禁止补交")
    if status_for(desk.db, desk.book, batch_id, batch["digest"]) != "approved":
        raise ValueError("工资缺少有效审批，禁止补交")
    events = audit_log(desk.db, desk.book)
    try:
        _history(desk, events)
    except (TypeError, OverflowError) as exc:
        raise ValueError("工资历史数据格式异常，禁止补交") from exc
    if not any(
        e["action"] == "export"
        and e["batch_id"] == batch_id
        and e["digest"] == batch["digest"]
        and e["evidence"] == actual["digest"]
        and e["actor"] == desk.actor
        and e["role"] == desk.role
        and e["current"] == 1
        and e["issues"] == 0
        for e in events
    ):
        raise ValueError("工资导出缺少对应的授权摘要，禁止补交")


def describe_pending(desk: Payroll) -> list[Task]:
    """仅返回本人任务的元数据和当前资格，不输出正文，不探测原机器上的文件。"""
    owner = desk.book, desk.actor, desk.role
    delivery._identity(*owner)
    result: list[Task] = []
    for row in desk.db.execute(delivery._PENDING_SQL, owner):
        try:
            task = delivery._check(tuple(row))
        except ValueError:
            # 不回显完整性未通过的路径或摘要，也不阻塞其他任务。
            task = {"id": row[0], "batch": None, "target": "", "digest": ""}
            reason = "交付任务元数据校验失败，禁止补交"
        else:
            try:
                validate_retry(desk, task)
            except (ValueError, PermissionError) as exc:
                reason = str(exc)
            else:
                reason = ""
        result.append({**task, "可补交": not reason, "原因": reason})
    return result
