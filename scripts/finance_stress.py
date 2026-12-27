"""独立进程争写财务模拟账套。只使用临时目录和随包样例，不接受真实库路径。"""

from __future__ import annotations

import argparse
import json
import math
import multiprocessing
import sqlite3
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from warden_agent.finance.health import check, validate
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.replica import restore, snapshot
from warden_agent.finance.transactions import enable_wal
from warden_agent.finance.workflow import init_book, open_payroll

EX = Path(__file__).resolve().parents[1] / "src/warden_agent/finance/examples"
BOOK = "审计演示"
_GATE: Any = None


def _start(gate: Any) -> None:
    global _GATE
    _GATE = gate


def _worker(root: Path, worker: int, rounds: int, digest: str, group_size: int) -> dict[str, Any]:
    db = root / "live.db"
    key = root / "keys/maker.key"
    pending: list[Path] = []
    transactions = 0
    times = []
    unique = common = payroll = 0
    _GATE.wait(timeout=60)
    start = time.perf_counter()
    for i in range(rounds):
        if i >= 2:
            number = f"压测{worker}-{i}"
            amount = 1000 * (worker + 1) + i
            csv = root / f"模拟{worker}-{i}.csv"
            csv.write_text(
                "日期,凭证号,科目,类别,借方,贷方\n"
                f"2026-09-28,{number},银行存款,资产,{amount},\n"
                f"2026-09-28,{number},服务收入,收入,,{amount}\n",
                encoding="utf-8",
            )
            pending.append(csv)
            if len(pending) < group_size and i + 1 not in (rounds, max(2, rounds // 2)):
                continue
        transactions += 1
        t = time.perf_counter()
        with open_payroll(db, BOOK, key) as desk:
            if i == 0:
                payroll += int(desk.submit("2026-09", EX / "payroll_ready.csv")["新建"])
            elif i == 1:
                batch = Journal(desk).erp(
                    EX / "erp_2026_09.csv", EX / "erp_mapping.json", "erp_import", expected=digest
                )
                common += batch["新增凭证数"]
            else:
                unique += Journal(desk).import_many(pending)["新增凭证数"]
        times.extend([(time.perf_counter() - t) * 1000] * max(1, len(pending)))
        pending.clear()
        if i + 1 == max(2, rounds // 2):
            _GATE.wait(timeout=60)
    return {
        "start": start,
        "end": time.perf_counter(),
        "times": times,
        "transactions": transactions,
        "unique": unique,
        "common": common,
        "payroll": payroll,
    }


def exercise(workers: int, rounds: int, wal: bool, group_size: int = 1) -> dict[str, Any]:
    if not 1 <= group_size <= 128:
        raise ValueError("合批文件数须在 1 至 128 之间")
    with TemporaryDirectory(prefix="warden-load-") as folder:
        root = Path(folder)
        db = root / "live.db"
        init_book(db, BOOK, root / "keys", "制单甲", "复核乙", "审计丙")
        if wal:
            enable_wal(db)
        with open_payroll(db, BOOK, root / "keys/maker.key") as desk:
            digest = Journal(desk).erp(
                EX / "erp_2026_09.csv", EX / "erp_mapping.json", "erp_preview"
            )["文件摘要"]
        context = multiprocessing.get_context("spawn")
        gate = context.Barrier(workers + 1)
        with ProcessPoolExecutor(
            workers, mp_context=context, initializer=_start, initargs=(gate,)
        ) as pool:
            jobs = [
                pool.submit(_worker, root, w, rounds, digest, group_size) for w in range(workers)
            ]
            gate.wait(timeout=60)
            # 所有进程都写到中点再同时继续，避免在首笔提交前取得空快照。
            gate.wait(timeout=60)
            image = root / "online.db"
            info = snapshot(db, image, validate=validate)
            results = [job.result(timeout=120) for job in jobs]
        target = root / "隔离恢复" / "copy.db"
        restore(image, target, info["sha256"], validate=validate)
        stats = check(db)
        copied = check(target)
        times = sorted(t for result in results for t in result["times"])
        elapsed = max(r["end"] for r in results) - min(r["start"] for r in results)
        expected = workers * (rounds - 2)
        if not (
            sum(r["payroll"] for r in results) == stats["工资批次"] == 1
            and sum(r["common"] for r in results) == 6
            and sum(r["unique"] for r in results) == expected
            and stats["凭证数"] == expected + 6
            and 6 + workers * (max(2, rounds // 2) - 2) <= copied["凭证数"]
            and copied["凭证数"] == info["checks"]["凭证数"] <= stats["凭证数"]
            and copied["工资批次"] == info["checks"]["工资批次"]
        ):
            raise ValueError("并发写入或在线快照验算失败")
        with closing(sqlite3.connect(db)) as conn:
            observed = {
                r[0]
                for r in conn.execute(
                    "SELECT number FROM finance_vouchers WHERE book=? AND source LIKE 'manual:%'",
                    (BOOK,),
                )
            }
        if observed != {f"压测{w}-{i}" for w in range(workers) for i in range(2, rounds)}:
            raise ValueError("并发写入的凭证号集合不一致")
        return {
            **stats,
            "进程": workers,
            "操作数": len(times),
            "手工凭证每批上限": group_size,
            "业务事务数": sum(r["transactions"] for r in results),
            "耗时秒": round(elapsed, 3),
            "每秒操作": round(len(times) / elapsed, 1),
            "P95毫秒": round(times[math.ceil(0.95 * len(times)) - 1], 2),
            "最大毫秒": round(times[-1], 2),
            "并发快照还原凭证数": copied["凭证数"],
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--rounds", type=int, default=16)
    parser.add_argument("--wal", action="store_true")
    parser.add_argument(
        "--group-size", type=int, default=1, choices=range(1, 129), metavar="1..128"
    )
    args = parser.parse_args()
    if not 2 <= args.workers <= 32 or not 3 <= args.rounds <= 100:
        parser.error("请使用 2 至 32 个进程，每进程 3 至 100 次操作")
    print(
        json.dumps(
            exercise(args.workers, args.rounds, args.wal, args.group_size), ensure_ascii=False
        )
    )
