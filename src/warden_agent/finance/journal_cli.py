"""凭证、月度报表与结账的本地入口。身份沿用工资账套。"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path


def configure_ledger(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", type=Path, required=True, help="已初始化的本地 SQLite 账库")
    parser.add_argument("--book", required=True, help="与 payroll 一致的账套标识")
    parser.add_argument("--key", type=Path, required=True, help="本人的账套凭据文件")
    actions = parser.add_subparsers(dest="operation", required=True)
    actions.add_parser("pending-exports", help="列出本人因中断未交付的导出任务")
    retry = actions.add_parser("retry-export", help="向明确指定的本机路径补交本人未完成的文件")
    retry.add_argument("--id", type=int, required=True, help="待交付任务编号")
    retry.add_argument("--output", type=Path, required=True, help="本机目标，禁止覆盖不同内容")
    manual = actions.add_parser("import", help="整批导入同月凭证分录，写入本地账套")
    manual.add_argument("--journal", required=True, type=Path, help="凭证 CSV 或 XLSX")
    multi = actions.add_parser("import-batch", help="同月多个凭证文件一次提交，失败整批回滚")
    multi.add_argument(
        "--journal", nargs="+", required=True, type=Path, help="1 至 128 份 CSV 或 XLSX"
    )
    post = actions.add_parser("post-payroll", help="将已审批、已对账工资生成两张本地凭证")
    post.add_argument("--batch", type=int, required=True, help="工资批次 ID")
    post.add_argument(
        "--date", required=True, help="发放日 YYYY-MM-DD，普通工资须同月，计划工资须与审批日期一致"
    )
    for op, title in (
        ("erp-preview", "校验 ERP 导出文件和映射，预览凭证并返回摘要"),
        ("erp-import", "确认预览摘要后整批写入本地账套"),
    ):
        erp = actions.add_parser(op, help=title)
        erp.add_argument("--csv", type=Path, required=True, help="ERP 导出的单月 CSV")
        erp.add_argument("--mapping", type=Path, required=True, help="列名和科目映射 JSON")
        if op == "erp-import":
            erp.add_argument("--digest", required=True, help="预览返回的文件摘要")
    for name, help_text in (
        ("scan", "按历史凭证重新筛查当月的异常和重复交易"),
        ("risks", "查看当前发现项、待复核数和反馈统计"),
        ("risk-history", "查看本月各次审计发现和复核记录"),
        ("feedback", "审计员对当前发现项登记人工判断"),
        ("forecast", "按指定资产科目和实际余额预测未来三个月现金流"),
        ("report", "查看本月发生额、历史累计与收支趋势"),
        ("review", "逐张查看当月凭证与待确认的摘要"),
        ("request-close", "制单人申请结账"),
        ("close", "复核人核准月结并锁定截至该月的期间"),
        ("audit", "查看指定月份的凭证操作和月结审计记录"),
    ):
        cmd = actions.add_parser(name, help=help_text)
        cmd.add_argument("--month", required=True, help="YYYY-MM")
        if name == "close":
            cmd.add_argument("--digest", required=True, help="review 返回的本月凭证集摘要")
        if name == "feedback":
            cmd.add_argument("--digest", required=True, help="当前扫描摘要")
            cmd.add_argument("--item", required=True, type=int, help="发现项编号")
            cmd.add_argument(
                "--decision", choices=["confirmed", "normal", "false_positive"], required=True
            )
            cmd.add_argument("--note", required=True, help="复核依据，请勿包含个人隐私")
        if name == "forecast":
            cmd.add_argument("--account", required=True, help="资金科目，如银行存款")
            cmd.add_argument("--closing", required=True, help="截止月实际期末余额，人民币元")
        if name in {"report", "forecast"}:
            cmd.add_argument("--html", type=Path, help="另存独立 HTML 看板，不覆盖已有文件")


def run_ledger(args: argparse.Namespace) -> None:
    from warden_agent.finance.journal_service import Journal
    from warden_agent.finance.monitor import Monitor
    from warden_agent.finance.tables import Row
    from warden_agent.finance.workflow import open_payroll

    try:
        with open_payroll(args.db, args.book, args.key) as desk:
            journal = Journal(desk)
            action = args.operation.replace("-", "_")
            if action == "pending_exports":
                result = {"待交付": desk.pending_exports()}
            elif action == "retry_export":
                result = desk.retry_export(args.id, args.output)
            elif action in ("erp_preview", "erp_import"):
                result = journal.erp(
                    args.csv, args.mapping, action, expected=getattr(args, "digest", None)
                )
            elif action == "forecast":
                closing = Row(0, {"期末余额": args.closing}).amount("期末余额", signed=True)
                result = Monitor(journal).predict(args.month, args.account, closing, args.html)
            elif action == "feedback":
                result = Monitor(journal).feedback(
                    args.month, args.digest, args.item, args.decision, args.note
                )
            elif action in ("scan", "risks", "risk_history"):
                result = Monitor(journal).inspect(args.month, action)
            elif action == "import_batch":
                result = journal.import_many(args.journal)
            elif action == "import":
                result = journal.import_journal(args.journal)
            elif args.operation == "post-payroll":
                result = journal.post_payroll(args.batch, args.date)
            else:
                result = journal.period(
                    args.month,
                    action,
                    getattr(args, "html", None),
                    expected=getattr(args, "digest", None),
                )
    except (OSError, ValueError, sqlite3.Error, OverflowError) as exc:
        print(f"本地账套操作未完成，{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))
