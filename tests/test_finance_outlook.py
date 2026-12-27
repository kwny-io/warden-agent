"""核验滚动预测的时间边界、现金口径和回测隔离。"""

import sqlite3
from contextlib import closing
from copy import deepcopy
from typing import Any

import pytest

from warden_agent.finance import journal_controls as controls
from warden_agent.finance import journal_store as store
from warden_agent.finance.ledger_extensions import correction_plan
from warden_agent.finance.outlook import outlook
from warden_agent.finance.verified_history import History, verified_history

type Data = dict[str, Any]

KINDS = {
    "银行存款": "资产",
    "库存现金": "资产",
    "资本": "权益",
    "服务收入": "收入",
    "主营业务成本": "费用",
    "生产成本": "成本",
    "应收账款": "资产",
}


def _entry(
    key: int,
    month: str,
    amount: int,
    dr: str = "银行存款",
    cr: str = "服务收入",
    source: str | None = None,
) -> Data:
    day = month + "-03"
    number = str(key)
    source = source or f"manual:{key}"
    lines = [
        {"account": dr, "kind": KINDS[dr], "debit": amount, "credit": 0},
        {"account": cr, "kind": KINDS[cr], "debit": 0, "credit": amount},
    ]
    return {
        "book": "甲",
        "day": day,
        "id": key,
        "number": number,
        "lines": lines,
        "source": source,
        "digest": store._hash(["甲", day, number, lines, source]),
    }


def _post(db: sqlite3.Connection, item: Data) -> History:
    store.post_voucher(db, "甲", item["day"], item["number"], item["lines"], item["source"])
    month = item["day"][:7]
    digest = store._hash(store.vouchers(db, "甲", month))
    controls.record_journal(db, "甲", month, digest, "制单", "maker", "post")
    return verified_history(db, "甲")


def _months(*amounts: int) -> History:
    return {f"2026-{i:02d}": [_entry(i, f"2026-{i:02d}", x)] for i, x in enumerate(amounts, 1)}


def test_actual_books_exclude_opening_and_closes() -> None:
    month = "2025-12"
    with closing(sqlite3.connect(":memory:")) as db:
        store.init_journal(db)
        controls.init_journal_controls(db)
        _post(db, _entry(1, month, 1000, cr="资本", source="opening:initial"))
        _post(db, _entry(2, month, 300))
        _post(db, _entry(3, month, 400, dr="应收账款"))
        _post(db, _entry(4, month, 106, "主营业务成本", "银行存款"))
        _post(db, _entry(5, month, 90, "生产成本", "银行存款"))
        history = _post(db, _entry(6, month, 30, "库存现金", "银行存款"))
        result = outlook(history, month, month)
        for action in ("period_close", "year_close"):
            plan = correction_plan(history, {"action": action}, "2025-12-31")
            history = _post(db, plan["entries"][0])
        assert result == outlook(history, month, month)
    actual = result["历史月度"][0]
    assert actual["收入"] == 700 and actual["成本"] == 106
    assert actual["在产成本净变动"] == 90
    assert actual["现金净流量"] == 104 and actual["期末现金"] == 1104
    assert actual["业务凭证数"] == 5
    assert result["预测月度"][0]["月份"] == "2026-01"
    assert result["预测月度"][0]["期末现金"] == 1208
    assert result["滚动回测"]["回测月数"] == 0
    assert result["滚动回测"]["指标"]["收入"]["平均绝对误差"] is None


def test_seasonal_rolling_and_no_lookahead() -> None:
    history = _months(100, 300, 500, 700)
    config = {"season": 2, "window": 2}
    result = outlook(history, "2026-01", "2026-04", config=config)
    forecasts = result["预测月度"]
    assert [r["收入"] for r in forecasts] == [550, 650, 550]
    assert [r["季节参照"] for r in forecasts] == ["2026-03", "2026-04", "2026-03"]
    check = result["滚动回测"]
    assert [r["基线"]["收入"] for r in check["逐月"]] == [100, 150, 350]
    assert [r["训练截至"] for r in check["逐月"]] == ["2026-01", "2026-02", "2026-03"]
    assert check["指标"]["收入"] == {"平均绝对误差": 300, "加权绝对百分比误差基点": 6000}
    assert check["指标"]["成本"]["加权绝对百分比误差基点"] is None
    changed = _months(100, 300, 500, 800_000_000)
    second = outlook(changed, "2026-01", "2026-04", config=config)
    assert second["滚动回测"]["逐月"][-1]["基线"] == check["逐月"][-1]["基线"]
    assert outlook(history, "2026-01", "2026-03") == outlook(changed, "2026-01", "2026-03")


def test_future_contract_revenue_and_installments() -> None:
    history = _months(100, 300)
    contracts = [
        {"id": "HT", "month": "2026-04", "collection": 900},
        {
            "id": "HT",
            "month": "2026-03",
            "revenue": 1200,
            "collection": 300,
            "cost": 800,
            "payment": 150,
        },
    ]
    before = deepcopy(contracts)
    result = outlook(history, "2026-01", "2026-02", config={"contracts": contracts})
    plain = outlook(history, "2026-01", "2026-02")
    assert contracts == before
    assert result["滚动回测"] == plain["滚动回测"]
    first, second, third = result["预测月度"]
    assert [row["基线"] for row in result["预测月度"]] == [row["基线"] for row in plain["预测月度"]]
    assert first["收入"] == 1400 and first["成本"] == 800
    assert first["现金净流量"] == 350 and first["期末现金"] == 750
    assert second["收入"] == 200 and second["现金净流量"] == 1100
    assert third["期末现金"] == 2050


def test_missing_month_reversal_and_cutoff() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        store.init_journal(db)
        controls.init_journal_controls(db)
        first = _post(db, _entry(1, "2026-01", 301))
        plan = correction_plan(
            first, {"action": "reverse", "voucher": 1, "reason": "误录"}, "2026-03-02"
        )
        history = _post(db, plan["entries"][0])
    result = outlook(history, "2026-02", "2026-03", config={"season": 0})
    gap, reverse = result["历史月度"]
    assert gap["期末现金"] == 301 and gap["现金净流量"] == 0
    assert reverse["收入"] == reverse["现金净流量"] == -301
    assert reverse["期末现金"] == 0
    assert result["预测月度"][0]["收入"] == -151
    assert any("零发生额" in note for note in result["提示"])
    assert any("缺口" in note for note in result["提示"])


def test_full_year_seasonality_and_precision() -> None:
    big = 2**60
    history = _months(*(big + i for i in range(12)))
    rows = outlook(history, "2026-01", "2026-12")["预测月度"]
    assert rows[0]["收入"] == big + 5
    assert rows[1]["收入"] == big + 6
    assert rows[2]["季节参照"] == "2026-03"


@pytest.mark.parametrize(
    "config",
    [
        {"other": 1},
        {"window": 0},
        {"season": -1},
        {"horizon": True},
        {"horizon": 500000},
        {"cash_accounts": ["服务收入"]},
        {"cash_accounts": ["银行存款", "银行存款"]},
        {"cash_accounts": ["不存在"]},
        {"contracts": {}},
        {"contracts": [{"id": "a", "month": "2026-02", "cost": False}]},
        {"contracts": [{"id": "a", "month": "2026-02", "payment": -1}]},
        {"contracts": [{"id": "a", "month": "2026-02", "extra": 1}]},
        {"contracts": [{"id": "a", "month": "2026-02", "collection": 0}]},
        {"contracts": [{"id": "a", "month": "2026-01", "collection": 1}]},
        {"contracts": [{"id": "a", "month": "2026-05", "collection": 1}]},
        {"contracts": [{"id": "a", "month": "2026-02", "collection": 1}] * 2},
    ],
)
def test_bad_options(config: Data) -> None:
    with pytest.raises(ValueError):
        outlook(_months(110), "2026-01", "2026-01", config=config)


def test_invalid_history() -> None:
    with pytest.raises(ValueError):
        outlook({}, "2026-01", "2026-02")
    with pytest.raises(ValueError):
        outlook(_months(300), "2026-02", "2026-03")
    history = _months(100, 200)
    history["2026-01"][0]["digest"] = ""
    with pytest.raises(ValueError, match="摘要"):
        outlook(history, "2026-01", "2026-02")
