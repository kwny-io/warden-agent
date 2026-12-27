"""F811：日期、分币边界、冲突检查与确定性历史核验。"""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance.rule_engine import evaluate_rules, example_policy, replay_rules

DAY = "2026-01-01"
PAY = {"kind": "payment", "amount_fen": 5_000_001}
Doc = dict[str, Any]


@pytest.mark.parametrize(
    ("kind", "field", "limit", "crossed", "extra", "action", "rule_id"),
    [
        ("claim", "invoice_count", 1, 2, {}, "block", "duplicate_claim"),
        ("payment", "amount_fen", 5_000_000, 5_000_001, {}, "review", "large_payment"),
        ("asset", "amount_fen", 5_000_000, 5_000_001, {}, "review", "large_payment"),
        ("salary", "paid_fen", 100, 101, {"expected_fen": 100}, "review", "salary_overpaid"),
        ("trade", "overdue_days", 90, 91, {}, "review", "overdue"),
        ("inventory", "quantity", 0, -1, {}, "block", "negative_stock"),
        ("budget", "spent_fen", 300, 301, {"budget_fen": 300}, "review", "over_budget"),
    ],
)
def test_examples(
    kind: str, field: str, limit: int, crossed: int, extra: Doc, action: str, rule_id: str
) -> None:
    policy = example_policy()
    event = {"kind": kind, field: limit, **extra}
    allowed = evaluate_rules(policy, event, as_of=DAY)
    assert allowed["action"] == "allow" and not allowed["matches"]
    event[field] = crossed
    result = evaluate_rules(policy, event, as_of=DAY)
    assert result["action"] == action
    assert [m["id"] for m in result["matches"]] == [rule_id]
    assert replay_rules(policy, event, as_of=DAY, expected=result) == result


def test_effective_version_boundary_and_historical_replay() -> None:
    policy = example_policy()
    v1 = policy["versions"][0]
    past = evaluate_rules(policy, PAY, as_of="2025-12-31")
    assert past["action"] == "review"
    v2 = deepcopy(v1)
    v2.update(version=2, effective=DAY)
    v2["rules"][1]["value"] += 1
    policy["versions"].insert(0, v2)
    assert replay_rules(policy, PAY, as_of="2025-12-31", expected=past) == past
    current = evaluate_rules(policy, PAY, as_of=DAY)
    assert (current["version"], current["action"]) == (2, "allow")
    with pytest.raises(ValueError, match="没有已生效"):
        evaluate_rules(policy, PAY, as_of="2024-12-31")
    with pytest.raises(ValueError, match="回放"):
        replay_rules(policy, PAY, as_of=DAY, expected=past)


@pytest.mark.parametrize("version, day", [(1, DAY), (2, "2025-01-01"), (2, "2024-12-31")])
def test_reject_ambiguous_versions(version: int, day: str) -> None:
    policy = example_policy()
    policy["versions"].append(dict(policy["versions"][0], version=version, effective=day))
    with pytest.raises(ValueError, match="版本号"):
        evaluate_rules(policy, PAY, as_of=DAY)


def test_priority_and_stable_order() -> None:
    policy = example_policy()
    rules = policy["versions"][0]["rules"]
    rules.append(dict(rules[1], id="stop", priority=99, action="block"))
    rules.append(dict(rules[1], id="manual", priority=99, action="block"))
    expected = deepcopy(policy)
    report = evaluate_rules(policy, PAY, as_of=DAY)
    assert report["action"] == "block"
    assert [m["id"] for m in report["matches"]] == ["manual", "stop", "large_payment"]
    assert policy == expected
    rules.reverse()
    for rule in rules:
        if isinstance(rule["kind"], list):
            rule["kind"].reverse()
    ordered = dict(reversed(list(PAY.items())))
    assert evaluate_rules(policy, ordered, as_of=DAY) == report
    assert len(report["fingerprint"]) == 64


def test_conflict_detected_even_if_not_currently_matched() -> None:
    policy = example_policy()
    rules = policy["versions"][0]["rules"]
    rules.append(dict(rules[1], id="stop", kind="payment", action="block", value=6_000_000))
    with pytest.raises(ValueError, match="冲突"):
        evaluate_rules(policy, {"kind": "payment", "amount_fen": 0}, as_of=DAY)
    rules[-1].update(value=5_000_000, op="le", action="allow")
    assert evaluate_rules(policy, PAY, as_of=DAY)["action"] == "review"
    rules[-1].update(op="ge")
    with pytest.raises(ValueError, match="冲突"):
        evaluate_rules(policy, PAY, as_of=DAY)


def test_conflict_for_reversed_comparisons() -> None:
    policy = example_policy()
    rules = policy["versions"][0]["rules"]
    rules.append(
        dict(rules[2], id="ok", field="expected_fen", other_field="paid_fen", action="allow")
    )
    event = {"kind": "salary", "paid_fen": 15, "expected_fen": 20}
    assert evaluate_rules(policy, event, as_of=DAY)["action"] == "allow"
    rules[-1]["op"] = "lt"
    with pytest.raises(ValueError, match="冲突"):
        evaluate_rules(policy, event, as_of=DAY)


def test_required_only_in_scope_even_with_high_priority_match() -> None:
    policy = example_policy()
    rules = policy["versions"][0]["rules"]
    rules.append(dict(rules[1], id="branch", field="extra_fen", priority=1))
    with pytest.raises(ValueError, match="extra_fen"):
        evaluate_rules(policy, PAY, as_of=DAY)
    with pytest.raises(ValueError, match="expected_fen"):
        evaluate_rules(policy, {"kind": "salary", "paid_fen": 0}, as_of=DAY)
    trade = {"kind": "trade", "overdue_days": 0}
    assert evaluate_rules(policy, trade, as_of=DAY)["action"] == "allow"
    assert evaluate_rules(policy, dict(PAY, extra_fen=0), as_of=DAY)["action"] == "review"


@pytest.mark.parametrize("value", [None, "1", True, 0.0, 2**63, -(2**63) - 1])
def test_strict_amounts(value: Any) -> None:
    with pytest.raises(ValueError, match="amount_fen"):
        evaluate_rules(example_policy(), {"kind": "payment", "amount_fen": value}, as_of=DAY)


@pytest.mark.parametrize("day", ["", "2026-02-29", "20260101", "2026-1-1", "2026-01-01T00:00"])
def test_strict_dates(day: str) -> None:
    with pytest.raises(ValueError, match="日期"):
        evaluate_rules(example_policy(), PAY, as_of=day)


@pytest.mark.parametrize(
    "patch",
    [
        {"op": "__import__('os')"},
        {"field": "event['amount_fen']"},
        {"expression": "1 + 2"},
        {"value": False},
        {"value": 1.0},
        {"other_field": "paid_fen"},
        {"action": "pay"},
        {"priority": -1},
        {"priority": True},
        {"kind": []},
        {"kind": ["payment", "payment"]},
        {"id": "duplicate_claim"},
    ],
)
def test_reject_invalid_configuration(patch: Doc) -> None:
    policy = example_policy()
    policy["versions"][0]["rules"][1].update(patch)
    with pytest.raises(ValueError):
        evaluate_rules(policy, PAY, as_of=DAY)


def test_replay_requires_full_record_even_if_decision_unchanged() -> None:
    policy = example_policy()
    event = dict(PAY, reference="模拟甲")
    result = evaluate_rules(policy, event, as_of=DAY)
    stored = json.loads(json.dumps(result))
    assert replay_rules(policy, event, as_of=DAY, expected=stored) == result
    assert "模拟甲" not in json.dumps(stored, ensure_ascii=False)
    for edited in (
        dict(stored, fingerprint="0" * 64),
        dict(stored, matches=[]),
        dict(stored, version=True),
        dict(stored, action="allow"),
        {"fingerprint": stored["fingerprint"]},
    ):
        with pytest.raises(ValueError, match="回放"):
            replay_rules(policy, event, as_of=DAY, expected=edited)
    with pytest.raises(ValueError, match="回放"):
        replay_rules(policy, dict(event, reference="模拟乙"), as_of=DAY, expected=stored)
    policy["versions"][0]["rules"][1]["value"] -= 1
    with pytest.raises(ValueError, match="回放"):
        replay_rules(policy, event, as_of=DAY, expected=stored)
