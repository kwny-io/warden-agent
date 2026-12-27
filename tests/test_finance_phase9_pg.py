"""在 SQLite 临时账套和指定 PostgreSQL 随机模式上运行相同的制单复核链。"""

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

import pytest

from warden_agent.finance.books_service import BooksService
from warden_agent.finance.journal_store import vouchers
from warden_agent.finance.pg_finance import PgFinance
from warden_agent.finance.tables import CsvUpload
from warden_agent.finance.workflow import authenticate, init_book, open_payroll

type Data = dict[str, Any]
BOOK = "管理会计交叉验收"
EXAMPLES = Path(__file__).parents[1] / "src/warden_agent/finance/examples"


@dataclass
class _Books:
    path: Path
    keys: Path
    pg: PgFinance | None = None

    @contextmanager
    def session(self, role: str = "maker") -> Iterator[BooksService]:
        key = self.keys / f"{role}.key"
        if self.pg is None:
            with open_payroll(self.path, BOOK, key) as desk:
                yield BooksService(desk)
        else:
            with self.pg.transaction([BOOK]) as db:
                yield BooksService(
                    authenticate(cast(sqlite3.Connection, db), BOOK, key.read_bytes())
                )

    def submit(self, kind: str, config: Data, day: str, *, review: bool = True) -> Data:
        with self.session() as svc:
            preview = svc.transact(kind, config, day, "preview")
        digest = preview["摘要"]
        if review:
            assert preview["规则结论"] == "review"
            with pytest.raises(PermissionError, match="独立复核"), self.session() as svc:
                svc.transact(kind, config, day, "confirm", expected=digest)
            with self.session("reviewer") as svc:
                inspection = svc.transact(kind, config, day, "inspect")
                assert inspection["计划"] == preview["计划"] and inspection["摘要"] == digest
                assert svc.transact(kind, config, day, "review", expected=digest)["复核通过"]
        with self.session() as svc:
            saved = svc.transact(kind, config, day, "confirm", expected=digest)
        with self.session() as svc:
            retry = svc.transact(kind, config, day, "confirm", expected=digest)
        assert retry["新增凭证数"] == 0 and retry["重复确认"]
        assert saved["档案序号"] == retry["档案序号"]
        assert saved["新增凭证数"] == preview["预计新增"]
        return {**saved, "计划": preview["计划"]}


@pytest.fixture(params=("sqlite", "postgresql"))
def books(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Books]:
    env = _Books(tmp_path / "local.db", tmp_path / "keys")
    if request.param == "sqlite":
        init_book(env.path, BOOK, env.keys, "制单甲", "复核乙", "审计丙")
        yield env
        return
    dsn = os.environ.get("WARDEN_FINANCE_TEST_DSN")
    if not dsn:
        pytest.skip("需要专用 WARDEN_FINANCE_TEST_DSN")
    pytest.importorskip("psycopg")
    import psycopg
    from psycopg import sql

    schema = "test_phase9_" + uuid4().hex
    ident = sql.Identifier(schema)
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(ident))
        try:
            env.pg = PgFinance(dsn, schema)
            env.pg.initialize(BOOK, env.keys, "制单甲", "复核乙", "审计丙")
            yield env
        finally:
            admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(ident))


def _cash(day: str, number: str = "收") -> CsvUpload:
    return CsvUpload(
        (
            "日期,凭证号,科目,类别,借方,贷方\n"
            f"{day},{number},银行存款,资产,100.01,\n"
            f"{day},{number},服务收入,收入,,100.01\n"
        ).encode()
    )


def _check_profit(books: _Books, *, closed: bool) -> None:
    labels = {"2026-12/收": "经营", "2026-12/支": "经营"}
    with books.session("reviewer") as svc:
        result = svc.report("statements", "2026-12", "2026-12", {"classifications": labels})["结果"]
        outlook = svc.report("outlook", "2026-12", "2026-12", {})["结果"]
    assert result["汇总"]["全部通过"]
    assert result["利润表"]["收入"] == 10001 and result["利润表"]["费用"] == 2002
    assert result["利润表"]["净利润"] == 7999
    balance = result["资产负债表"]["期末"]
    assert balance["资产合计"] == balance["权益合计"] == 7999
    assert balance["未结转损益"] == (0 if closed else 7999)
    assert result["现金流量表"]["期末现金"] == result["现金流量表"]["经营"]["净额"] == 7999
    assert outlook["历史月度"][0]["收入"] == 10001
    assert outlook["历史月度"][0]["现金净流量"] == 7999


def test_closing_reports_and_cross_year_replay(books: _Books) -> None:
    expense = CsvUpload(
        (
            "日期,凭证号,科目,类别,借方,贷方\n"
            "2026-12-12,支,办公费,费用,20.02,\n"
            "2026-12-12,支,银行存款,资产,,20.02\n"
        ).encode()
    )
    with books.session() as svc:
        assert svc.journal.import_many([_cash("2026-12-05"), expense])["新增凭证数"] == 2
    _check_profit(books, closed=False)
    period = books.submit("adjust", {"action": "period_close"}, "2026-12-31")
    assert period["新增凭证数"] == 1
    _check_profit(books, closed=True)
    with pytest.raises(ValueError, match="已结转"), books.session() as svc:
        svc.journal.import_journal(_cash("2026-12-13", "补录"))
    annual = books.submit("adjust", {"action": "year_close"}, "2026-12-31")
    _check_profit(books, closed=True)
    with pytest.raises(ValueError, match="已结转"), books.session() as svc:
        svc.journal.import_journal(_cash("2026-11-01", "追补"))
    with books.session() as svc:
        assert len(vouchers(svc.db, BOOK, "2026-12")) == 4
        assert svc.journal.import_journal(_cash("2027-01-06"))["新增凭证数"] == 1
    with books.session("reviewer") as svc:
        for saved in (period, annual):
            replay = svc.replay(saved["档案序号"])
            assert replay["历史校验"] == "重算一致" and replay["结果"] == saved["计划"]
        labels = {"2027-01/收": "经营"}
        jan = svc.report("statements", "2027-01", "2027-01", {"classifications": labels})["结果"]
    assert jan["汇总"]["全部通过"]
    assert jan["利润表"]["净利润"] == 10001
    assert jan["资产负债表"]["期初"]["权益科目合计"] == 7999
    assert jan["资产负债表"]["期末"]["资产合计"] == 18000
    assert jan["现金流量表"]["期初现金"] == 7999
    assert jan["现金流量表"]["期末现金"] == 18000
    rows = {row["科目"]: row for row in jan["资产负债表"]["明细"]}
    assert rows["本年利润"]["期末"] == 0
    assert rows["利润分配-未分配利润"]["期末"] == 7999


def test_reverse_locked_original_in_open_month_only(books: _Books) -> None:
    month = "2026-09"
    with books.session() as svc:
        key = svc.journal.import_journal(_cash("2026-09-09"))["凭证编号"][0]
        before = vouchers(svc.db, BOOK, month)
        digest = svc.journal.period(month, "request_close")["凭证集摘要"]
    with books.session("reviewer") as svc:
        assert svc.journal.period(month, "close", expected=digest)["锁定至"] == month
    config = {"action": "reverse", "voucher": key, "reason": "同一收款重复登记"}
    with pytest.raises(ValueError, match="锁定"), books.session() as svc:
        svc.transact("adjust", config, "2026-09-30", "preview")
    saved = books.submit("adjust", config, "2026-10-01")
    assert saved["计划"]["origin"]["digest"] == before[0]["digest"]
    with pytest.raises(ValueError, match="已经冲销"), books.session() as svc:
        svc.transact("adjust", config, "2026-10-02", "preview")
    with books.session("reviewer") as svc:
        assert vouchers(svc.db, BOOK, month) == before
        assert len(vouchers(svc.db, BOOK, "2026-10")) == 1
        assert svc.replay(saved["档案序号"])["历史校验"] == "重算一致"
        labels = {"2026-09/收": "经营", f"2026-10/ADJ-R-{key}": "经营"}
        report = svc.report("statements", month, "2026-10", {"classifications": labels})["结果"]
    assert report["汇总"]["全部通过"]
    assert report["利润表"]["净利润"] == report["现金流量表"]["期末现金"] == 0


def test_cost_and_budget_with_voucher_evidence(books: _Books) -> None:
    cost = json.loads((EXAMPLES / "management_cost.json").read_text(encoding="utf-8"))
    budget = json.loads((EXAMPLES / "management_budget.json").read_text(encoding="utf-8"))
    august = {"events": [e for e in cost["events"] if e["day"] < "2026-09-01"]}
    first = books.submit("cost", august, "2026-08-31", review=False)
    second = books.submit("cost", cost, "2026-09-30", review=False)
    assert first["新增凭证数"] == 5 and second["新增凭证数"] == 2
    saved = books.submit("budget", budget, "2026-09-30")
    assert saved["新增凭证数"] == 0
    with books.session("reviewer") as svc:
        rows = vouchers(svc.db, BOOK, "2026-09")
        sale = next(r for r in rows if r["number"] == "COST-S")
        for record in (first, second, saved):
            assert svc.replay(record["档案序号"])["结果"] == record["计划"]
        report = svc.report("statements", "2026-08", "2026-09", {})["结果"]
    assert saved["计划"]["voucher_evidence"] == [
        {"id": "X", "voucher_id": sale["id"], "digest": sale["digest"]}
    ]
    assert saved["计划"]["reservations"][0]["remaining_fen"] == 0
    assert report["汇总"]["全部通过"]
    assert report["利润表"]["净利润"] == 566
    assert report["现金流量表"]["期末现金"] == -202
