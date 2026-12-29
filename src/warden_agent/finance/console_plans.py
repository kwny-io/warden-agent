"""受权账套工作台的单据预览、待复核清单和库存管理档案。"""

from __future__ import annotations

from typing import Any

from warden_agent.finance.book_archive import archive, archives, latest
from warden_agent.finance.books_service import BooksService
from warden_agent.finance.journal_controls import journal_audit
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.journal_store import _hash, closed_through
from warden_agent.finance.verified_history import verified_history
from warden_agent.finance.workflow import Payroll

type Data = dict[str, Any]
KINDS = ("opening", "trade", "asset", "salary", "cost", "budget", "adjust")


def _saved(desk: Payroll, day: str, kind: str, **fields: Any) -> int:
    return archive(
        Journal(desk),
        day[:7],
        {"kind": kind, "as_of": day, "book": desk.book, "actor": desk.actor, **fields},
    )


def _state(desk: Payroll) -> tuple[dict[int, Data], dict[str, int], set[str], set[int]]:
    items = archives(desk.db, desk.book)
    reviews = {
        r["evidence"]: r["seq"]
        for r in journal_audit(desk.db, desk.book)
        if r["action"] == "book_review" and r.get("evidence")
    }
    posted = {r["confirmation"] for r in items.values() if "confirmation" in r}
    removed = {r["target"] for r in items.values() if r["kind"] == "withdrawal"}
    return items, reviews, posted, removed


def pending(desk: Payroll) -> Data:
    items, reviews, posted, removed = _state(desk)
    return {
        "rows": [
            {
                "seq": seq,
                "actor": item["actor"],
                "day": item["as_of"],
                "kind": item["module"],
                "digest": item["digest"],
                "reviewed": reviews.get(item["digest"], 0) > seq,
            }
            for seq, item in reversed(items.items())
            if item["kind"] == "proposal" and item["digest"] not in posted and seq not in removed
        ]
    }


def plan(desk: Payroll, op: str, body: Data, day: str) -> Data:
    svc = BooksService(desk)
    kind = body.get("kind")
    seq = body.get("seq")
    sha = body.get("digest")
    config = body.get("config", {})
    if op in {"inspect", "approve", "withdraw", "finish"}:
        items, _, posted, removed = _state(desk)
        if type(seq) is not int or not (item := items.get(seq)) or item["kind"] != "proposal":
            raise ValueError("请选择待办单据")
        if sha != item["digest"] or seq in removed:
            raise ValueError("单据已撤回或摘要不一致")
        if sha in posted:
            if op == "finish":
                return {"重复确认": True, "新增凭证数": 0}
            raise ValueError("单据已完成")
        kind, day, config = item["module"], item["as_of"], item["config"]
        if op in {"withdraw", "finish"} and desk.actor != item["actor"]:
            raise PermissionError("仅原制单人可以处理")
        if op == "withdraw":
            return {"撤回序号": _saved(desk, day, "withdrawal", target=seq)}
        op = {"approve": "review", "finish": "confirm", "inspect": "inspect"}[op]
    if kind not in KINDS or not isinstance(config, dict):
        raise ValueError("请指定核算类别和业务原单")
    if op != "preview" and (not isinstance(sha, str) or len(sha) != 64):
        raise ValueError("须指定快照摘要")
    if op == "propose":
        result = svc.transact(kind, config, day, "preview")
        if sha != result["摘要"] or result["规则结论"] != "review":
            raise ValueError("需要复核且与预览相符的单据才能送审")
        for row in pending(desk)["rows"]:
            if row["digest"] == sha:
                return {"送审序号": row["seq"], "重复": True}
        return {"送审序号": _saved(desk, day, "proposal", config=config, module=kind, digest=sha)}
    result = svc.transact(kind, config, day, op, expected=sha)
    if op == "inspect" and result["摘要"] != sha:
        raise ValueError("业务原单或凭证已变化，请制单人撤回后重提")
    return result


def inventory_report(desk: Payroll, op: str, config: Data, day: str, sha: Any) -> Data:
    from warden_agent.finance.inventory import inventory

    records = archives(desk.db, desk.book)
    old = latest(records, "stockbook")
    if op == "stock":
        saved = next(
            (
                v
                for v in reversed(records.values())
                if v["kind"] == "stockbook" and v["as_of"] <= day
            ),
            None,
        )
        if not saved:
            return {"inventory": [], "summary": {}, "warehouses": []}
        report = inventory(saved["config"], saved["as_of"])
        if _hash(report) != saved["plan_digest"]:
            raise ValueError("库存档案重算不一致")
        return {**report, "config": saved["config"]}
    report = inventory(config, day)
    if not report["summary"]["balanced"]:
        raise ValueError("分仓核算差额不为零")
    if old and old["config"] == config and old["as_of"] == day:
        if op == "stock-save" and sha != old["digest"]:
            raise ValueError("库存摘要不一致")
        return {"结果": report, "摘要": old["digest"], "重复": True}
    before = old["config"] if old else {}
    for key in ("events", "boms"):
        prior = before.get(key, [])
        if config.get(key, [])[: len(prior)] != prior:
            raise ValueError("已归档库存资料只能追加")
    locked = closed_through(desk.db, desk.book) or ""
    added = config["events"][len(before.get("events", [])) :]
    if (old and day < old["as_of"]) or any(
        e["day"][:7] <= locked or e["day"] > day or (old and e["day"] < old["as_of"]) for e in added
    ):
        raise ValueError("禁止倒序、跨锁定期或提前登记库存")
    digest = _hash([desk.book, day, config, report, locked, old and old["digest"]])
    if op == "stock-preview":
        journal = Journal(desk)
        _, state, _ = journal._checked(day[:7])
        journal._record(day[:7], state, "book_preview", evidence=digest)
        return {"摘要": digest, "结果": report}
    if digest != sha or not any(
        e.get("evidence") == digest and e["action"] == "book_preview" and e["actor"] == desk.actor
        for e in journal_audit(desk.db, desk.book)
    ):
        raise ValueError("请先重新预览库存清单")
    return {
        "档案序号": _saved(
            desk, day, "stockbook", config=config, digest=digest, plan_digest=_hash(report)
        ),
        "新增凭证数": 0,
    }


def subbook(desk: Payroll, kind: str, day: str) -> Data:
    from warden_agent.finance.asset_book import plan_assets
    from warden_agent.finance.costing import plan_cost
    from warden_agent.finance.open_items import plan_trade

    records: dict[int, Data] = {}
    verified_history(desk.db, desk.book, cutoff=day[:7], archives_out=records)
    if kind not in {"asset", "trade", "cost", "budget", "organization", "policy"}:
        raise ValueError("无此类业务台账")
    item = next(
        (v for v in reversed(records.values()) if v["kind"] == kind and v["as_of"] <= day), None
    )
    if not item:
        return {"summary": {}}
    config = item["config"]
    if kind == "organization":
        return {
            "summary": item["result"]["summary"],
            "version": item["result"]["version"],
            "departments": config["departments"],
            "positions": config["positions"],
        }
    if kind == "policy":
        return {"policy": config}
    if kind == "budget":
        return {"config": config}
    result = {"asset": plan_assets, "cost": plan_cost, "trade": plan_trade}[kind](
        config, item["as_of"]
    )
    return {**result, "config": config}
