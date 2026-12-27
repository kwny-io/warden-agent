"""临时 SQLite 多账套压测。走凭证 CSV 导入、持续审计、月报和全库校验。"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from contextlib import closing
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from typing import Any

from warden_agent.finance.health import check
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.tables import money
from warden_agent.finance.workflow import init_book, open_payroll

_MONTH = "2026-09"
_HEADER = "日期,凭证号,科目,类别,借方,贷方\n"


def _peak_mib() -> float:
    """进程生命周期的驻留内存峰值。建议每档规模启动独立进程。"""
    if sys.platform == "win32":
        handle = import_module("win32api").GetCurrentProcess()
        info = import_module("win32process").GetProcessMemoryInfo(handle)
        size = int(info["PeakWorkingSetSize"])
    else:
        resource = import_module("resource")
        usage = resource.getrusage(resource.RUSAGE_SELF)
        size = int(usage.ru_maxrss) * (1 if sys.platform == "darwin" else 1024)
    return round(size / 2**20, 2)


def _book(index: int) -> str:
    return f"模拟账套{index:04}"


def _lines(seq: int, adjustment: int = 0) -> str:
    day = f"{_MONTH}-{seq % 28 + 1:02}"
    number = f"收款凭证{seq:09}"
    amount = money(10000 + seq + adjustment)
    return f"{day},{number},银行存款,资产,{amount},\n{day},{number},服务收入,收入,,{amount}\n"


def _expected(first: int, count: int) -> int:
    return count * (20000 + 2 * first + count - 1) // 2


def _p95_ms(samples: list[float]) -> float:
    return round(sorted(samples)[math.ceil(len(samples) * 0.95) - 1] * 1000, 4)


def _probe(db: Path, root: Path, count: int, batch: int) -> None:
    """重复第一张凭证；再试投一张新凭证，随后同来源冲突必须撤销新凭证。"""
    sample, key = root / "check.csv", root / "0" / "maker.key"
    sample.write_text(_HEADER + _lines(0), encoding="utf-8")
    with open_payroll(db, _book(0), key) as desk:
        result = Journal(desk).import_journal(sample)
        if result["新增凭证数"] != 0 or result["凭证编号"] != [1]:
            raise ValueError("重复导入未返回原始凭证编号")
    sample.write_text(_HEADER + _lines(count) + _lines(0, 1), encoding="utf-8")
    try:
        with open_payroll(db, _book(0), key) as desk:
            Journal(desk).import_journal(sample)
    except ValueError as exc:
        if "来源已使用且内容冲突" not in str(exc):
            raise
    else:
        raise ValueError("同来源不同金额未被拒绝")
    with open_payroll(db, _book(0), key) as desk:
        row = desk.db.execute(
            "SELECT COUNT(*) FROM finance_vouchers WHERE book=?", (_book(0),)
        ).fetchone()
        if row[0] != min(count, batch):
            raise ValueError("冲突前的新凭证未回滚")


def _audit(db: Path, count: int, batch: int) -> tuple[int, int, float]:
    """从磁盘重新读取，独立核对全部凭证号、账套、日期、来源、科目和分录金额。"""
    debit = credit = 0
    seen = 0
    delays = []
    uri = db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        queries = min(1000, count)
        for i in range(queries):
            # 在全库均匀取样，最后一张即使在不足一批的尾账套也会被查询。
            seq = i * (count - 1) // max(1, queries - 1)
            params = (_book(seq // batch), _MONTH, f"收款凭证{seq:09}")
            start = perf_counter()
            row = conn.execute(
                "SELECT id,lines FROM finance_vouchers WHERE book=? AND month=? AND number=?",
                params,
            ).fetchone()
            delays.append(perf_counter() - start)
            if not row or row[0] != seq + 1:
                raise ValueError("按账套、月份、凭证号点查不一致")
        rows = conn.execute("SELECT book,day,number,source,lines FROM finance_vouchers ORDER BY id")
        for seq, (book, day, number, source, raw) in enumerate(rows):
            lines = json.loads(raw)
            cents = 10000 + seq
            if (
                book != _book(seq // batch)
                or day != f"{_MONTH}-{1 + seq % 28:02}"
                or number != f"收款凭证{seq:09}"
                or source != f"manual:{_MONTH}:{number}"
                or lines
                != [
                    {"account": "银行存款", "kind": "资产", "debit": cents, "credit": 0},
                    {"account": "服务收入", "kind": "收入", "debit": 0, "credit": cents},
                ]
            ):
                raise ValueError(f"第 {seq + 1} 张凭证与模拟流水不一致")
            debit += lines[0]["debit"]
            credit += lines[1]["credit"]
            seen += 1
    if seen != count or debit != credit or debit != _expected(0, count):
        raise ValueError("凭证数量、借贷合计或预设流水总额不一致")
    return debit, credit, _p95_ms(delays)


def exercise(count: int, batch: int = 10000, *, progress: bool = False) -> dict[str, Any]:
    if type(count) is not int or type(batch) is not int or count < 1 or batch < 1:
        raise ValueError("凭证数与每账套凭证数必须是正整数")
    with TemporaryDirectory(prefix="warden-scale-") as directory:
        root = Path(directory)
        db = root / "scale.db"
        csv = root / "journal.csv"
        durations: list[float] = []
        largest = 0
        start = perf_counter()
        for index, first in enumerate(range(0, count, batch)):
            book, keys = _book(index), root / str(index)
            init_book(db, book, keys, "制单甲", "审批乙", "审计丙")
            stop = min(first + batch, count)
            with csv.open("w", encoding="utf-8", newline="") as stream:
                stream.write(_HEADER)
                stream.writelines(_lines(seq) for seq in range(first, stop))
            largest = max(largest, csv.stat().st_size)
            before = perf_counter()
            with open_payroll(db, book, keys / "maker.key") as desk:
                result = Journal(desk).import_journal(csv)
                if result["新增凭证数"] != stop - first or result["持续审计"] != [
                    {"月份": _MONTH, "待复核": 0}
                ]:
                    raise ValueError("凭证入账或审计检查不符")
            durations.append(perf_counter() - before)
            if progress and (stop // 100000 > first // 100000 or stop == count):
                print(
                    f"已入账 {stop}/{count}，用时 {perf_counter() - start:.2f} 秒",
                    file=sys.stderr,
                    flush=True,
                )
        load = perf_counter() - start
        _probe(db, root, count, batch)
        before = perf_counter()
        debit, credit, lookup_ms = _audit(db, count, batch)
        audit_time = perf_counter() - before
        before = perf_counter()
        with open_payroll(db, _book(0), root / "0" / "reviewer.key") as desk:
            report = Journal(desk).period(_MONTH, "report")
        report_time = perf_counter() - before
        value = money(_expected(0, min(count, batch)))
        if not (
            report["凭证数"] == min(count, batch)
            and report["借方合计"] == report["贷方合计"] == report["收入"] == value
        ):
            raise ValueError("首账套月报与模拟流水不一致")
        before = perf_counter()
        stats = check(db)
        check_time = perf_counter() - before
        if (
            stats["凭证数"] != count
            or stats["账套数"] != len(durations)
            or stats["风险事件"] != len(durations)
        ):
            raise ValueError("全库凭证数、账套数或审计扫描次数不符")
        return {
            **stats,
            "每账套上限": batch,
            "分录数": count * 2,
            "借方合计分": debit,
            "贷方合计分": credit,
            "重复导入新增": 0,
            "冲突整批回滚": True,
            "最大CSV字节": largest,
            "数据库字节": db.stat().st_size,
            "含建账造数入账秒": round(load, 3),
            "纯导入秒": round(sum(durations), 3),
            "每秒导入凭证": round(count / sum(durations), 1),
            "单批导入P95毫秒": _p95_ms(durations),
            "点查次数": min(1000, count),
            "索引点查P95毫秒": lookup_ms,
            "首账套月报毫秒": round(report_time * 1000, 2),
            "点查及逐笔核对秒": round(audit_time, 3),
            "全库健康检查秒": round(check_time, 3),
            "总耗时秒": round(perf_counter() - start, 3),
            "进程峰值驻留MiB": _peak_mib(),
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=100000, help="同一临时数据库的凭证总数")
    parser.add_argument("--batch", type=int, default=10000, help="每个模拟账套的单月凭证数")
    args = parser.parse_args()
    if args.count < 1 or args.batch < 1:
        parser.error("凭证数和批次大小必须为正")
    print(json.dumps(exercise(args.count, args.batch, progress=True), ensure_ascii=False))
