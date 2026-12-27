"""缩小规模走一遍正式的财务负载演练，避免 CI 每次都写百万张凭证。"""

from importlib import import_module
from pathlib import Path

import pytest

from warden_agent.finance.journal_service import Journal
from warden_agent.finance.workflow import init_book, open_payroll

scale = import_module("scripts.finance_scale")


@pytest.mark.parametrize(("count", "batch", "books"), [(1, 10, 1), (17, 6, 3), (60, 30, 2)])
def test_end_to_end(count: int, batch: int, books: int) -> None:
    result = scale.exercise(count, batch)
    assert result["完整性"] == "通过"
    assert result["账套数"] == result["风险事件"] == books
    assert result["凭证数"] == count
    assert result["分录数"] == count * 2
    total = sum(range(10000, 10000 + count))
    assert result["借方合计分"] == result["贷方合计分"] == total
    assert result["重复导入新增"] == 0
    assert result["冲突整批回滚"] is True
    assert result["数据库字节"] > 0
    assert result["点查次数"] == count
    assert result["每秒导入凭证"] > 0
    assert result["进程峰值驻留MiB"] > 0


@pytest.mark.parametrize(("count", "batch"), [(0, 1), (1, -1), (True, 1), (1, False)])
def test_invalid_configuration(count: int, batch: int) -> None:
    with pytest.raises(ValueError, match="正整数"):
        scale.exercise(count, batch)


def test_independent_audit_detects_balanced_but_wrong_figure(tmp_path: Path) -> None:
    db, keys = tmp_path / "ledger.db", tmp_path / "keys"
    init_book(db, scale._book(0), keys, "甲", "乙", "丙")
    csv = tmp_path / "balanced.csv"
    csv.write_text(scale._HEADER + scale._lines(0, 1), encoding="utf-8")
    with open_payroll(db, scale._book(0), keys / "maker.key") as desk:
        assert Journal(desk).import_journal(csv)["新增凭证数"] == 1
    with pytest.raises(ValueError, match="与模拟流水不一致"):
        scale._audit(db, 1, 1)
