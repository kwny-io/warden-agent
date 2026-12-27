"""只从核验后的账套建立审计快照。工单逐次追加，按真实凭据分离整改与复查。"""

from typing import Any

from warden_agent.finance.book_archive import archive, archives
from warden_agent.finance.journal_controls import authorize_journal
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.journal_store import _date, _hash, _text
from warden_agent.finance.verified_history import verified_history
from warden_agent.finance.workflow import Payroll

type Data = dict[str, Any]

_TRANSITIONS = {
    "submit": ("maker", {"open", "returned"}, "submitted"),
    "return": ("reviewer", {"submitted"}, "returned"),
    "verify": ("reviewer", {"submitted"}, "verified"),
    "close": ("auditor", {"verified"}, "closed"),
}


def _reference(value: Any) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("档案序号无效")
    return value


class Assurance:
    def __init__(self, desk: Payroll):
        self.desk = desk
        self.journal = Journal(desk)

    def _save(self, kind: str, day: str, data: Data) -> int:
        record = {
            **data,
            "kind": kind,
            "as_of": day,
            "actor": self.desk.actor,
            "role": self.desk.role,
            "book": self.desk.book,
        }
        return archive(self.journal, day[:7], record)

    def scan(self, start: str, end: str, context: Data) -> Data:
        from calendar import monthrange

        from warden_agent.finance.smart_audit import smart_audit

        authorize_journal(self.desk.role, "audit_snapshot")
        _date(start, monthly=True)
        _date(end, monthly=True)
        if start > end:
            raise ValueError("起始月不能晚于截止月")
        history = verified_history(self.desk.db, self.desk.book, cutoff=end, archives_out={})
        result = smart_audit(history, start, end, context=context)
        findings = result["findings"]
        if len({item["id"] for item in findings}) != len(findings):
            raise ValueError("审计线索编号冲突")
        day = f"{end}-{monthrange(int(end[:4]), int(end[5:]))[1]}"
        seq = self._save(
            "audit",
            day,
            {
                "start": start,
                "end": end,
                "context_digest": _hash(context),
                "history_digest": _hash(history),
                "result": result,
            },
        )
        return {"档案序号": seq, "结果": result, "提示": "线索需要人工复核，不能直接认定舞弊"}

    def snapshot(self, seq: int) -> Data:
        authorize_journal(self.desk.role, "audit")
        item = archives(self.desk.db, self.desk.book).get(_reference(seq))
        if not item or item["kind"] != "audit":
            raise ValueError("审计快照不存在")
        history = verified_history(self.desk.db, self.desk.book, cutoff=item["end"])
        _, digest, _ = self.journal._checked(item["end"])
        self.journal._record(item["end"], digest, "audit", evidence=_hash(item))
        return {
            "档案序号": seq,
            "结果": item["result"],
            "凭证未变化": item["history_digest"] == _hash(history),
            "凭证摘要": item["history_digest"],
            "补充资料摘要": item["context_digest"],
        }

    def change(self, config: Data, day: str, proof: str | None = None) -> Data:
        _date(day)
        authorize_journal(self.desk.role, "case_event")
        action = config.get("action")
        if not isinstance(action, str) or action not in {"open", *_TRANSITIONS}:
            raise ValueError("未知工单动作")
        required = {"request_id", "action", "note"}
        required.update(
            {"scan", "finding", "due"} if action == "open" else {"case", "expected_seq"}
        )
        if config.keys() != required:
            raise ValueError("工单字段不完整或含未知字段")
        for key in ("request_id", "note"):
            _text(config[key], key)
        if len(config["note"]) > 1000 or len(config["request_id"]) > 100:
            raise ValueError("工单说明或请求号过长")
        if (proof is not None) != (action == "submit"):
            raise ValueError("仅整改提交时必须提供证据文件")
        if proof is not None:
            import re

            if not re.fullmatch("[a-f0-9]{64}", proof):
                raise ValueError("证据摘要无效")
        records = archives(self.desk.db, self.desk.book)
        events = {s: i for s, i in records.items() if i["kind"] == "case"}
        fingerprint = _hash([self.desk.actor, day, config, proof])
        for seq, item in events.items():
            if item["request_id"] == config["request_id"]:
                if item["fingerprint"] != fingerprint:
                    raise ValueError("工单请求号冲突")
                return {"工单": item["case"], "序号": seq, "状态": item["state"], "重复": True}
        if action == "open":
            if self.desk.role != "auditor":
                raise PermissionError("仅审计员可以发起整改")
            scan = records.get(_reference(config["scan"]))
            _date(config["due"])
            _text(config["finding"], "线索编号")
            if not scan or scan["kind"] != "audit" or day < scan["as_of"] or config["due"] < day:
                raise ValueError("无有效快照或期限无效")
            match = next(
                (f for f in scan["result"]["findings"] if f["id"] == config["finding"]), None
            )
            if not match:
                raise ValueError("快照中缺少该审计线索")
            case = _hash([self.desk.book, config["scan"], config["finding"]])
            if any(i["case"] == case for i in events.values()):
                raise ValueError("该条线索已开工单")
            owner = self.desk.db.execute(
                "SELECT actor FROM payroll_access WHERE book=? AND role='maker'", (self.desk.book,)
            ).fetchone()
            if not owner:
                raise ValueError("无可用整改责任人")
            base = {
                "case": case,
                "owner": owner[0],
                "due": config["due"],
                "scan": config["scan"],
                "finding": config["finding"],
                "code": match["code"],
            }
            state = "open"
        else:
            role, states, state = _TRANSITIONS[action]
            if self.desk.role != role:
                raise PermissionError("该岗位不能执行此工单动作")
            _text(config["case"], "工单")
            case = config["case"]
            last = next((s for s in reversed(events) if events[s]["case"] == case), None)
            if last is None or last != _reference(config["expected_seq"]):
                raise ValueError("工单不存在或已更新，请重新查看")
            prior = events[last]
            if prior["state"] not in states or day < prior["as_of"]:
                raise ValueError("工单状态或日期不允许此操作")
            if role == "maker" and prior["owner"] != self.desk.actor:
                raise PermissionError("非本工单责任人")
            base = {k: prior[k] for k in ("case", "owner", "due", "scan", "finding", "code")}
        seq = self._save(
            "case",
            day,
            {**base, **config, "fingerprint": fingerprint, "state": state, "proof_sha256": proof},
        )
        return {"工单": case, "序号": seq, "状态": state, "责任人": base["owner"], "重复": False}

    def cases(self, day: str) -> Data:
        _date(day)
        authorize_journal(self.desk.role, "case_event")
        grouped: dict[str, list[Data]] = {}
        for seq, item in archives(self.desk.db, self.desk.book).items():
            if item["kind"] != "case" or item["as_of"] > day:
                continue
            if self.desk.role == "maker" and self.desk.actor != item["owner"]:
                continue
            grouped.setdefault(item["case"], []).append({"seq": seq, **item})
        rows = []
        for key, events in grouped.items():
            last = events[-1]
            rows.append(
                {
                    "工单": key,
                    "序号": last["seq"],
                    "状态": last["state"],
                    "责任人": last["owner"],
                    "期限": last["due"],
                    "逾期": last["state"] != "closed" and last["due"] < day,
                    "历史": events,
                }
            )
        _, digest, _ = self.journal._checked(day[:7])
        action = "review" if self.desk.role == "maker" else "audit"
        self.journal._record(day[:7], digest, action, evidence=_hash(rows))
        return {"工单": rows, "逾期数": sum(r["逾期"] for r in rows)}
