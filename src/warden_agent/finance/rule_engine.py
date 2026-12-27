"""按业务日执行声明式财务规则。只允许整数的六种比较，不解释代码或路径。

每个版本是完整的规则集，生效日含当天，下一个版本生效时替换。kind 可为
单个事件类型或列表。field 与常量 value 或另一项 other_field 二选一比较。
金额用整数分。数字越大优先级越高，无命中时 allow。调用方保存原事件、
规则版本及完整返回值，回放时从可信存档取出这三项。
"""

from __future__ import annotations

import hashlib
import json
import operator
import re
from collections import defaultdict
from collections.abc import Callable
from datetime import date
from typing import Any

Doc = dict[str, Any]
_OPS: dict[str, Callable[[int, int], bool]] = {
    "gt": operator.gt,
    "ge": operator.ge,
    "lt": operator.lt,
    "le": operator.le,
    "eq": operator.eq,
    "ne": operator.ne,
}
_BASE = {"id", "kind", "field", "op", "priority", "action"}
_ACTIONS = ("allow", "review", "block")


def _canonical(value: Doc) -> bytes:
    try:
        raw = json.dumps(
            value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
        )
        if json.loads(raw) != value:
            raise ValueError
        return raw.encode("utf-8")
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError("规则、事件或回放结果必须是有效的 JSON 对象") from exc


def _digest(value: Doc) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _day(value: Any) -> str:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            date.fromisoformat(value)
            return value
        except ValueError:
            pass
    raise ValueError("规则日期必须为有效的 YYYY-MM-DD")


def _name(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_-]*", value):
        raise ValueError("规则标识、业务类型和字段必须是简单名称")
    return value


def _integer(value: Any, field: str) -> int:
    if type(value) is not int or not -(2**63) <= value < 2**63:
        raise ValueError(f"缺少必要字段或字段不是有效整数：{field}")
    return value


def _rule(item: Any) -> Doc:
    if not isinstance(item, dict) or set(item) not in (_BASE | {"value"}, _BASE | {"other_field"}):
        raise ValueError("规则字段不完整或含未知配置，value 和 other_field 必须二选一")
    _name(item["id"])
    field = _name(item["field"])
    kinds = item["kind"] if isinstance(item["kind"], list) else [item["kind"]]
    names = sorted(_name(k) for k in kinds)
    if not names or len(names) != len(set(names)):
        raise ValueError("规则业务类型不能为空或重复")
    if _integer(item["priority"], "priority") < 0:
        raise ValueError("优先级必须是非负整数")
    if not isinstance(item["op"], str) or item["op"] not in _OPS or item["action"] not in _ACTIONS:
        raise ValueError("规则的比较符或处置动作无效")
    if "value" in item:
        _integer(item["value"], "value")
    else:
        other = _name(item["other_field"])
        if field == other or other == "kind" or field.endswith("_fen") != other.endswith("_fen"):
            raise ValueError("比较字段重复或金额单位不一致")
    if field == "kind":
        raise ValueError("业务类型不能充当数值字段")
    return {**item, "kind": names}


def _overlap(a: Doc, b: Doc) -> bool:
    """整数比较只在阈值边界处改变真值。独立字段可以同时满足。"""
    left, right = _OPS[a["op"]], _OPS[b["op"]]
    if "value" in a and "value" in b and a["field"] == b["field"]:
        x, y = a["value"], b["value"]
        return any(
            left(n, x) and right(n, y)
            for n in (x - 1, x, x + 1, y - 1, y, y + 1)
            if -(2**63) <= n < 2**63
        )
    if "other_field" in a and "other_field" in b:
        pair = a["field"], a["other_field"]
        other = b["field"], b["other_field"]
        if pair == other or pair == other[::-1]:
            sign = 1 if pair == other else -1
            return any(left(n, 0) and right(sign * n, 0) for n in (-1, 0, 1))
    return True


def _rules(items: Any) -> list[Doc]:
    if not isinstance(items, list) or not items:
        raise ValueError("每个规则版本都需要非空规则列表")
    ids: set[str] = set()
    groups: dict[tuple[str, int], list[Doc]] = defaultdict(list)
    rules = [_rule(item) for item in items]
    for rule in rules:
        if rule["id"] in ids:
            raise ValueError("同版规则编号重复")
        ids.add(rule["id"])
        for kind in rule["kind"]:
            group = groups[kind, rule["priority"]]
            for previous in group:
                if previous["action"] != rule["action"] and _overlap(previous, rule):
                    raise ValueError(f"同优先级规则冲突：{previous['id']}、{rule['id']}")
            group.append(rule)
    return sorted(rules, key=lambda r: (-r["priority"], r["id"]))


def _select(policy: Doc, day: str) -> Doc:
    if not isinstance(policy, dict) or set(policy) != {"versions"}:
        raise ValueError("规则配置必须且只能包含 versions")
    versions = policy["versions"]
    if not isinstance(versions, list) or not versions:
        raise ValueError("缺少规则版本列表")
    ordered: list[Doc] = []
    for item in versions:
        if not isinstance(item, dict) or set(item) != {"version", "effective", "rules"}:
            raise ValueError("规则版本字段不完整或含未知配置")
        ordered.append(
            {
                "version": _integer(item["version"], "version"),
                "effective": _day(item["effective"]),
                "rules": _rules(item["rules"]),
            }
        )
    selected: Doc | None = None
    last_day, last_version = "", 0
    for version in sorted(ordered, key=lambda v: v["effective"]):
        if version["effective"] == last_day or version["version"] <= last_version:
            raise ValueError("规则生效日不能重复，版本号须从正整数按生效日递增")
        last_day, last_version = version["effective"], version["version"]
        if last_day <= day:
            selected = version
    if selected is None:
        raise ValueError("业务日期没有已生效的规则版本")
    return selected


def evaluate_rules(policy: Doc, event: Doc, *, as_of: str) -> Doc:
    """评估所有适用规则，低优先级规则缺少字段时也拒绝，避免遗漏检查。"""
    version = _select(policy, _day(as_of))
    if not isinstance(event, dict):
        raise ValueError("事件必须是 JSON 对象")
    kind = _name(event.get("kind"))
    matches: list[Doc] = []
    for rule in version["rules"]:
        if kind not in rule["kind"]:
            continue
        field = rule["field"]
        left = _integer(event.get(field), field)
        if "other_field" in rule:
            other = rule["other_field"]
            right = _integer(event.get(other), other)
        else:
            right = rule["value"]
        if _OPS[rule["op"]](left, right):
            matches.append({k: rule[k] for k in ("id", "priority", "action")})
    result: Doc = {
        "engine_version": 1,
        "as_of": as_of,
        "kind": kind,
        "version": version["version"],
        "effective": version["effective"],
        "policy_digest": _digest(version),
        "event_digest": _digest(event),
        "action": matches[0]["action"] if matches else "allow",
        "matches": matches,
    }
    return {**result, "fingerprint": _digest(result)}


def replay_rules(policy: Doc, event: Doc, *, as_of: str, expected: Doc) -> Doc:
    """逐项复算并核对完整记录。指纹只用于一致性检查，可信原件由调用方保管。"""
    actual = evaluate_rules(policy, event, as_of=as_of)
    if not isinstance(expected, dict) or _canonical(actual) != _canonical(expected):
        raise ValueError("历史规则回放不一致，请核对原始版本、事件和评估记录")
    return actual


def example_policy() -> Doc:
    """示例阈值供本地演示。invoice_count 包含本次，spent_fen 包含拟提交支出。"""
    rules = [
        {
            "id": "duplicate_claim",
            "kind": "claim",
            "field": "invoice_count",
            "op": "gt",
            "value": 1,
            "priority": 100,
            "action": "block",
        },
        {
            "id": "large_payment",
            "kind": ["payment", "asset"],
            "field": "amount_fen",
            "op": "gt",
            "value": 5_000_000,
            "priority": 60,
            "action": "review",
        },
        {
            "id": "salary_overpaid",
            "kind": "salary",
            "field": "paid_fen",
            "op": "gt",
            "other_field": "expected_fen",
            "priority": 90,
            "action": "review",
        },
        {
            "id": "overdue",
            "kind": "trade",
            "field": "overdue_days",
            "op": "gt",
            "value": 90,
            "priority": 50,
            "action": "review",
        },
        {
            "id": "negative_stock",
            "kind": "inventory",
            "field": "quantity",
            "op": "lt",
            "value": 0,
            "priority": 100,
            "action": "block",
        },
        {
            "id": "over_budget",
            "kind": "budget",
            "field": "spent_fen",
            "op": "gt",
            "other_field": "budget_fen",
            "priority": 70,
            "action": "review",
        },
    ]
    return {"versions": [{"version": 1, "effective": "2025-01-01", "rules": rules}]}
