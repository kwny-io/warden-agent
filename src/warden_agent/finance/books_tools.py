"""受权的专题核算入口。路径只在本机解析，账套凭据不进入业务档案。"""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from typing import Any

from warden_agent.finance.audit_cases import Assurance
from warden_agent.finance.book_archive import archive, archives
from warden_agent.finance.books_service import BooksService
from warden_agent.finance.journal_controls import authorize_journal
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.journal_store import _date, _hash
from warden_agent.finance.verified_history import verified_history
from warden_agent.finance.workflow import Payroll, authenticate

type Data = dict[str, Any]


def _evidence(path: Path) -> Data:
    if not path.is_file() or path.is_symlink():
        raise ValueError("证据必须是本地普通文件")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        size = stream.tell()
    if not size:
        raise ValueError("不能使用空证据文件")
    return {"name": path.name, "size": size, "sha256": digest}


def _audit_read(desk: Payroll, month: str, result: Data, action: str = "report") -> Data:
    journal = Journal(desk)
    _, digest, _ = journal._checked(month)
    journal._record(month, digest, action, evidence=_hash(result))
    return result


def _model(desk: Payroll, op: str, day: str, config: Data) -> Data:
    from warden_agent.finance.audit_models import score_model, train_model

    _date(day)
    authorize_journal(desk.role, "audit" if op == "model-score" else "book_policy")
    history = archives(desk.db, desk.book)
    events = [r for r in history.values() if r["kind"] == "model"]
    models = {r["version"]: r for r in events if r["operation"] == "model-train"}
    if op == "model-score":
        if config.keys() != {"samples"}:
            raise ValueError("评分只接收 samples")
        active = next(
            (
                r
                for r in reversed(events)
                if r["operation"] == "model-activate" and r["as_of"] <= day
            ),
            None,
        )
        if not active:
            raise ValueError("该日尚未启用模型")
        model = models[active["version"]]["model"]
        scored = score_model(model, config["samples"])
        return _audit_read(desk, day[:7], scored, "audit")
    version = config.get("version")
    if type(version) is not int or version < 1 or (events and events[-1]["as_of"] > day):
        raise ValueError("版本或业务日期无效")
    record = {
        "kind": "model",
        "operation": op,
        "actor": desk.actor,
        "role": desk.role,
        "book": desk.book,
        "as_of": day,
        "version": version,
    }
    if op == "model-train":
        if version <= max(models, default=0):
            raise ValueError("必须以递增版本保存重训结果")
        model = train_model(config)
        record.update(config=config, model=model)
    else:
        if config.keys() != {"version", "digest"} or version not in models:
            raise ValueError("请指定已训练版本及其摘要")
        candidate = models[version]
        model = candidate["model"]
        if config["digest"] != model["digest"] or _hash(train_model(candidate["config"])) != _hash(
            model
        ):
            raise ValueError("模型版本摘要或重训核验不一致")
        record.update(digest=model["digest"])
    seq = archive(Journal(desk), day[:7], record)
    return {
        "档案序号": seq,
        "版本": version,
        "模型摘要": model["digest"],
        "评估": model["metrics"],
        "阈值ppm": model["threshold_ppm"],
        "已激活": op == "model-activate",
    }


def _members(args: argparse.Namespace, desk: Payroll, config: Data) -> Data:
    from warden_agent.finance.organization import consolidate

    authorize_journal(desk.role, "book_review")
    members = {desk.book: desk}
    for name, path in args.member:
        if name in members:
            raise ValueError("重复账套")
        with Path(path).open("rb") as stream:
            other = authenticate(desk.db, name, stream.read(33))
        authorize_journal(other.role, "book_review")
        members[name] = other
    if not isinstance(config.get("books"), dict) or set(members) != set(config["books"]):
        raise ValueError("每个参与合并的账套都必须提供复核凭据")
    histories = {
        key: verified_history(desk.db, key, cutoff=args.end, archives_out={}) for key in members
    }
    result = consolidate(histories, args.start, args.end, config)
    for member in members.values():
        _audit_read(member, args.end, result)
    return result


def _documents(args: argparse.Namespace, desk: Payroll, config: Data) -> Data:
    day = args.as_of
    _date(day)
    authorize_journal(desk.role, "book_save")
    op = args.operation
    history = verified_history(desk.db, desk.book, cutoff=day[:7], archives_out={})
    existing = archives(desk.db, desk.book)
    if op == "attachments":
        from warden_agent.finance.bank_register import attachment_evidence

        rows = config.get("attachments")
        if (
            config.keys() != {"attachments"}
            or not isinstance(rows, list)
            or len(rows) != len(args.file)
        ):
            raise ValueError("每条附件记录必须对应一个文件")
        supplied = []
        for r, path in zip(rows, args.file, strict=True):
            if not isinstance(r, dict) or r.keys() != {"id", "voucher", "number"}:
                raise ValueError("附件只需填写 id、voucher、number")
            supplied.append({**r, **_evidence(path)})
        result = attachment_evidence(history, {"attachments": supplied})
    elif op == "organization":
        from warden_agent.finance.organization import validate_org

        result = validate_org(config, desk.book)
    else:
        from warden_agent.finance.import_templates import inspect_import

        result = inspect_import(args.file, config)
        result.pop("normalized_csv", None)
        if not result["ok"]:
            return {"结果": result, "已归档": False}
    stored = {"kind": op, "as_of": day, "book": desk.book, "result": result}
    if op in {"organization", "template-check"}:
        stored["config"] = config
    for seq, prior in reversed(existing.items()):
        if prior["kind"] != op:
            continue
        if _hash(prior) == _hash(stored):
            return {"档案序号": seq, "结果": result, "已归档": True}
        if op == "organization" and prior["result"]["version"] >= result["version"]:
            raise ValueError("组织档案版本必须递增")
        if prior["as_of"] > day:
            raise ValueError("不能倒序归档")
        if op == "attachments":
            for old_row in prior["result"]["attachments"]:
                for current in result["attachments"]:
                    if old_row["id"] == current["id"] and old_row["voucher"] != current["voucher"]:
                        raise ValueError("附件编号已被其他凭证使用")
                    if (current["voucher"], current["sha256"]) == (
                        old_row["voucher"],
                        old_row["sha256"],
                    ):
                        raise ValueError("该凭证已挂接相同附件")
        if op == "template-check":
            old = prior["result"]
            if (
                old["name"] == result["name"]
                and old["version"] == result["version"]
                and old["template_sha256"] != result["template_sha256"]
            ):
                raise ValueError("同名同版本模板映射不能变化")
    seq = archive(Journal(desk), day[:7], stored)
    return {"档案序号": seq, "结果": result, "已归档": True}


def _bank(args: argparse.Namespace, desk: Payroll, config: Data) -> Data:
    from calendar import monthrange

    from warden_agent.finance.bank_register import bank_register
    from warden_agent.finance.journal_controls import journal_audit
    from warden_agent.finance.records import ordinal

    save = args.operation == "bank-save"
    authorize_journal(desk.role, "bank_save" if save else "review")
    versions: dict[int, Data] = {}
    history = verified_history(desk.db, desk.book, cutoff=args.end, archives_out=versions)
    result = bank_register(history, args.start, args.end, config=config)
    sha = _hash([desk.book, config, result, _hash(history)])
    journal = Journal(desk)
    previous = [
        (seq, item)
        for seq, item in versions.items()
        if item["kind"] == "bank" and item["result"]["account"] == config["account"]
    ]
    if previous:
        seq, prior = previous[-1]
        if save and sha == args.digest == prior["digest"]:
            return {"档案序号": seq, "重复确认": True, "摘要": sha}
        last = prior["result"]
        if (
            ordinal(args.start) != ordinal(last["end"]) + 1
            or config["opening"] != last["summary"]["bank_closing"]
            or config.get("carry", {"bank": [], "book": []}) != last["carry"]
        ):
            raise ValueError("对账须承接上期日期、银行余额和全部未达项")
        seen = {r["id"] for _, item in previous for r in item["result"]["transactions"]}
        if any(r["id"] in seen for r in result["transactions"]):
            raise ValueError("银行流水号已经登记")
    if not save:
        _, digest, _ = journal._checked(args.end)
        journal._record(args.end, digest, "review", evidence=sha)
        return {"摘要": sha, "结果": result}
    if (
        not result["summary"]["balanced"]
        or args.digest != sha
        or not any(
            e["action"] == "review" and e.get("evidence") == sha and e["role"] == "maker"
            for e in journal_audit(desk.db, desk.book)
        )
    ):
        raise ValueError("请先由制单人核对银行调节结果，并确认摘要一致、余额相符")
    day = f"{args.end}-{monthrange(int(args.end[:4]), int(args.end[5:]))[1]}"
    seq = archive(
        journal,
        args.end,
        {
            "kind": "bank",
            "book": desk.book,
            "as_of": day,
            "actor": desk.actor,
            "role": desk.role,
            "result": result,
            "digest": sha,
        },
    )
    return {"档案序号": seq, "重复确认": False, "摘要": sha}


def run_management(args: argparse.Namespace, desk: Payroll, config: Data) -> Data:
    op = args.operation
    audit = Assurance(desk)
    if op == "smart-audit":
        return audit.scan(args.start, args.end, config)
    if op == "audit-show":
        return audit.snapshot(args.seq)
    if op == "cases":
        return audit.cases(args.as_of)
    if op == "case":
        proof = _evidence(args.evidence)["sha256"] if args.evidence else None
        return audit.change(config, args.as_of, proof)
    if op.startswith("model-"):
        return _model(desk, op, args.as_of, config)
    if op in {"organization", "template-check", "attachments"}:
        return _documents(args, desk, config)
    if op == "consolidate":
        return _members(args, desk, config)
    if op in {"bank-register", "bank-save"}:
        return _bank(args, desk, config)
    if op == "layout":
        from warden_agent.finance.report_layout import render_layout

        if (
            config.keys() - {"settings", "layout"}
            or not isinstance(config.get("layout"), dict)
            or not isinstance(config.get("settings", {}), dict)
        ):
            raise ValueError("报表模板需要 layout 和可选 settings")
        report = BooksService(desk).report(
            "statements", args.start, args.end, config.get("settings", {})
        )
        return _audit_read(desk, args.end, render_layout(report["结果"], config["layout"]))
    raise ValueError("未知管理操作")
