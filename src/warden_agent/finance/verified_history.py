"""在单一 SQLite 快照中校验凭证历史。身份、账套权限和业务留痕由服务层负责。"""

import sqlite3
from collections import defaultdict
from itertools import groupby
from typing import Any

from warden_agent.finance import journal_controls as controls
from warden_agent.finance import journal_store as store

type Data = dict[str, Any]
type History = dict[str, list[Data]]


def _read(
    db: sqlite3.Connection, book: str, cutoff: str | None, archives_out: dict[int, Data] | None
) -> History:
    seals = store._seals(db, book)
    through = max(seals, default="")
    events: History = defaultdict(list)
    posted: set[str] = set()
    closed: set[str] = set()
    audit = controls.journal_audit(db, book)
    if archives_out is not None:
        from warden_agent.finance.book_archive import _archives

        archives_out.clear()
        archives_out.update(_archives(db, book, audit))
    for event in audit:
        month = event["month"]
        events[month].append(event)
        if event["action"] == "post":
            posted.add(month)
        elif event["action"] == "close":
            closed.add(month)

    # 截止月只限制返回范围。即使以后月份被整月删除，也要拒绝不完整的账套。
    periods = {
        row[0]
        for row in db.execute("SELECT DISTINCT month FROM finance_vouchers WHERE book=?", (book,))
    }
    for month in periods:
        store._date(month, monthly=True)
    locked = {m for m in periods if m <= through}
    if locked != set(seals):
        raise ValueError("已结月份清单校验失败")
    if periods != posted:
        raise ValueError("凭证月份与入账审计记录不一致，暂停报表和结账")
    if locked != closed:
        raise ValueError("锁定月份与月结审计记录不一致")

    # 已结月即使在截止月之后，也须校验其整月摘要。其余未来凭证无需解码。
    end = max(periods, default="") if cutoff is None else max(cutoff, through)
    expected = {m for m in periods if m <= end}
    if not expected:
        return {}
    cursor = db.execute(
        store._SELECT + " WHERE book=? AND month<=? ORDER BY month,day,id", (book, end)
    )
    history: History = {}
    for month, group in groupby(map(store._read, cursor), key=lambda row: row["day"][:7]):
        if month not in expected:
            raise ValueError("凭证月份与账套清单不一致")
        expected.remove(month)
        rows = list(group)
        digest = store._hash(rows)
        if month in seals and seals[month] != digest:
            raise ValueError("已结月份凭证集合校验失败")
        if cutoff is not None and month > cutoff:
            continue
        latest = controls._latest(events[month], month)
        state = controls._status(latest, digest)
        if (month in locked) != (state == "closed"):
            raise ValueError("账套锁定月份与审计记录不一致")
        history[month] = rows
    if expected:
        raise ValueError("凭证月份与账套清单不一致")
    return history


def verified_history(
    db: sqlite3.Connection,
    book: str,
    cutoff: str | None = None,
    *,
    archives_out: dict[int, Data] | None = None,
) -> History:
    """返回截至指定月份（含）已入账的凭证，不缓存也不改变调用方的事务。"""
    if cutoff is not None:
        store._date(cutoff, monthly=True)
    if db.execute("PRAGMA read_uncommitted").fetchone()[0]:
        raise ValueError("核验凭证历史时禁止读取未提交数据")
    if db.in_transaction:
        return _read(db, book, cutoff, archives_out)

    # 独立查询也使用同一读快照。只结束本函数自己开启的只读事务。
    db.execute("BEGIN")
    try:
        return _read(db, book, cutoff, archives_out)
    finally:
        if db.in_transaction:
            db.execute("ROLLBACK")
