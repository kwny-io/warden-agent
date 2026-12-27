"""只用模拟凭证验证本月筛查、历史回测和压力情景。"""

import json
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance.insights import forecast, screen

type Record = dict[str, Any]
PREV, NOW, NEXT = "2026-11", "2026-12", "2027-01"
BANK = "银行存款"


def _line(name: str, kind: str, amount: int) -> Record:
    return {"account": name, "kind": kind, "debit": max(0, amount), "credit": max(0, -amount)}


def _v(month: str, key: int, *parts: int) -> Record:
    return {
        "id": key,
        "day": month + "-08",
        "book": "甲",
        "source": "敏感来源",
        "lines": [_line("差旅费", "费用", p) for p in parts] + [_line(BANK, "资产", -sum(parts))],
    }


def test_history_only_and_order_independent() -> None:
    before = [_v(PREV, i, 10000 + i) for i in range(1, 140)]
    now = [_v(NOW, 201, 10070), _v(NOW, 202, 300000, 700000)]
    history = {PREV: before, NOW: now}
    saved = deepcopy(history)
    result = screen(history, NOW)
    assert history == saved
    assert result["分组"][0]["历史样本数"] == 139
    assert result["汇总"]["已评分数"] == 2
    risk = next(i for i in result["待复核"] if i["voucher_id"] == 202)
    assert risk["金额"] == "10000.00" and 0 < risk["异常分"] <= 1
    assert "敏感来源" not in json.dumps(result, ensure_ascii=False)
    assert result == screen({NEXT: [{}], NOW: now[::-1], PREV: before[::-1]}, NOW)
    solo = screen({PREV: before, NOW: now[1:]}, NOW)
    assert risk in solo["待复核"]


def test_forest_flags_rare_value_inside_observed_range() -> None:
    past = [_v(PREV, n, 100) for n in range(1, 16)] + [_v(PREV, 16, 10000)]
    result = screen({PREV: past, NOW: [_v(NOW, 17, 9999), _v(NOW, 18, 100)]}, NOW)
    (issue,) = result["待复核"]
    assert issue["code"] == "ISOLATION_FOREST" and issue["voucher_id"] == 17
    assert issue["异常分"] >= result["汇总"]["抽查阈值"]


def test_small_and_constant_groups() -> None:
    history = {PREV: [_v(PREV, i, 50, 50) for i in range(1, 16)], NOW: [_v(NOW, 31, 101)]}
    result = screen(history, NOW)
    assert "不足16" in result["分组"][0]["状态"]
    assert not result["待复核"]
    history[PREV].append(_v(PREV, 16, 100))
    history[NOW].append(_v(NOW, 32, 100))
    (issue,) = screen(history, NOW)["待复核"]
    assert issue["code"] == "FLAT_SHIFT" and issue["voucher_id"] == 31
    assert issue["历史定额"] == "1.00"


def test_duplicate_signatures_preserve_line_multiplicity() -> None:
    rows = [_v(NOW, i, 10, 10, 20, 20) for i in (1, 2, 3)]
    rows[1]["lines"].reverse()
    rows[2]["day"] = NOW + "-09"
    rows.append(_v(NOW, 4, 60))
    result = screen({NOW: rows}, NOW)
    issues = result["待复核"]
    keys = {(i["code"], i["voucher_id"], i["account"]) for i in issues}
    assert len(issues) == len(keys) == 5
    assert {n for code, n, _ in keys if code == "DUPLICATE_VOUCHER"} == {1, 2}
    assert all(i["问题"] for i in issues)
    assert result == screen({NOW: rows[::-1]}, NOW)


def _cash(*inflows: int, out: int = 10000) -> dict[str, list[Record]]:
    history = {}
    for i, value in enumerate(inflows):
        month = f"2026-{13 - len(inflows) + i:02d}"
        sale = _v(month, i * 2 + 1, 1)
        sale["lines"] = [_line(BANK, "资产", value), _line("销售", "收入", -value)]
        history[month] = [sale, _v(month, i * 2 + 2, out)]
    return history


def test_cash_balance_stress_and_no_future_leakage() -> None:
    history = _cash(10000, 10000, 10000)
    result = forecast(history, NOW, BANK, 1500)
    assert result["汇总"]["逐月回测次数"] == 0
    assert result["汇总"]["净流量平均绝对误差"] == "无回测月份"
    assert [r["预测月"] for r in result["基准"]] == [NEXT, "2027-02", "2027-03"]
    assert [r["期末"] for r in result["基准"]] == ["15.00"] * 3
    assert [r["期末"] for r in result["压力"]] == ["-5.00", "-25.00", "-45.00"]
    assert result["压力"][0]["流入"] == "90.00"
    assert result["压力"][0]["流出"] == "110.00"
    assert result["待复核"][0]["缺口"] == "5.00"
    assert forecast({NEXT: [{}], **history}, NOW, BANK, 1500) == result


def test_walk_forward_errors_and_rounding() -> None:
    # 仅用此前三月，第四月预测 14 元、实际 30 元，第五月预测 23 元、实际 20 元。
    result = forecast(_cash(600, 1200, 1800, 3000, 2000, out=5), NOW, BANK, 0)
    assert result["汇总"]["逐月回测次数"] == 2
    assert result["汇总"]["净流量平均绝对误差"] == "9.50"
    assert result["基准"][0]["流入"] == "23.00"
    assert result["压力"][0]["流出"] == "0.06"


@pytest.mark.parametrize("case", ["short", "gap", "missing", "absent", "cutoff"])
def test_missing_cash_history(case: str) -> None:
    history = _cash(1, 2) if case == "short" else _cash(1, 2, 3, 4)
    if case == "gap":
        del history[PREV]
    if case == "missing":
        history[PREV] = []
    if case == "cutoff":
        del history[NOW]
    result = forecast(history, NOW, "未登记账户" if case == "absent" else BANK, 0)
    assert not result["基准"] and not result["压力"] and result["待复核"]


def test_reject_invalid_inputs() -> None:
    history = _cash(100, 200, 300)
    with pytest.raises(ValueError, match="资产"):
        forecast(history, NOW, "差旅费", 1)
    with pytest.raises(ValueError, match="整数分"):
        forecast(history, NOW, BANK, True)
    with pytest.raises(ValueError, match="月份"):
        screen(history, "2026-13")
    history[NOW][0]["book"] = "乙"
    with pytest.raises(ValueError, match="账套"):
        screen(history, NOW)
