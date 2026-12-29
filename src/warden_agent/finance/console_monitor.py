"""后台只读视图。凭据认证、请求留痕和监测目录的选择由启动服务负责。"""

import json
import re
import shutil
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from warden_agent.finance import health, replica
from warden_agent.finance import recovery_manifest as receipt
from warden_agent.finance.controls import audit_log
from warden_agent.finance.journal_controls import authorize_journal, journal_audit
from warden_agent.finance.journal_store import _date, _hash
from warden_agent.finance.tables import money
from warden_agent.finance.verified_history import verified_history
from warden_agent.finance.workflow import Payroll

type Row = dict[str, Any]
_LIMIT = 100
_MINUTE = 60 * 10_000_000
_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    sqlite3.Error,
    OverflowError,
    RuntimeError,
    AttributeError,
)
_ACTIONS = {
    "post": "凭证入账",
    "request_close": "申请月结",
    "close": "复核月结",
    "report": "查询报表",
    "review": "核对账务",
    "audit": "查询凭证审计",
    "erp_preview": "预览导入",
    "erp_import": "导入凭证",
    "book_preview": "预览业务台账",
    "book_save": "保存业务档案",
    "book_review": "复核业务台账",
    "book_policy": "发布规则",
    "bank_save": "确认银行账",
    "audit_snapshot": "保存审计快照",
    "case_event": "更新整改工单",
    "scan": "扫描风险",
    "risks": "查看风险",
    "risk_history": "查看风险历史",
    "feedback": "反馈风险",
    "forecast": "查询预测",
}
_PAY = {
    "submit": "提交工资",
    "approve": "复核工资",
    "view": "查询工资",
    "replay": "回放工资",
    "audit": "查询工资审计",
    "rule": "修改工资规则",
    "reconcile": "核对工资回单",
    "export": "导出工资",
}
_RISKS = {
    "DUPLICATE_VOUCHER": "同日凭证分录组合相同",
    "DUPLICATE_LINE": "同一凭证分录重复",
    "BOTH_SIDES": "同科目同时记借贷",
    "LOF": "金额与同科目邻近样本差异较大",
    "SPC": "金额超出历史控制界限",
    "BENFORD": "金额首位分布偏离参考值",
    "DUPLICATE_INVOICE": "同额发票号码重复",
    "FUZZY_INVOICE": "同额发票号码相近",
    "DUPLICATE_SUPPLIER": "供应商名称重复",
    "FUZZY_SUPPLIER": "供应商名称相近",
    "SHARED_OWNER": "往来单位共用控制人标识",
    "SHARED_BANK": "往来单位共用结算账户",
    "SELF_TRANSFER": "交易收付双方相同",
    "RELATED_TRANSFER": "收付双方存在关联线索",
    "FUND_CYCLE": "资金关系出现闭环",
}


@contextmanager
def _read(desk: Payroll) -> Iterator[None]:
    authorize_journal(desk.role, "audit")
    db = desk.db
    if db.execute("PRAGMA read_uncommitted").fetchone()[0]:
        raise ValueError("后台监控需要一致的读快照")
    standalone = not db.in_transaction
    if standalone:
        db.execute("BEGIN")
    try:
        if not db.execute(
            "SELECT 1 FROM payroll_access WHERE book=? AND actor=? AND role=?",
            (desk.book, desk.actor, desk.role),
        ).fetchone():
            raise PermissionError("无权读取此账套")
        yield
    finally:
        if standalone and db.in_transaction:
            db.execute("ROLLBACK")


def _number(n: Any, minimum: int = 0) -> int:
    if type(n) is not int or not minimum <= n < 2**63:
        raise ValueError("监测数据数值无效")
    return n


def _digest(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{64}", value):
        raise ValueError("监测数据摘要无效")
    return value


def _event(e: Row, source: str, month: str, label: str) -> Row:
    _date(month, monthly=True)
    actor = e["actor"]
    if not re.fullmatch(r"[\w .·-]{1,48}", actor) or re.search("[0-9]{7}", actor):
        actor = "已脱敏"
    if e["role"] not in ("maker", "auditor", "reviewer"):
        raise ValueError("审计角色无效")
    return {
        "source": source,
        "seq": e["seq"],
        "actor": actor,
        "role": e["role"],
        "action": label,
        "month": month,
        "at": receipt._utc(receipt._parse(e["at"])),
        "digest": _digest(e["digest"]),
    }


def _events(desk: Payroll, records: dict[int, Row], start: str, end: str) -> list[Row]:
    events: list[Row] = []
    for e in journal_audit(desk.db, desk.book):
        if start <= e["month"] <= end:
            item = records.get(e["seq"], {})
            label = _ACTIONS[e["action"]]
            if item.get("kind") == "model":
                label = "训练审计模型" if item["operation"] == "model-train" else "启用审计模型"
            events.append(_event(e, "journal", e["month"], label))
    # 工资链不直接存业务月。只取组成提交摘要的元数据，避免读取个人明细。
    batches = {
        key: {"book": desk.book, "id": key, "month": month, "revision": revision, "digest": digest}
        for key, month, revision, digest in desk.db.execute(
            "SELECT id,month,revision,digest FROM finance_batches WHERE book=?", (desk.book,)
        )
    }
    submitted: set[int] = set()
    rules = iter(
        desk.db.execute(
            "SELECT version,effective,limit_cents FROM finance_pay_rules "
            "WHERE book=? ORDER BY version",
            (desk.book,),
        )
    )
    for e in audit_log(desk.db, desk.book):
        if key := e["batch_id"]:
            batch = batches[key]
            month = batch["month"]
            if e["action"] == "submit":
                if key in submitted or desk._binding(batch) != e["evidence"]:
                    raise ValueError("工资批次身份与提交记录不一致")
                submitted.add(key)
            if key not in submitted or batch["digest"] != e["digest"]:
                raise ValueError("工资批次与审计摘要不一致")
        elif e["action"] == "rule":
            version, month, cents = next(rules, (0, "", 0))
            rule = {"规则版本": version, "生效月": month, "单人净薪上限": money(cents)}
            if _hash(rule) != e["digest"]:
                raise ValueError("工资规则与审批日志不一致")
        else:
            month = e["at"][:7]
        _date(month, monthly=True)
        if start <= month <= end:
            events.append(_event(e, "payroll", month, _PAY[e["action"]]))
    if submitted != batches.keys() or next(rules, None) is not None:
        raise ValueError("工资批次或规则缺少审计记录")
    return sorted(events, key=lambda r: (r["at"], r["source"], r["seq"]), reverse=True)


def _risk(item: Row, seq: int) -> Row:
    code = item["code"]
    if code not in _RISKS:
        code = "OTHER"
    # 级别只用于安排复核优先级，不显示原始证据、样本或自由文本。
    high = {"FUND_CYCLE", "DUPLICATE_INVOICE", "DUPLICATE_VOUCHER", "SHARED_BANK"}
    return {
        "id": _digest(item["id"]),
        "seq": seq,
        "code": code,
        "text": _RISKS.get(code, "其他审计线索，请人工复核"),
        "level": "高" if code in high else "中",
    }


def monitor(desk: Payroll, start: str, end: str) -> Row:
    """按业务月份筛选，并保留截止月仍生效的规则和模型。"""
    with _read(desk):
        _date(start, monthly=True)
        _date(end, monthly=True)
        if start > end:
            raise ValueError("起始月份不得晚于截止月份")
        records: dict[int, Row] = {}
        verified_history(desk.db, desk.book, archives_out=records)
        try:
            events = _events(desk, records, start, end)
            policies: list[Row] = []
            effective: Row | None = None
            models: dict[int, Row] = {}
            previous: list[Row] = []
            active = None
            risks: list[Row] = []
            risk_count = 0
            for seq, item in records.items():
                kind = item["kind"]
                if kind not in ("policy", "model", "audit"):
                    continue
                day = item["as_of"]
                _date(day)
                month = day[:7]
                if month > end:
                    continue
                if kind == "policy":
                    versions = item["config"]["versions"]
                    if versions[: len(previous)] != previous or len(versions) <= len(previous):
                        raise ValueError("规则版本记录不连续")
                    for v in versions[len(previous) :]:
                        _date(v["effective"])
                        policy = {
                            "seq": seq,
                            "version": _number(v["version"], 1),
                            "day": v["effective"],
                        }
                        if month >= start:
                            policies.append(policy)
                        if v["effective"][:7] <= end:
                            effective = policy
                    previous = versions
                elif kind == "model":
                    version = _number(item["version"], 1)
                    if item["operation"] == "model-train":
                        model = item["model"]
                        digest = _digest(model["digest"])
                        if (
                            version in models
                            or model["version"] != version
                            or _hash({k: v for k, v in model.items() if k != "digest"}) != digest
                        ):
                            raise ValueError("模型档案摘要或版本不符")
                    elif item["operation"] == "model-activate":
                        digest = models[version]["digest"]
                        if digest != item["digest"]:
                            raise ValueError("启用模型的摘要不符")
                        active = version
                    else:
                        raise ValueError("未知模型操作")
                    models[version] = {"seq": seq, "version": version, "day": day, "digest": digest}
            if effective and effective not in policies:
                policies.insert(0, effective)
            # 只构造将展示的线索，仍统计全部快照中的命中数。
            for seq, item in reversed(records.items()):
                if item["kind"] == "audit" and start <= item["as_of"][:7] <= end:
                    findings = item["result"]["findings"]
                    risk_count += len(findings)
                    risks.extend(_risk(row, seq) for row in findings[: _LIMIT - len(risks)])
            shown = sorted(
                (
                    {**m, "active": version == active}
                    for version, m in models.items()
                    if m["day"][:7] >= start or version == active
                ),
                key=lambda m: m["seq"],
                reverse=True,
            )
        except (KeyError, TypeError, IndexError, AttributeError) as exc:
            raise ValueError("审计档案字段不完整") from exc
        return {
            "events": events[:_LIMIT],
            "risks": risks,
            "models": shown[:_LIMIT],
            "policies": policies[-_LIMIT:][::-1],
            "counts": {
                "events": len(events),
                "risks": risk_count,
                "policies": len(policies),
                "models": len(shown),
            },
            "limit": _LIMIT,
        }


def _database(desk: Payroll, alerts: list[str]) -> tuple[Row, Row, Path | None]:
    db = desk.db
    if (
        db.execute("PRAGMA main.integrity_check").fetchall() != [("ok",)]
        or db.execute("PRAGMA main.foreign_key_check").fetchone()
    ):
        raise ValueError("账库完整性校验未通过")
    health.validate(db)
    mode = db.execute("PRAGMA main.journal_mode").fetchone()[0]
    size = db.execute("PRAGMA main.page_size").fetchone()[0]
    pages = db.execute("PRAGMA main.page_count").fetchone()[0]
    name = next(row[2] for row in db.execute("PRAGMA database_list") if row[1] == "main")
    path = Path(name) if name else None
    database: Row = {
        "integrity": "通过",
        "journal_mode": mode,
        "bytes": pages * size,
        "free_bytes": None,
        "total_bytes": None,
    }
    if path is not None:
        try:
            usage = shutil.disk_usage(path.parent)
            database.update(free_bytes=usage.free, total_bytes=usage.total)
            if usage.free * 10 < usage.total:
                alerts.append("账库磁盘可用空间低于 10%")
        except OSError:
            alerts.append("账库磁盘容量读取失败")
    else:
        alerts.append("账库磁盘容量未接入")
    if (
        mode not in ("delete", "truncate", "persist", "wal")
        or db.execute("PRAGMA main.synchronous").fetchone()[0] < 2
    ):
        alerts.append("账库日志模式或同步级别需要复核")
    counts = dict(
        db.execute(
            "SELECT done,count(*) FROM finance_delivery WHERE book=? GROUP BY done", (desk.book,)
        )
    )
    queue = {"pending": counts.get(0, 0), "completed": counts.get(1, 0)}
    if queue["pending"]:
        alerts.append("存在尚未确认的导出任务")
    return database, queue, path


def _file(folder: Path, name: str) -> Path | None:
    """固定文件名，仅接受启动者指定的本地普通目录和普通文件。"""
    if not isinstance(folder, Path) or str(folder).startswith(("\\\\", "//")):
        raise ValueError("需要本地监测目录")
    root = folder.absolute()
    for part in (*reversed(root.parents), root):
        if part.is_symlink() or part.is_junction():
            raise ValueError("监测目录不得通过链接访问")
    if not root.is_dir():
        raise ValueError("监测目录不可用")
    path = root / name
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("监测材料必须是独立普通文件")
    return path


def _backup(desk: Payroll, directory: Path, live: Path | None, now: datetime) -> Row | None:
    image = _file(directory, "backup.db")
    manifest = _file(directory, "backup.json")
    if image is None and manifest is None:
        return None
    if image is None or manifest is None or (live and live.samefile(image)):
        raise ValueError("需要快照及其原始清单")
    sql = "SELECT role,actor,token_hash FROM payroll_access WHERE book=? ORDER BY role"
    identity = desk.db.execute(sql, (desk.book,)).fetchall()

    def verify(db: sqlite3.Connection) -> Row:
        if db.execute(sql, (desk.book,)).fetchall() != identity:
            raise ValueError("快照不属于当前账套或账套身份已变化")
        return health.validate(db)

    # 过期材料仍显示上次可验证时间，另以 24 小时作为监控提醒线。
    lifetime = (now - datetime.min.replace(tzinfo=UTC)) // timedelta(minutes=1) + 1
    digest = replica._digest(image)
    report = receipt.check_manifest(manifest, digest, lifetime, now=now)
    checks = replica._check(image, verify)
    receipt.match_snapshot(report, checks, image.stat().st_size)
    replica._no_sides(image)
    if replica._digest(image) != digest:
        raise ValueError("核验期间快照发生变化")
    age = receipt._ticks(now) - receipt._parse(report["started_utc"])
    return {
        "status": "已过期" if age > 1440 * _MINUTE else "核验通过",
        "started_utc": report["started_utc"],
        "completed_utc": report["completed_utc"],
        "sha256": digest,
        "bytes": report["bytes"],
    }


def _nodes(path: Path, now: datetime) -> tuple[str, str, list[Row], list[str]]:
    with path.open("rb") as stream:
        raw = stream.read(65_537)
    if len(raw) > 65_536:
        raise ValueError("节点状态超过 64 KiB")
    doc = json.loads(raw, object_pairs_hook=receipt._unique)
    captured = receipt._parse(doc["captured_utc"])
    age = receipt._ticks(now) - captured
    samples = doc["nodes"]
    if age < 0 or not isinstance(samples, list) or not 1 <= len(samples) <= 2:
        raise ValueError("节点采样时间或数量无效")
    alerts = []
    rows: list[Row] = []
    cluster = samples[0]["cluster"]
    if not re.fullmatch("[0-9a-f]{32}", cluster):
        raise ValueError("集群字段无效")
    hashes: dict[int, str] = {}
    for item in samples:
        name, role = item["node"], item["role"]
        if (
            name not in ("A", "B")
            or item["cluster"] != cluster
            or role not in ("primary", "standby", "isolated")
            or any(row["node"] == name for row in rows)
            or type(item["storage_encrypted"]) is not bool
        ):
            raise ValueError("节点身份无效")
        term = _number(item["term"])
        revision = _number(item["revision"], -1)
        size = _number(item["image_bytes"])
        limit = _number(item["max_image_bytes"], 1)
        if revision < 0:
            if size or item["digest"] != "" or role != "isolated":
                raise ValueError("未同步节点的状态冲突")
        else:
            digest = _digest(item["digest"])
            if not size or size > limit:
                raise ValueError("节点镜像大小无效")
            if hashes.setdefault(revision, digest) != digest:
                alerts.append("相同版本的节点镜像摘要不一致")
        queued = None
        if "queue" in item:
            queue = item["queue"]
            queued = _number(queue["queued"])
            if _number(queue.get("closed", 0)) or _number(queue.get("failed", 0)):
                alerts.append(f"节点 {name} 写入队列已关闭或存在失败记录")
        if role == "isolated":
            alerts.append(f"节点 {name} 已隔离")
        if size * 10 >= limit * 9:
            alerts.append(f"节点 {name} 镜像容量使用达到 90%")
        rows.append(
            {
                "node": name,
                "role": role,
                "term": term,
                "revision": revision,
                "image_bytes": size,
                "max_image_bytes": limit,
                "storage_encrypted": item["storage_encrypted"],
                "queued": queued,
                "lag": None,
            }
        )
    if len(rows) < 2:
        alerts.append("仅收到一个节点的采样，无法比较版本")
    elif min(r["revision"] for r in rows) >= 0:
        head = max(r["revision"] for r in rows)
        for row in rows:
            row["lag"] = head - row["revision"]
            if row["lag"]:
                alerts.append(f"节点 {row['node']} 落后 {row['lag']} 个版本")
    if sum(r["role"] == "primary" for r in rows) != 1:
        alerts.append("采样未显示唯一主节点")
    if len({r["term"] for r in rows}) > 1:
        alerts.append("节点任期不一致")
    stale = age > 5 * _MINUTE
    if stale:
        alerts.append("节点采样已超过 5 分钟")
    rows.sort(key=lambda row: row["node"])
    return "已过期" if stale else "已接入", receipt._utc(captured), rows, alerts


def operations(desk: Payroll, directory: Path | None = None) -> Row:
    """仅核验本地材料。监控不执行恢复，独立保管的摘要仍由恢复流程核验。"""
    alerts: list[str] = []
    backup: Row = {
        "status": "未接入",
        "started_utc": None,
        "completed_utc": None,
        "bytes": None,
        "sha256": None,
    }
    status, captured = "未接入", None
    nodes: list[Row] = []
    with _read(desk):
        database: Row = {
            "integrity": "未接入",
            "journal_mode": None,
            "bytes": None,
            "free_bytes": None,
            "total_bytes": None,
        }
        queue: Row = {"pending": None, "completed": None}
        live = None
        local = isinstance(desk.db, sqlite3.Connection)
        if local:
            try:
                database, queue, live = _database(desk, alerts)
            except _ERRORS:
                database["integrity"] = "核验失败"
                alerts.append("账库或交付队列核验失败，请管理员检查")
        else:
            alerts.append("当前数据源未接入 SQLite 账库和交付队列监测")
        if directory is not None:
            now = datetime.now(UTC)
            try:
                if local and (info := _backup(desk, directory, live, now)):
                    backup = info
            except _ERRORS:
                backup["status"] = "核验失败"
                alerts.append("备份文件或清单核验失败")
            try:
                if path := _file(directory, "nodes.json"):
                    status, captured, nodes, messages = _nodes(path, now)
                    alerts.extend(messages)
            except _ERRORS:
                status = "核验失败"
                alerts.append("节点采集材料核验失败")
    if backup["status"] == "未接入":
        alerts.append("备份监测未接入")
    elif backup["status"] == "已过期":
        alerts.append("备份恢复点已超过 24 小时")
    if status == "未接入":
        alerts.append("节点监测未接入")
    return {
        "database": database,
        "queue": queue,
        "backup": backup,
        "nodes": nodes,
        "node_status": status,
        "captured_utc": captured,
        "alerts": alerts,
    }
