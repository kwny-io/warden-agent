"""本地工资审批命令。敏感操作只接受账套授权的个人凭据文件。"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path


def configure_payroll(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", required=True, type=Path, help="独立的本地工资 SQLite 库")
    parser.add_argument("--book", required=True, help="账套标识")
    actions = parser.add_subparsers(dest="operation", required=True)
    init = actions.add_parser("init", help="初始化账套与三份个人凭据，限可信管理员执行")
    init.add_argument("--keys", type=Path, required=True, help="未创建的私有目录")
    init.add_argument("--maker", required=True, help="制单人标识")
    init.add_argument("--reviewer", required=True, help="审批人标识")
    init.add_argument("--auditor", required=True, help="审计员标识")

    for action, label in (
        ("rule", "设置按月生效的单人净薪上限"),
        ("submit", "工资表试算并提交，一个月一个当前版本"),
        ("view", "查看批次、待复核项与对账结果"),
        ("replay", "按历史输入和当时的规则重算，比对原试算"),
        ("approve", "批准无异常的当前批次"),
        ("export", "新建已审批工资单 JSON，不发起付款"),
        ("reconcile", "逐人核对独立银行回单 CSV"),
        ("audit", "验证并查看账套审计日志，不显示工资明细"),
    ):
        cmd = actions.add_parser(action, help=label)
        cmd.add_argument("--key", type=Path, required=True, help="本人的凭据文件")
        if action in ("submit", "rule"):
            cmd.add_argument("--month", required=True, help="YYYY-MM")
        elif action != "audit":
            cmd.add_argument("--batch", type=int, required=True, help="批次 ID")
        if action == "submit":
            cmd.add_argument("--payroll", required=True, type=Path, help="工资 CSV 或 XLSX")
        elif action == "rule":
            cmd.add_argument("--limit", required=True, help="人民币元，最多两位小数")
        elif action == "export":
            cmd.add_argument("--output", required=True, type=Path, help="新文件路径")
        elif action == "reconcile":
            cmd.add_argument("--receipts", required=True, type=Path, help="独立银行回单 CSV")


def run_payroll(args: argparse.Namespace) -> None:
    from warden_agent.finance.tables import Row
    from warden_agent.finance.workflow import init_book, open_payroll

    action = args.operation
    try:
        if action == "init":
            init_book(args.db, args.book, args.keys, args.maker, args.reviewer, args.auditor)
            print(json.dumps({"账套": args.book, "凭据目录": str(args.keys)}, ensure_ascii=False))
            return
        with open_payroll(args.db, args.book, args.key) as payroll:
            if action == "rule":
                limit = Row(0, {"上限": args.limit}).nonzero("上限")
                result = payroll.set_limit(args.month, limit)
            elif action == "submit":
                result = payroll.submit(args.month, args.payroll)
            elif action == "audit":
                result = payroll.audit()
            else:
                result = payroll.process(
                    action,
                    args.batch,
                    receipts=getattr(args, "receipts", None),
                    output=getattr(args, "output", None),
                )
    except (OSError, ValueError, sqlite3.Error, OverflowError) as exc:
        print(f"工资流程未完成，{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if action in ("submit", "reconcile") and result["待复核项数"]:
        raise SystemExit(3)
