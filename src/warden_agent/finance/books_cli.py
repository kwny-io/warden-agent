"""本机文件仅在客户端读取。数据库连接串只从环境取得。"""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, cast

from warden_agent.finance.book_archive import archives
from warden_agent.finance.books_service import BooksService
from warden_agent.finance.journal_controls import authorize_journal
from warden_agent.finance.rule_engine import evaluate_rules, example_policy, replay_rules
from warden_agent.finance.workflow import Payroll, authenticate, open_payroll

type Data = dict[str, Any]


def _unique(pairs: list[tuple[str, Any]]) -> Data:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("输入含重复字段")
    return dict(pairs)


def _invalid_number(value: str) -> None:
    raise ValueError("输入仅接受整数，金额请使用分")


def _read(path: Path) -> Data:
    obj = json.loads(
        path.read_text(encoding="utf-8-sig"),
        object_pairs_hook=_unique,
        parse_float=_invalid_number,
        parse_constant=_invalid_number,
    )
    if not isinstance(obj, dict):
        raise ValueError("配置须为 JSON 对象")
    return obj


def configure_books(parser: argparse.ArgumentParser) -> None:
    backend = parser.add_mutually_exclusive_group()
    backend.add_argument("--db", type=Path, help="本地 SQLite 账库")
    backend.add_argument(
        "--schema", help="已初始化的 PostgreSQL 模式，连接串从 WARDEN_FINANCE_PG_DSN 读取"
    )
    parser.add_argument("--book", help="账套名称")
    parser.add_argument("--key", type=Path, help="账套个人凭据文件")
    commands = parser.add_subparsers(dest="operation", required=True)
    for name, description in (
        ("ledger", "总账、明细、辅助核算和试算平衡"),
        ("dimensions", "分级科目、部门与项目辅助账"),
        ("outlook", "收入、成本、现金流滚动回测与预测"),
        ("smart-audit", "按凭证执行统计和关系审计，保留快照"),
        ("bank-register", "银行流水及未达项核对"),
        ("bank-save", "按已核对摘要归档银行对账单和期末未达项"),
        ("consolidate", "逐账套鉴权、汇率折算和内部抵消"),
        ("layout", "按模板汇总三表项目"),
        ("statements", "资产负债表、利润表、现金流量表和勾稽结果"),
    ):
        cmd = commands.add_parser(name, help=description)
        cmd.add_argument("--start", required=True, help="起始月 YYYY-MM")
        cmd.add_argument("--end", required=True, help="截止月 YYYY-MM")
        cmd.add_argument("--config", type=Path, help="科目表、现金流分类或专项设置 JSON")
        if name == "bank-save":
            cmd.add_argument("--digest", required=True)
        if name == "consolidate":
            cmd.add_argument(
                "--member", nargs=2, action="append", metavar=("BOOK", "KEY"), required=True
            )
    for name, label in (
        ("case", "发起、整改、退回、复查或关闭工单"),
        ("cases", "工单列表与逾期"),
        ("model-train", "用标签校准并登记新版本"),
        ("model-activate", "启用或回退模型"),
        ("model-score", "用已启用模型评分"),
        ("template-check", "CSV / Excel 模板行级预检"),
        ("organization", "组织、岗位、薪资档案校验"),
        ("attachments", "登记原始凭证附件摘要"),
    ):
        cmd = commands.add_parser(name, help=label)
        cmd.add_argument("--as-of", required=True)
        if name != "cases":
            cmd.add_argument("--config", type=Path, required=True)
        if name == "case":
            cmd.add_argument("--evidence", type=Path)
        if name == "template-check":
            cmd.add_argument("--file", type=Path, required=True)
        if name == "attachments":
            cmd.add_argument("--file", type=Path, action="append", required=True)
    commands.add_parser("audit-show", help="查看原始审计快照并复核账套是否变化").add_argument(
        "--seq", type=int, required=True
    )
    for name, description in (
        ("preview", "制单人预览业务清单并取得摘要"),
        ("inspect", "复核人独立检查业务计划"),
        ("review", "复核人确认指定预览"),
        ("confirm", "制单人按摘要确认入账或提交工资批次"),
        ("publish", "复核人向本账套追加规则版本"),
        ("rules-test", "离线评估一个事件或核验历史结果"),
    ):
        cmd = commands.add_parser(name, help=description)
        cmd.add_argument("--config", type=Path, required=True, help="业务清单或规则配置 JSON")
        cmd.add_argument("--as-of", required=True, help="业务日 YYYY-MM-DD")
        if name in {"preview", "inspect", "review", "confirm"}:
            cmd.add_argument(
                "kind", choices=("opening", "trade", "asset", "salary", "cost", "budget", "adjust")
            )
        if name in {"review", "confirm"}:
            cmd.add_argument("--digest", required=True, help="预览摘要")
        if name == "rules-test":
            cmd.add_argument("--event", type=Path, required=True, help="事件 JSON")
            cmd.add_argument("--expected", type=Path, help="历史评估结果 JSON")
    commands.add_parser("rules-example", help="列出六类演示规则")
    commands.add_parser("archives", help="按序号查询本账套已归档的业务版本")
    replay = commands.add_parser("replay", help="按档案序号重算计划与历史规则")
    replay.add_argument("--seq", type=int, required=True)


def _operate(args: argparse.Namespace, desk: Payroll, config: Data) -> Data:
    service = BooksService(desk)
    op = args.operation
    if op == "archives":
        authorize_journal(desk.role, "review")
        rows = archives(desk.db, desk.book)
        return {
            "档案": [
                {"序号": seq, "模块": item["kind"], "业务日": item["as_of"]}
                for seq, item in rows.items()
            ]
        }
    if op == "replay":
        return service.replay(args.seq)
    if op == "publish":
        return service.publish(config, args.as_of)
    if op in {"ledger", "statements", "outlook", "dimensions"}:
        return service.report(op, args.start, args.end, config)
    if op not in {"preview", "inspect", "review", "confirm"}:
        from warden_agent.finance.books_tools import run_management

        return run_management(args, desk, config)
    return service.transact(
        args.kind, config, args.as_of, op, expected=getattr(args, "digest", None)
    )


def _run(args: argparse.Namespace) -> Data:
    if args.operation == "rules-example":
        return example_policy()
    config = _read(args.config) if getattr(args, "config", None) else {}
    if args.operation == "rules-test":
        event = _read(args.event)
        if args.expected:
            return replay_rules(config, event, as_of=args.as_of, expected=_read(args.expected))
        return evaluate_rules(config, event, as_of=args.as_of)
    if not args.book or not args.key or not (args.db or args.schema):
        raise ValueError("请在操作名之前指定 --book、--key 和 --db 或 --schema")
    if args.db:
        with open_payroll(args.db, args.book, args.key) as desk:
            if desk.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='finance_ha_meta'"
            ).fetchone():
                raise ValueError("不能直接操作主备节点镜像")
            return _operate(args, desk, config)
    try:
        import psycopg
    except ImportError as exc:
        raise ValueError("需要 PostgreSQL 可选依赖") from exc
    from warden_agent.finance.pg_finance import PgFinance

    pg = PgFinance(os.environ.get("WARDEN_FINANCE_PG_DSN", ""), args.schema)
    with args.key.open("rb") as stream:
        token = stream.read(33)
    try:
        names = [args.book, *(name for name, _ in getattr(args, "member", []))]
        with pg.transaction(names) as session:
            desk = authenticate(cast(sqlite3.Connection, session), args.book, token)
            return _operate(args, desk, config)
    except psycopg.Error:
        raise ValueError("PostgreSQL 事务失败，请检查连接、财务模式版本和权限") from None


def run_books(args: argparse.Namespace) -> None:
    try:
        result = _run(args)
    except (ValueError, OSError, sqlite3.Error, OverflowError, RecursionError) as exc:
        print(f"账套核算未完成，{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))
