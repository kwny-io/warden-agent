"""F904、F905 合成凭证及脱敏辅助数据，不访问任何外部服务。"""

import json
import math
import sqlite3
from contextlib import closing
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance import journal_controls, journal_store
from warden_agent.finance.smart_audit import smart_audit
from warden_agent.finance.verified_history import verified_history

type Row = dict[str, Any]

MONTH = "2026-01"
DAY = MONTH + "-02"


def _seal(item: Row) -> Row:
    item["digest"] = journal_store._hash(
        [item[k] for k in ("book", "day", "number", "lines", "source")]
    )
    return item


def _voucher(i: int, amount: int = 100, day: str = DAY, account: str = "费用") -> Row:
    return _seal(
        {
            "book": "甲",
            "id": i,
            "source": f"demo:{i}",
            "number": f"记-{i}",
            "day": day,
            "lines": [
                {"account": account, "kind": "费用", "debit": amount, "credit": 0},
                {"account": "存款", "kind": "资产", "debit": 0, "credit": amount},
            ],
        }
    )


def _run(amounts: list[int], **context: Any) -> Row:
    rows = [_voucher(i + 1, amount) for i, amount in enumerate(amounts)]
    return smart_audit({MONTH: rows}, MONTH, MONTH, context=context)


def _evidence(result: Row, code: str) -> list[Row]:
    return [f["evidence"] for f in result["findings"] if f["code"] == code]


def test_real_verified_history_and_closed_interval() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        journal_store.init_journal(db)
        journal_controls.init_journal_controls(db)
        for i, day in enumerate(("2025-12-31", "2026-01-31", "2026-02-01"), 1):
            v = _voucher(i, i, day)
            journal_store.post_voucher(db, "甲", day, v["number"], v["lines"], v["source"])
            digest = journal_store._hash(journal_store.vouchers(db, "甲", day[:7]))
            journal_controls.record_journal(db, "甲", day[:7], digest, "甲", "maker", "post")
        history = verified_history(db, "甲")
    result = smart_audit(history, "2025-12", MONTH)
    assert result["summary"]["book"] == "甲"
    assert result["summary"]["vouchers"] == result["benford"]["sample"] == 2
    assert result["lof"]["scored"] == result["spc"]["scored"] == 0
    assert result["findings"] == []
    assert smart_audit({}, MONTH, MONTH)["summary"]["vouchers"] == 0


def test_duplicate_lines_vouchers_and_offset() -> None:
    a, b = _voucher(1), _voucher(2)
    b["lines"].reverse()
    c = _voucher(3, 200)
    c["lines"][0]["debit"] = 100
    c["lines"].append(c["lines"][0].copy())
    d = _voucher(4, 150)
    d["lines"][1]["credit"] = 50
    d["lines"].append({"account": "费用", "kind": "费用", "debit": 0, "credit": 100})
    result = smart_audit({MONTH: [a, _seal(b), _seal(c), _seal(d)]}, MONTH, MONTH)
    assert _evidence(result, "DUPLICATE_VOUCHER")[0]["voucher_ids"] == [1, 2]
    assert _evidence(result, "DUPLICATE_LINE")[0]["count"] == 2
    assert _evidence(result, "BOTH_SIDES")[0]["voucher_id"] == 4
    assert result["summary"]["observations"] == 4


def _reference_lof(xs: list[int], k: int) -> list[float]:
    # 小样本独立穷举，用每对凭证的距离复算（保留并列邻居）。
    matrix = [[abs(x - y) for y in xs] for x in xs]
    radii = [sorted(distances)[k] for distances in matrix]
    peers = [
        [j for j, d in enumerate(row) if i != j and d <= radii[i]] for i, row in enumerate(matrix)
    ]
    densities = [
        len(group) / sum(max(1, radii[j], matrix[i][j]) for j in group)
        for i, group in enumerate(peers)
    ]
    return [
        round(math.fsum(densities[j] for j in group) / len(group) / densities[i], 6)
        for i, group in enumerate(peers)
    ]


def test_lof_matches_all_pairs_including_ties() -> None:
    amounts = [100, 101, 101, 102, 98, 102, 97, 98, 99, 99, 100, 102, 106, 3500, 10001]
    result = _run(amounts)
    reference = _reference_lof(amounts, result["lof"]["k"])
    actual = {e["voucher_id"]: e["score"] for e in _evidence(result, "LOF")}
    assert actual == {i: score for i, score in enumerate(reference, 1) if score >= 2}
    assert len(amounts) in actual
    assert result["lof"]["scored"] == len(amounts)


def test_spc_exact_to_one_fen_and_no_lookahead() -> None:
    value = 2**60
    amounts = [value] * 20 + [value + 1]
    result = _run(amounts)
    control = _evidence(result, "SPC")[0]
    assert control["lower_fen"] == control["upper_fen"] == value
    assert control["amount_fen"] == value + 1
    assert control["baseline_ids"] == list(range(1, 21))
    assert control in _evidence(_run(amounts + [15000]), "SPC")


def test_statistics_group_by_debit_account() -> None:
    amounts = [100, 102] * 10 + [300]
    rows = [_voucher(i, n) for i, n in enumerate(amounts, 1)] + [_voucher(22, 900, account="差旅")]
    result = smart_audit({MONTH: rows}, MONTH, MONTH)
    assert result["lof"]["skipped_small_or_constant"] == 1
    assert result["spc"]["scored"] == 1
    item = _evidence(result, "SPC")[0]
    assert item["lower_fen"] == 98 and item["upper_fen"] == 104
    assert item["voucher_id"] == 21


@pytest.mark.parametrize(
    "amounts",
    [[1], [50] * 201, list(range(1, 205)), list(range(900, 1100)), [7] * 50 + list(range(1, 101))],
)
def test_benford_skips_ineligible_data(amounts: list[int]) -> None:
    info = _run(amounts)["benford"]
    assert not info["applicable"] and info["reason"] and "mad" not in info


def test_benford_counts_each_voucher_once() -> None:
    amounts = [1, 10] + list(range(1000, 1198))
    result = _run(amounts)
    info = result["benford"]
    assert info["applicable"] and info["counts"] == [200] + [0] * 8
    assert _evidence(result, "BENFORD")[0]["mad"] == info["mad"]
    disabled = _run(amounts, benford_natural=False)
    assert not disabled["benford"]["applicable"] and not _evidence(disabled, "BENFORD")


def _party(key: str, kind: str = "supplier", **more: Any) -> Row:
    return {"id": key, "name": f"供应商{key}", "kind": kind, **more}


def _flow(key: str, payer: str, receiver: str, amount: int = 103) -> Row:
    return {"id": key, "day": DAY, "from": payer, "to": receiver, "amount_fen": amount}


def _context() -> Row:
    parties = [
        _party("s1", name="华东精密设备", owner="脱敏控制人"),
        _party("s2", name="华东精密设各", bank="银行别名"),
        _party("c", "customer", owner="脱敏控制人", bank="银行别名"),
        _party("x", "company"),
    ]
    invoices = [
        {"id": str(i), "number": num, "party": "s1", "day": DAY, "amount_fen": amount}
        for i, (num, amount) in enumerate(
            [("ＡＢ-１２３４", 205), ("ab1234", 205), ("ab1243", 205), ("ab1235", 207)]
        )
    ]
    transfers = [
        _flow("1", "s1", "c"),
        _flow("2", "s1", "c"),
        _flow("3", "c", "s2"),
        _flow("4", "s2", "s1"),
        _flow("5", "s2", "x"),
        _flow("6", "x", "x"),
        dict(_flow("7", "x", "s1"), day="2026-02-01"),
    ]
    return {"parties": parties, "invoices": invoices, "transfers": transfers}


def test_fuzzy_and_related_transactions_and_cycle() -> None:
    result = _run([], **_context())
    assert _evidence(result, "DUPLICATE_INVOICE")[0]["ids"] == ["0", "1"]
    assert [e["ids"] for e in _evidence(result, "FUZZY_INVOICE")] == [["0", "2"]]
    assert _evidence(result, "FUZZY_SUPPLIER")[0]["ids"] == ["s1", "s2"]
    assert _evidence(result, "SHARED_OWNER")[0]["parties"] == ["c", "s1"]
    assert _evidence(result, "SHARED_BANK")[0]["parties"] == ["c", "s2"]
    related = _evidence(result, "RELATED_TRANSFER")
    assert len(related) == 2
    assert next(r for r in related if r["from"] == "s1")["amount_fen"] == 206
    assert result["graph"]["cycles"] == [["c", "s1", "s2"]]
    assert _evidence(result, "FUND_CYCLE")[0]["transfer_ids"] == ["1", "2", "3", "4"]
    assert _evidence(result, "SELF_TRANSFER")[0]["transfer_ids"] == ["6"]
    assert result["summary"]["transfers"] == 6
    text = json.dumps(result, ensure_ascii=False, allow_nan=False)
    assert "银行别名" not in text and "脱敏控制人" not in text


def test_clustering_by_behavior_and_kind() -> None:
    parties = [_party(str(i)) for i in range(4)] + [_party("x", "customer")]
    flows = [_flow(str(i), str(i), "x", value) for i, value in enumerate([10, 11, 9000, 9001])]
    groups = _run([], parties=parties, transfers=flows)["clusters"]
    suppliers = [g for g in groups if g["kind"] == "supplier"]
    assert sorted(g["members"] for g in suppliers) == [["0", "1"], ["2", "3"]]
    assert sorted(g["totals"]["sent_fen"] for g in suppliers) == [21, 18001]


def test_stable_evidence_ids_and_json_under_permutation() -> None:
    ctx = _context()
    rows = [_voucher(i, 100 if i < 23 else 12000) for i in range(1, 24)]
    original = deepcopy((rows, ctx))
    result = smart_audit({MONTH: rows}, MONTH, MONTH, context=ctx)
    assert original == (rows, ctx)
    for collection in ctx.values():
        collection.reverse()
    rows.reverse()
    assert result == smart_audit({MONTH: rows}, MONTH, MONTH, context=ctx)
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    ids = [row["id"] for row in result["findings"]]
    assert len(set(ids)) == len(ids) == result["summary"]["finding_count"]
    assert all(isinstance(key, str) and len(key) == 64 for key in ids)
    assert all(row["evidence"] and row["explanation"] for row in result["findings"])


@pytest.mark.parametrize("value", [True, 1.5, "100", -5, 0, 2**63])
def test_strict_amounts(value: Any) -> None:
    for section in ("invoices", "transfers"):
        ctx = _context()
        ctx[section][0]["amount_fen"] = value
        with pytest.raises(ValueError):
            _run([], **ctx)
    with pytest.raises(ValueError):
        _run([value])


@pytest.mark.parametrize("section", ["parties", "invoices", "transfers"])
def test_duplicate_ids(section: str) -> None:
    ctx = _context()
    ctx[section].append(ctx[section][0])
    with pytest.raises(ValueError, match="重复"):
        _run([], **ctx)


def test_reject_invalid_histories_and_references() -> None:
    for rows in (
        [_voucher(1)] * 2,
        [_voucher(1), _seal(dict(_voucher(2), book="乙"))],
        [dict(_voucher(1), digest="bad")],
        [_voucher(1, day="2026-02-01")],
    ):
        with pytest.raises(ValueError):
            smart_audit({MONTH: rows}, MONTH, MONTH)
    with pytest.raises(ValueError):
        smart_audit({}, "2026-02", MONTH)
    with pytest.raises(ValueError):
        _run([], transfers=[_flow("1", "a", "b")])
    with pytest.raises(ValueError):
        _run([], parties=[_party("a", name="!!!")])
    with pytest.raises(ValueError):
        _run([], unknown=True)
    with pytest.raises(ValueError):
        _run([], benford_natural=1)


def test_large_input_limits_and_non_recursive_graph() -> None:
    with pytest.raises(ValueError, match="十万"):
        smart_audit({MONTH: [_voucher(1)] * 100_001}, MONTH, MONTH)
    with pytest.raises(ValueError, match="一万"):
        _run([], parties=[_party("a")] * 10_001)
    n = 1500
    parties = [_party(str(i), "customer") for i in range(n)]
    transfers = [_flow(str(i), str(i), str(i + 1)) for i in range(n - 1)]
    assert not _run([], parties=parties, transfers=transfers)["graph"]["cycles"]
    transfers.append(_flow("last", str(n - 1), "0"))
    assert len(_run([], parties=parties, transfers=transfers)["graph"]["cycles"][0]) == n


def test_many_ties_are_weighted_once_each() -> None:
    out = _run([1000] * 2500 + [1_000_000])
    item = _evidence(out, "LOF")[0]
    assert item["voucher_id"] == 2501
    assert item["neighbors"] == [{"amount_fen": 1000, "count": 2500}]
