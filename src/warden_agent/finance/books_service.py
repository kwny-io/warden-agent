"""在已认证的账套事务内运行总账、报表和业务计划。所有金额均为整数分。"""

from collections import defaultdict
from typing import Any

from warden_agent.finance.asset_book import plan_assets
from warden_agent.finance.batches import current_batch, get_batch, rule_for
from warden_agent.finance.book_archive import archive, archives, latest
from warden_agent.finance.controls import authorize
from warden_agent.finance.journal_controls import authorize_journal, journal_audit
from warden_agent.finance.journal_service import Journal, Voucher
from warden_agent.finance.journal_store import _date, _hash, _kinds, closed_through
from warden_agent.finance.management import (
    additions,
    management_plan,
    needs_review,
    snapshot_history,
)
from warden_agent.finance.open_items import plan_trade
from warden_agent.finance.rule_engine import evaluate_rules, replay_rules
from warden_agent.finance.salary_plan import plan_salary
from warden_agent.finance.verified_history import History, verified_history
from warden_agent.finance.workflow import Payroll

type Data = dict[str, Any]


def _plan(kind: str, config: Data, day: str, history: History) -> Data:
    _date(day)
    if kind in {"cost", "budget", "adjust"}:
        return management_plan(kind, config, day, history)
    if kind == "salary":
        return plan_salary(config, day)
    if kind == "opening":
        if config.keys() != {"lines"}:
            raise ValueError("建账须提供一张平衡的期初凭证")
        kinds = _kinds(config["lines"])
        if {"收入", "费用"} & set(kinds.values()) or "应付职工薪酬" in kinds:
            raise ValueError("建账不允许损益及工资专用科目")
        return {
            "entries": [{"day": day, "number": "OPENING", "source": "opening:initial", **config}]
        }
    if kind not in {"trade", "asset"}:
        raise ValueError("未知核算模块")
    result = plan_trade(config, day) if kind == "trade" else plan_assets(config, day)
    for group in config.values():
        if any(row.get("day", day) > day for row in group):
            raise ValueError("入账清单含未来单据，请仅提供截至业务日的记录")
    return result


def _extend(old: Data | None, config: Data, day: str, locked: str) -> None:
    if old and day < old["as_of"]:
        raise ValueError("归档日期不能回退，查看历史请使用回放")
    previous = old["config"] if old else {}
    for name in previous.keys() | config.keys():
        rows = {item["id"]: item for item in config.get(name, [])}
        for item in previous.get(name, []):
            if _hash(rows.pop(item["id"], None)) != _hash(item):
                raise ValueError("不能修改或删除已归档的业务记录")
        if any(item.get("day", day)[:7] <= locked for item in rows.values()):
            raise ValueError("已锁定期间不能追加单据")


def _delta(history: History, kind: str, plan: Data, locked: str) -> list[Data]:
    existing = {
        r["source"]: r
        for group in history.values()
        for r in group
        if kind != "adjust" and r["source"].startswith(kind + ":")
    }
    ids = {(r["day"][:7], r["number"]) for rows in history.values() for r in rows}
    kinds = {
        line["account"]: line["kind"]
        for rows in history.values()
        for r in rows
        for line in r["lines"]
    }
    new = []
    for entry in plan["entries"]:
        row = existing.pop(entry["source"], None)
        if row is not None:
            if any(row[k] != entry[k] for k in ("day", "number", "lines")):
                raise ValueError("重算结果与已入账凭证冲突")
            continue
        month = entry["day"][:7]
        if month <= locked:
            raise ValueError("不能在已锁定期间补记凭证")
        if (month, entry["number"]) in ids:
            raise ValueError("同月凭证编号重复")
        ids.add((month, entry["number"]))
        for name, category in _kinds(entry["lines"]).items():
            if kinds.setdefault(name, category) != category or (
                kind != "adjust" and name in {"工资费用", "应付职工薪酬"}
            ):
                raise ValueError("科目类别冲突或使用工资专用科目")
        new.append(entry)
    if existing:
        raise ValueError("计划缺少已记账的业务凭证")
    return new


def _checks(policy: Data | None, kind: str, plan: Data, new: list[Data], day: str) -> list[Data]:
    if not policy:
        return []
    checks: list[Data] = []

    def assess(ref: str, when: str, event: Data) -> None:
        result = evaluate_rules(policy["config"], event, as_of=when)
        checks.append({"ref": ref, "event": event, "result": result})

    if kind == "budget":
        for event in plan["approvals"]:
            assess(
                event["id"],
                event["day"],
                {
                    "kind": "budget",
                    "spent_fen": event["spent_fen"],
                    "budget_fen": event["budget_fen"],
                },
            )
    elif kind == "cost":
        for move in plan["movements"]:
            assess(move["id"], move["day"], {"kind": "inventory", "quantity": move["balance_qty"]})
        for entry in new:
            amount = sum(line["credit"] for line in entry["lines"] if line["account"] == "银行存款")
            if amount:
                assess(entry["number"], entry["day"], {"kind": "payment", "amount_fen": amount})
    elif kind == "trade":
        for bill in plan["invoices"]:
            if bill["outstanding"]:
                assess(
                    bill["id"],
                    day,
                    {
                        "kind": "trade",
                        "amount_fen": bill["outstanding"],
                        "overdue_days": bill["overdue_days"],
                    },
                )
        for entry in new:
            if entry["source"].startswith(
                ("trade:AR:payment:", "trade:AP:payment:", "trade:AR:advance:", "trade:AP:advance:")
            ):
                assess(
                    entry["number"],
                    entry["day"],
                    {"kind": "payment", "amount_fen": sum(x["debit"] for x in entry["lines"])},
                )
    elif kind == "asset":
        for entry in new:
            assess(
                entry["number"],
                entry["day"],
                {"kind": "asset", "amount_fen": sum(x["debit"] for x in entry["lines"])},
            )
    elif kind == "salary":
        for row in plan["employees"]:
            assess(
                row["id"],
                plan["pay_day"],
                {"kind": "salary_plan", "amount_fen": row["net"], "gross_fen": row["gross"]},
            )
    return checks


def _classify(history: History, data: Data) -> dict[str, str]:
    mapped: dict[str, str] = {}
    for month, rows in history.items():
        for row in rows:
            source = row["source"]
            if not any(x["account"] in data["cash_accounts"] for x in row["lines"]):
                continue
            key = month + "/" + row["number"]
            if source.startswith(("trade:", "payroll:", "cost:")):
                mapped[key] = "经营"
            elif source.startswith("asset:"):
                mapped[key] = "投资"
    explicit = data.get("classifications", {})
    if not isinstance(explicit, dict):
        raise ValueError("现金流分类必须为对象")
    for key, value in explicit.items():
        if mapped.setdefault(key, value) != value:
            raise ValueError("分类与账套业务来源冲突")
    return mapped


class BooksService:
    def __init__(self, desk: Payroll):
        self.desk = desk
        self.journal = Journal(desk)
        self.book = desk.book
        self.db = desk.db
        self.records: dict[int, Data] = {}

    def report(self, kind: str, start: str, end: str, settings: Data) -> Data:
        from warden_agent.finance.general_ledger import general_ledger
        from warden_agent.finance.statements import statements
        from warden_agent.finance.subledger import reconcile

        authorize_journal(self.desk.role, "report")
        _date(start, monthly=True)
        _date(end, monthly=True)
        history = verified_history(self.db, self.book, cutoff=end, archives_out=self.records)
        if kind == "ledger":
            if settings.keys() - {"chart"}:
                raise ValueError("总账可选设置仅限 chart")
            result = general_ledger(history, start, end, chart=settings.get("chart"))
        elif kind == "dimensions":
            from warden_agent.finance.ledger_extensions import expand_ledger

            result = expand_ledger(history, start, end, settings)
        elif kind == "outlook":
            from warden_agent.finance.outlook import outlook

            result = outlook(history, start, end, config=settings)
        elif kind == "statements":
            options = {"cash_accounts": ["银行存款"], **settings}
            if options.keys() - {"cash_accounts", "classifications"} or not isinstance(
                options["cash_accounts"], list
            ):
                raise ValueError("请指定资金科目列表和可选现金流分类")
            scoped = {m: rows for m, rows in history.items() if m >= start}
            result = statements(
                history,
                start,
                end,
                cash_accounts=options["cash_accounts"],
                classifications=_classify(scoped, options),
            )
        else:
            raise ValueError("未知报表")
        summary = reconcile(history, self.records, end, detail=self.desk.role != "auditor")
        result["台账核对"] = summary
        if kind == "statements" and summary["核对状态"] == "有差异":
            result["待复核"].append({"问题": "业务台账与总账存在差额，请核查科目及是否漏记折旧"})
            result["汇总"]["待复核数"] = len(result["待复核"])
            result["汇总"]["全部通过"] = False
        _, digest, _ = self.journal._checked(end)
        self.journal._record(
            end, digest, "report", evidence=_hash([kind, start, end, settings, result])
        )
        return {"账套": self.book, "锁定至": closed_through(self.db, self.book), "结果": result}

    def publish(self, config: Data, day: str) -> Data:
        authorize_journal(self.desk.role, "book_policy")
        self.records = archives(self.db, self.book)
        _date(day)
        # 传入独立的验证类型，校验所有配置和版本顺序。
        evaluate_rules(config, {"kind": "validate_policy"}, as_of=day)
        old = latest(self.records, "policy")
        versions = config["versions"]
        before = old["config"]["versions"] if old else []
        if (
            len(versions) <= len(before)
            or versions[: len(before)] != before
            or versions != sorted(versions, key=lambda v: v["effective"])
        ):
            raise ValueError("必须按生效日追加新版本，不能覆盖已发布规则")
        if any(
            v["effective"][:7] <= (closed_through(self.db, self.book) or "")
            for v in versions[len(before) :]
        ):
            raise ValueError("不得向锁定期间发布规则")
        record = {"book": self.book, "kind": "policy", "config": config, "as_of": day}
        seq = archive(self.journal, day[:7], record)
        self.records[seq] = record
        return {"档案序号": seq, "规则摘要": _hash(config)}

    def replay(self, seq: int) -> Data:
        authorize_journal(self.desk.role, "review")
        self.records = archives(self.db, self.book)
        item = self.records.get(seq)
        if not item:
            raise ValueError("该账套没有对应的档案序号")
        kind = item["kind"]
        if kind in {"organization", "template-check", "attachments", "bank"}:
            _, digest, _ = self.journal._checked(item["as_of"][:7])
            self.journal._record(item["as_of"][:7], digest, "review", evidence=_hash(item))
            return {
                "档案序号": seq,
                "模块": kind,
                "历史校验": "档案摘要一致",
                "结果": item["result"],
            }
        if kind in {"proposal", "withdrawal", "stockbook"}:
            raise ValueError("请通过财务后台的审批工作台或分仓库存查看此类档案")
        if kind in {"case", "audit", "model"}:
            raise ValueError("请使用专用审计或模型查询入口")
        if kind == "policy":
            result = item["config"]
        else:
            if kind == "salary":
                authorize(self.desk.role, "view")
                batch = get_batch(self.db, self.book, item["batch"])
                self.desk._checks(batch)
                config = batch["payload"]["薪资计划"]["config"]
            else:
                config = item["config"]
            snapshot: History = {}
            if kind in {"budget", "adjust"}:
                current = verified_history(self.db, self.book)
                snapshot = snapshot_history(current, item["last_id"])
                if _hash(snapshot) != item["history_digest"]:
                    raise ValueError("业务原始凭证历史已变化")
            result = _plan(kind, config, item["as_of"], snapshot)
            if _hash(result) != item["plan_digest"]:
                raise ValueError("档案与业务重算结果不一致")
            for check in item["checks"]:
                policy = self.records[item["policy_seq"]]["config"]
                prior = check["result"]
                replay_rules(policy, check["event"], as_of=prior["as_of"], expected=prior)
        month = item.get("month", item["as_of"][:7])
        _, digest, _ = self.journal._checked(month)
        self.journal._record(month, digest, "review", evidence=_hash(item))
        return {
            "档案序号": seq,
            "模块": kind,
            "历史校验": "重算一致",
            "结果": result,
            "规则检查": item.get("checks", []),
        }

    def transact(
        self, kind: str, config: Data, day: str, action: str, *, expected: str | None = None
    ) -> Data:
        if action not in {"preview", "review", "confirm", "inspect"}:
            raise ValueError("未知核算操作")
        authorize_journal(
            self.desk.role, "book_review" if action in {"review", "inspect"} else "book_preview"
        )
        if kind == "salary":
            authorize(self.desk.role, "view")
        history = verified_history(self.db, self.book, archives_out=self.records)
        locked = closed_through(self.db, self.book) or ""
        previous = latest(self.records, kind)
        if (
            kind == "adjust"
            and action == "confirm"
            and previous
            and expected == previous["confirmation"]
        ):
            if _hash(config) != _hash(previous["config"]) or day != previous["as_of"]:
                raise ValueError("调整原单变化，请重新预览")
            seq = next(seq for seq, item in self.records.items() if item is previous)
            return {"档案序号": seq, "新增凭证数": 0, "重复确认": True, "摘要": expected}
        plan = _plan(kind, config, day, history)
        month = plan.get("month", day[:7])
        if kind == "salary":
            previous = next(
                (
                    r
                    for r in reversed(self.records.values())
                    if r["kind"] == kind and r["month"] == month
                ),
                None,
            )
        policy = latest(self.records, "policy")
        policy_seq = next((s for s in self.records if self.records[s] is policy), None)
        # 绑定完整原单，核销关系、盘点和工资参数变化即使不改变总额也需重审。
        identifier = _hash(
            [
                self.book,
                kind,
                day,
                config,
                _hash(plan),
                policy_seq,
                rule_for(self.db, self.book, month) if kind == "salary" else None,
            ]
        )
        if (
            action == "confirm"
            and previous
            and previous["confirmation"] == expected
            and previous["input_digest"] == identifier
        ):
            if kind == "salary" and not get_batch(self.db, self.book, previous["batch"])["current"]:
                raise ValueError("工资批次已失效，请重新预览")
            seq = next(seq for seq, item in self.records.items() if item is previous)
            return {
                "档案序号": seq,
                "新增凭证数": 0,
                "重复确认": True,
                "批次": previous.get("batch"),
                "摘要": expected,
            }
        if month <= locked:
            raise ValueError("该月已锁定")
        if kind == "opening" and (history or previous):
            raise ValueError("期初余额只能在无凭证的账套中登记一次")
        if kind in {"trade", "asset"}:
            _extend(previous, config, day, locked)
        changes = additions(kind, previous, config, locked) if kind in {"cost", "budget"} else []
        if kind == "budget" and previous:
            from warden_agent.finance.budget import plan_budget

            old_trace = plan_budget(previous["config"], previous["as_of"])["trace"]
            if plan["trace"][: len(old_trace)] != old_trace:
                raise ValueError("不得插入事件改变既往预算顺序")
        if kind == "adjust" and plan["action"] != "reverse":
            from warden_agent.finance.subledger import reconcile

            bounded = {m: g for m, g in history.items() if m <= month}
            if reconcile(bounded, self.records, month, detail=False)["核对状态"] == "有差异":
                raise ValueError("结转前请先核对业务台账")
            pending = self.db.execute(
                """SELECT 1 FROM finance_batches b WHERE b.book=? AND b.month<=?
                   AND NOT EXISTS (SELECT 1 FROM finance_vouchers v
                   WHERE v.book=b.book AND v.month=b.month AND v.source LIKE ?) LIMIT 1""",
                (self.book, month, "payroll:%:1"),
            ).fetchone()
            if pending:
                raise ValueError("存在尚未完成入账的工资批次，不能结转")
        if kind == "adjust" and plan["action"] == "reverse":
            budget = latest(self.records, "budget")
            original = plan["origin"]
            ref = original["day"][:7] + "/" + original["number"]
            if budget and any(e.get("voucher") == ref for e in budget["config"]["events"]):
                raise ValueError("原凭证已绑定预算执行，不可直接冲销")
        new = [] if kind in {"salary", "budget"} else _delta(history, kind, plan, locked)
        checks = _checks(policy, kind, plan, new, day)
        actions = {item["result"]["action"] for item in checks}
        if needs_review(kind, previous, config, plan, changes):
            actions.add("review")
        decision = "block" if "block" in actions else "review" if "review" in actions else "allow"
        _, digest, _ = self.journal._checked(month)
        # 工资 CSV 和薪资计划共用一个修订序列，任一入口提交新版本均使旧预览失效。
        active = current_batch(self.db, self.book, month) if kind == "salary" else None
        confirmation = _hash(
            [
                identifier,
                previous and previous["confirmation"],
                _hash(history) if kind in {"adjust", "budget"} else None,
                locked,
                digest,
                new,
                checks,
                active and [active["id"], active["revision"], active["digest"]],
            ]
        )
        info = {
            "账套": self.book,
            "模块": kind,
            "摘要": confirmation,
            "规则结论": decision,
            "规则检查": checks,
            "预计新增": len(new),
        }
        if action == "inspect":
            self.journal._record(month, digest, "review", evidence=confirmation)
            return {**info, "计划": plan}
        if action == "preview":
            self.journal._record(month, digest, "book_preview", evidence=confirmation)
            return {**info, "计划": plan}
        events = [e for e in journal_audit(self.db, self.book) if e.get("evidence") == confirmation]
        if expected != confirmation or not any(e["action"] == "book_preview" for e in events):
            raise ValueError("缺少有效预览或数据已变化，请重新预览")
        if decision == "block":
            raise ValueError("账套规则禁止确认")
        # 复核仅对最后一次送审有效。撤回后重送相同原单也要重新复核。
        request = max(
            (
                seq
                for seq, item in self.records.items()
                if item["kind"] == "proposal" and item["digest"] == confirmation
            ),
            default=0,
        )
        if request:
            if any(
                item["kind"] == "withdrawal" and item["target"] == request
                for item in self.records.values()
            ):
                raise ValueError("该单据已撤回，请重新送审")
            events = [e for e in events if e["seq"] > request]
        if action == "review":
            self.journal._record(month, digest, "book_review", evidence=confirmation)
            return {**info, "复核通过": True, "计划": plan}
        if decision == "review" and not any(
            e["action"] == "book_review" and e["actor"] != self.desk.actor for e in events
        ):
            raise PermissionError("规则要求独立复核人确认该预览")
        record = {
            "book": self.book,
            "kind": kind,
            "as_of": day,
            "month": month,
            "plan_digest": _hash(plan),
            "checks": checks,
            "policy_seq": policy_seq,
            "confirmation": confirmation,
            "input_digest": identifier,
        }
        if kind in {"adjust", "budget"}:
            record["last_id"] = max(
                (r["id"] for group in history.values() for r in group), default=0
            )
            record["history_digest"] = _hash(history)
        result: Data = {"新增凭证数": 0}
        if kind == "salary":
            batch = self.desk.submit_plan(config, day)
            result.update(batch)
            record["batch"] = batch["批次"]
        else:
            record["config"] = config
            groups: dict[str, list[Voucher]] = defaultdict(list)
            for row in new:
                groups[row["day"][:7]].append(
                    (row["day"], row["number"], row["lines"], row["source"])
                )
            posted = [self.journal._post(key, groups[key]) for key in sorted(groups)]
            result["入账"] = posted
            result["新增凭证数"] = sum(p["新增凭证数"] for p in posted)
        seq = archive(self.journal, month, record)
        self.records[seq] = record
        return {**info, **result, "档案序号": seq}
