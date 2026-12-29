"""使用独立本地账套、虚构合同及实际归档链检验压力情景与滚动预算。"""

from contextlib import AbstractContextManager
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance.books_service import BooksService
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.scenarios import budget_compare, scenarios
from warden_agent.finance.tables import CsvUpload
from warden_agent.finance.workflow import Payroll, init_book, open_payroll

type Data = dict[str, Any]

BOOK = "演示单位"
AUG, SEP, OCT = "2026-08", "2026-09", "2026-10"


@pytest.fixture
def local(tmp_path: Path) -> Path:
    init_book(tmp_path / "local.db", BOOK, tmp_path / "keys", "制单甲", "复核乙", "审计丙")
    return tmp_path


def _open(local: Path, role: str = "maker") -> AbstractContextManager[Payroll]:
    return open_payroll(local / "local.db", BOOK, local / "keys" / f"{role}.key")


def _post(desk: Payroll, month: str, *, collection: str = "10") -> None:
    rows = (
        "日期,凭证号,科目,类别,借方,贷方\n"
        f"{month}-01,收,银行存款,资产,{collection},\n"
        f"{month}-01,收,服务收入,收入,,{collection}\n"
        f"{month}-02,支,办公费,费用,6,\n"
        f"{month}-02,支,银行存款,资产,,6\n"
    )
    Journal(desk).import_journal(CsvUpload(rows.encode()))


def _budget(local: Path, events: list[Data], day: str) -> int:
    config = {"events": events}
    with _open(local) as desk:
        preview = BooksService(desk).transact("budget", config, day, "preview")
        digest = preview["摘要"]
    if preview["规则结论"] == "review":
        with _open(local, "reviewer") as reviewer:
            BooksService(reviewer).transact("budget", config, day, "review", expected=digest)
    with _open(local) as desk:
        saved = BooksService(desk).transact("budget", config, day, "confirm", expected=digest)
    return int(saved["档案序号"])


def _event(key: str, action: str, day: str, amount: int, period: str = SEP, **extra: str) -> Data:
    return {
        "id": key,
        "day": day,
        "department": "销售部",
        "account": "办公费",
        "period": period,
        "amount_fen": amount,
        "type": action,
        **extra,
    }


def test_cash_stress_timing_backtest_and_no_writes(local: Path) -> None:
    config: Data = {
        "delay_bps": 10000,
        "reserve_fen": 1000,
        "contracts": [
            {
                "id": "HT",
                "month": OCT,
                "revenue": 300,
                "cost": 100,
                "collection": 200,
                "payment": 40,
            }
        ],
    }
    original = deepcopy(config)
    with _open(local) as desk:
        _post(desk, AUG)
        _post(desk, SEP)
    with _open(local, "auditor") as desk:
        changes = desk.db.total_changes
        result = scenarios(desk, AUG, SEP, config)
        assert desk.db.total_changes == changes
        baseline = scenarios(desk, AUG, SEP, {})
    assert config == original
    assert result["账套"] == BOOK and result["回测月数"] == 1
    assert result["期初现金"] == 800
    groups = {g["名称"]: g for g in result["情景"]}
    base, late, cost, stress = [groups[k] for k in ("基准", "回款延迟", "成本上升", "叠加压力")]
    assert [r["期末现金"] for r in base["月度"]] == [1360, 1760, 2160]
    assert [r["期末现金"] for r in late["月度"]] == [160, 760, 1160]
    assert [r["期末现金"] for r in cost["月度"]] == [1290, 1630, 1970]
    assert [r["期末现金"] for r in stress["月度"]] == [90, 630, 970]
    assert stress["最大缺口"] == 910 and stress["最低现金"] == 90
    assert stress["窗口外回款"] == 1000 and stress["月度"][1]["前期到账"] == 1200
    assert stress["月度"][2]["较基准现金差额"] == -1190
    assert stress["月度"][0]["收入"] == 1300 and stress["月度"][0]["成本"] == 770
    assert stress["成本回测平均绝对误差"] == 60
    assert stress["现金回测平均绝对误差"] == 1060
    assert base["现金回测平均绝对误差"] == 0
    assert base["逐月绝对误差"] == baseline["情景"][0]["逐月绝对误差"]


def test_cash_receipts_ignore_borrowing_and_internal_transfer(local: Path) -> None:
    rows = (
        "日期,凭证号,科目,类别,借方,贷方\n"
        "2026-09-03,收,银行存款,资产,8.01,\n"
        "2026-09-03,收,应收账款,资产,,8.01\n"
        "2026-09-03,借,银行存款,资产,100,\n"
        "2026-09-03,借,短期借款,负债,,100\n"
        "2026-09-03,提,库存现金,资产,10,\n"
        "2026-09-03,提,银行存款,资产,,10\n"
    )
    with _open(local) as desk:
        Journal(desk).import_journal(CsvUpload(rows.encode()))
        result = scenarios(desk, SEP, SEP, {"horizon": 2, "delay_months": 2})
        neutral = scenarios(desk, SEP, SEP, {"delay_months": 0, "cost_bps": 0})
    base, late = result["情景"][:2]
    assert base["月度"][0]["现金净流量"] == 10801
    assert late["窗口外回款"] == 802
    assert late["月度"][0]["本期延后"] == 401
    assert late["现金回测平均绝对误差"] is None and not late["逐月绝对误差"]
    assert len({r["期末现金"] for r in neutral["情景"]}) == 1


def test_seasonal_cash_and_historical_cutoff(local: Path) -> None:
    with _open(local) as desk:
        _post(desk, AUG, collection="8")
        _post(desk, SEP, collection="12")
        config = {"season": 2, "delay_bps": 10000}
        expected = scenarios(desk, AUG, SEP, config)
        _post(desk, OCT, collection="999")
        assert expected == scenarios(desk, AUG, SEP, config)
    assert [r["本期延后"] for r in expected["情景"][1]["月度"]] == [900, 1100, 900]


@pytest.mark.parametrize(
    "config",
    [
        {"delay_months": -1},
        {"delay_bps": 10001},
        {"delay_bps": True},
        {"reserve_fen": -1},
        {"cost_bps": 1.5},
        {"unknown": 1},
        {"window": 0},
        {"cash_accounts": ["服务收入"]},
        {"contracts": [{"id": "X", "month": SEP, "collection": 1}]},
    ],
)
def test_invalid_assumptions(local: Path, config: Data) -> None:
    with _open(local) as desk:
        _post(desk, SEP)
        with pytest.raises(ValueError):
            scenarios(desk, SEP, SEP, config)


def test_missing_data_and_single_budget_version(local: Path) -> None:
    with _open(local) as desk:
        missing = budget_compare(desk, SEP, SEP)
        assert not missing["明细"] and missing["汇总"]["预算"] is None and missing["提示"]
        assert not scenarios(desk, SEP, SEP, {})["情景"]
        with pytest.raises(ValueError):
            budget_compare(desk, SEP, AUG)
        with pytest.raises(ValueError):
            scenarios(desk, SEP, AUG, {})
    first = _budget(local, [_event("A", "set", SEP + "-01", 0)], SEP + "-01")
    with _open(local) as desk:
        one = budget_compare(desk, SEP, SEP)
        assert not budget_compare(desk, OCT, OCT)["明细"]
    assert one["本版序号"] == first and one["上版序号"] is None
    assert one["汇总"]["预算"] == 0 and one["汇总"]["预算变动"] is None
    assert one["版本数"] == 1 and one["提示"]


def test_budget_revision_reservation_execution_and_cutoff(local: Path) -> None:
    events = [_event("B", "set", SEP + "-01", 5000), _event("C", "set", SEP + "-01", 1000, OCT)]
    first = _budget(local, events, SEP + "-01")
    with _open(local) as desk:
        _post(desk, SEP)
    events.extend(
        [
            _event("A", "adjust", SEP + "-03", 1000, to_period=OCT),
            _event("R", "reserve", SEP + "-04", 900),
            _event("X", "execute", SEP + "-05", 600, reservation_id="R", voucher=SEP + "/支"),
        ]
    )
    second = _budget(local, events, SEP + "-06")
    with _open(local) as desk:
        expected = budget_compare(desk, SEP, SEP)
        _post(desk, OCT)
    events.append(_event("L", "release", OCT + "-03", 300, reservation_id="R"))
    third = _budget(local, events, OCT + "-04")
    with _open(local, "reviewer") as desk:
        changes = desk.db.total_changes
        assert budget_compare(desk, SEP, SEP) == expected
        combined = budget_compare(desk, SEP, OCT)
        assert desk.db.total_changes == changes
    assert (expected["本版序号"], expected["上版序号"]) == (second, first)
    assert expected["版本数"] == 2
    row = expected["明细"][0]
    assert row["上版预算"] == 5000 and row["预算"] == 4000 and row["预算变动"] == -1000
    assert row["上版执行"] == 0 and row["执行"] == row["执行变动"] == 600
    assert row["占用"] == 300 and row["执行差异"] == 3400 and row["可用"] == 3100
    assert (combined["本版序号"], combined["上版序号"]) == (third, second)
    assert [r["预算"] for r in combined["明细"]] == [4000, 2000]
    assert combined["汇总"]["可用"] == combined["汇总"]["执行差异"] == 5400
    assert combined["汇总"]["占用"] == combined["汇总"]["执行变动"] == 0


def test_archive_and_voucher_tampering_rejected(local: Path) -> None:
    with _open(local) as desk:
        _post(desk, SEP)
    seq = _budget(local, [_event("A", "set", SEP + "-03", 800)], SEP + "-03")
    with _open(local) as desk:
        desk.db.execute("SAVEPOINT damage")
        desk.db.execute("DELETE FROM finance_book_archives WHERE book=? AND seq=?", (BOOK, seq))
        with pytest.raises(ValueError, match="档案"):
            budget_compare(desk, SEP, SEP)
        with pytest.raises(ValueError, match="档案"):
            scenarios(desk, SEP, SEP, {})
        desk.db.execute("ROLLBACK TO damage")
        desk.db.execute("UPDATE finance_vouchers SET digest='' WHERE book=?", (BOOK,))
        with pytest.raises(ValueError, match="凭证"):
            scenarios(desk, SEP, SEP, {})
        with pytest.raises(ValueError, match="凭证"):
            budget_compare(desk, SEP, SEP)
        desk.db.execute("ROLLBACK TO damage")
        desk.db.execute("RELEASE damage")
