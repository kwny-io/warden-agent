"""本地定时审计、整改原件复核和分布监测。调度与消息投递由调用方负责。"""

from __future__ import annotations

import hashlib
from calendar import monthrange
from collections import Counter
from datetime import date, timedelta
from typing import Any

from warden_agent.finance.audit_cases import Assurance
from warden_agent.finance.book_archive import archives
from warden_agent.finance.journal_controls import authorize_journal, journal_audit
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.journal_store import _date, _hash, _text
from warden_agent.finance.tables import rounded
from warden_agent.finance.verified_history import verified_history
from warden_agent.finance.workflow import Payroll

type Data = dict[str, Any]
_AUTO = "scheduled-audit-v1"
_PPM = 1_000_000


def _int(value: Any, low: int, high: int, name: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name}须为 {low} 至 {high} 的整数")
    return value


def _queues(records: dict[int, Data], day: str, sample_limit: int) -> tuple[list[Data], list[Data]]:
    """按执行日还原每张工单的末次状态。仅输出提醒所需的元数据。"""
    latest = {
        e["case"]: (s, e) for s, e in records.items() if e["kind"] == "case" and e["as_of"] <= day
    }
    late = []
    closed = []
    for case, (seq, e) in latest.items():
        state = e["state"]
        info = {
            "工单": case,
            "序号": seq,
            "状态": state,
            "责任人": e["owner"],
            "期限": e["due"],
            "线索类型": e["code"],
        }
        if state == "closed":
            closed.append({**info, "关闭日": e["as_of"]})
        elif e["due"] < day:
            days = (date.fromisoformat(day) - date.fromisoformat(e["due"])).days
            role = "reviewer" if state in ("open", "returned") else "auditor"
            late.append({**info, "逾期天数": days, "升级至": role})
    late.sort(key=lambda x: (x["期限"], x["工单"]))
    # 同日重试稳定，跨日重排，避免总是抽中最早关闭的工单。
    closed.sort(key=lambda x: _hash([day, x["工单"]]))
    return late, closed[:sample_limit]


def scheduled_audit(desk: Payroll, start: str, end: str, day: str, config: Data) -> Data:
    """在账套写事务内执行。limit 是账套当日自动派单总上限，0 仅扫描。

    使用已满月期间，避免对未来生效的快照创建工单。相同来源复用历史快照，
    每日每份来源只处理一次，换日继续派发未处理线索。已结案的同一线索不再派发。
    """
    if desk.role != "auditor":
        raise PermissionError("仅审计员可执行定时审计")
    _date(start, monthly=True)
    _date(end, monthly=True)
    _date(day)
    last_day = monthrange(int(end[:4]), int(end[5:]))[1]
    if start > end or day < f"{end}-{last_day}":
        raise ValueError("期间倒置或执行日早于审计截止月末")
    if not isinstance(config, dict) or config.keys() - {
        "context",
        "limit",
        "due_days",
        "sample_limit",
    }:
        raise ValueError("定时审计参数无效")
    context = config.get("context", {})
    if not isinstance(context, dict):
        raise ValueError("补充资料须为对象")
    limit = _int(config.get("limit", 10), 0, 100, "每日派单上限")
    days = _int(config.get("due_days", 7), 0, 365, "期限天数")
    sample = _int(config.get("sample_limit", 3), 0, 100, "关闭后抽查上限")
    try:
        due = (date.fromisoformat(day) + timedelta(days=days)).isoformat()
    except OverflowError as exc:
        raise ValueError("工单期限超出日历范围") from exc
    records: dict[int, Data] = {}
    history = verified_history(desk.db, desk.book, cutoff=end, archives_out=records)
    source = {
        "start": start,
        "end": end,
        "context_digest": _hash(context),
        "history_digest": _hash(history),
    }
    key = _hash([_AUTO, desk.book, day, source])
    seen = any(
        e["action"] == "audit" and e.get("evidence") == key
        for e in journal_audit(desk.db, desk.book)
    )
    seq = next(
        (
            s
            for s, item in reversed(records.items())
            if item["kind"] == "audit" and all(item.get(k) == v for k, v in source.items())
        ),
        None,
    )
    if seen and seq is None:
        raise ValueError("定时审计缺少原始快照")
    assurance = Assurance(desk)
    if seq is None:
        snap = assurance.scan(start, end, context)
        scan = int(snap["档案序号"])
        result = snap["结果"]
    else:
        scan = seq
        result = records[scan]["result"]
    prior = [e for e in records.values() if e["kind"] == "case" and e["action"] == "open"]
    assigned = {e["finding"] for e in prior}
    pending = [f for f in result["findings"] if f["id"] not in assigned]
    issued = sum(e["as_of"] == day and e["request_id"].startswith(_AUTO + "-") for e in prior)
    opened = []
    if not seen:
        for finding in pending[: max(0, limit - issued)]:
            record = assurance.change(
                {
                    "action": "open",
                    "scan": scan,
                    "finding": finding["id"],
                    "due": due,
                    "request_id": _AUTO + "-" + _hash([key, finding["id"]]),
                    "note": f"定时审计发现 {finding['code']} 线索，请核查并提供证据。",
                },
                day,
            )
            opened.append(
                {**record, "期限": due, "线索": finding["id"], "线索类型": finding["code"]}
            )
        # 标记和派单在同一事务内提交。即使没有线索，也能识别重试。
        _, digest, _ = assurance.journal._checked(day[:7])
        assurance.journal._record(day[:7], digest, "audit", evidence=key)
    late, closed = _queues(records, day, sample)
    return {
        "档案序号": scan,
        "执行日": day,
        "重复": seen,
        "执行摘要": key,
        "线索数": len(result["findings"]),
        "新增工单数": len(opened),
        "新增工单": opened,
        "待派单数": len(pending) - len(opened),
        "逾期数": len(late),
        "升级清单": late,
        "抽查清单": closed,
        "提示": "清单仅供内部复核，未向外部发送通知。",
    }


def verify_case_file(desk: Payroll, case: str, data: bytes) -> Data:
    """对照最近一次整改提交，允许关闭后抽查。只留核验摘要，不保存原件。"""
    authorize_journal(desk.role, "audit")
    _text(case, "工单")
    if not isinstance(data, bytes) or not data:
        raise ValueError("请提供非空证据原件")
    events = [
        (seq, e)
        for seq, e in archives(desk.db, desk.book).items()
        if e["kind"] == "case" and e["case"] == case
    ]
    if not events:
        raise ValueError("本账套无此工单")
    latest = next(((seq, e) for seq, e in reversed(events) if e["action"] == "submit"), None)
    if latest is None:
        raise ValueError("工单尚未提交整改证据")
    seq, submission = latest
    head_seq, head = events[-1]
    digest = hashlib.sha256(data).hexdigest()
    result = {
        "工单": case,
        "状态": head["state"],
        "序号": head_seq,
        "提交序号": seq,
        "原件摘要": digest,
        "提交摘要": submission["proof_sha256"],
        "一致": digest == submission["proof_sha256"],
    }
    journal = Journal(desk)
    month = head["as_of"][:7]
    _, book_digest, _ = journal._checked(month)
    journal._record(month, book_digest, "audit", evidence=_hash(["case-file-v1", result]))
    return result


def _matrix(rows: Any, width: int) -> list[list[int]]:
    if not isinstance(rows, list) or not 20 <= len(rows) <= 100_000:
        raise ValueError("每批需要 20 至 100000 条去标识样本")
    for row in rows:
        if not isinstance(row, list) or len(row) != width:
            raise ValueError("样本维度必须与特征数一致")
        for v in row:
            _int(v, -(2**63), 2**63 - 1, "样本特征")
    return rows


def _distance(a: list[list[int]], b: list[list[int]], index: int) -> int:
    """双样本 Kolmogorov–Smirnov 距离。同值观测按组累加，避免并列值产生虚假差异。"""
    before = Counter(r[index] for r in a)
    after = Counter(r[index] for r in b)
    x = y = maximum = 0
    for value in sorted(before.keys() | after.keys()):
        x += before[value]
        y += after[value]
        maximum = max(maximum, abs(x * len(b) - y * len(a)))
    return maximum


def drift(config: Data) -> Data:
    """比较同一口径的特征或模型评分。阈值按百万分比指定，判断使用未舍入的距离。"""
    required = {"features", "baseline", "current"}
    if (
        not isinstance(config, dict)
        or not required <= config.keys()
        or config.keys() - required - {"threshold_ppm"}
    ):
        raise ValueError("漂移监测配置字段缺失或多余")
    features = config["features"]
    if not isinstance(features, list) or not 1 <= len(features) <= 64:
        raise ValueError("漂移监测需要 1 至 64 个特征")
    for field in features:
        _text(field, "特征名")
    if len(set(features)) != len(features):
        raise ValueError("特征名重复")
    limit = _int(config.get("threshold_ppm", 200_000), 1, _PPM, "阈值")
    baseline = _matrix(config["baseline"], len(features))
    current = _matrix(config["current"], len(features))
    total = len(baseline) * len(current)
    details = []
    for index, feature in enumerate(features):
        distance = _distance(baseline, current, index)
        details.append(
            {
                "特征": feature,
                "KS距离ppm": rounded(distance * _PPM, total),
                "漂移": distance * _PPM >= limit * total,
            }
        )
    report = {
        "算法": "two-sample-ks-v1",
        "阈值ppm": limit,
        "基准样本数": len(baseline),
        "当前样本数": len(current),
        "基准摘要": _hash(sorted(baseline)),
        "当前摘要": _hash(sorted(current)),
        "漂移": any(r["漂移"] for r in details),
        "特征明细": details,
        "提示": "按各特征边际分布的最大累计频率差提示复核。无法单独判断准确率下降或舞弊。",
    }
    return {**report, "摘要": _hash(report)}


def drift_example() -> Data:
    """虚构金额和评分，展示一个特征稳定、另一个特征明显偏移。"""
    return {
        "features": ["amount_fen", "score_ppm"],
        "baseline": [[10000 + 100 * i, 350000 + 1000 * i] for i in range(40)],
        "current": [[10000 + 100 * i, 650000 + 1000 * i] for i in range(40)],
        "threshold_ppm": 200000,
    }
