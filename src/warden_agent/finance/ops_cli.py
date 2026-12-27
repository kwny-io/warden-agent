"""由操作系统限制权限的本机财务管理员命令。仅恢复到全新文件。"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path


def configure_ops(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--db", type=Path, required=True, help="本机账库路径，恢复时指定全新目标")
    actions = parser.add_subparsers(dest="operation", required=True)
    actions.add_parser("check", help="检查 SQLite 完整性、工资、回单、凭证和审计链")
    actions.add_parser("enable-wal", help="维护窗口在本地磁盘账库启用 WAL，不用于网络共享目录")
    save = actions.add_parser("snapshot", help="在线备份所有账套，保存返回的独立校验摘要")
    save.add_argument("--output", type=Path, required=True, help="快照的新文件路径")
    restore = actions.add_parser("restore", help="核验快照并还原到未使用的新库路径")
    restore.add_argument("--source", type=Path, required=True, help="已转移到本机的快照")
    restore.add_argument("--sha256", required=True, help="备份时另行保管的 SHA256 摘要")
    restore.add_argument("--manifest", type=Path, help="独立保管的原始快照 JSON 清单")
    restore.add_argument("--max-age-minutes", type=int, help="从快照开始时间算起的最长分钟数")


def wal_advice(mode: object) -> str | None:
    """根据官方修复分支提示管理员核对运行库，保留自带回补的发行版。"""
    major, minor, patch = sqlite3.sqlite_version_info
    if mode != "wal" or (major, minor, patch) >= (3, 51, 3):
        return None
    if major == 3 and ((minor == 50 and patch >= 7) or (minor == 44 and patch >= 6)):
        return None
    return (
        f"本机 SQLite {sqlite3.sqlite_version}。请核对 WAL-reset 修复，"
        "多连接并发写入前请升级至 3.51.3 或更高版本或使用已回补版本。"
    )


def run_ops(args: argparse.Namespace) -> None:
    from warden_agent.finance.health import check, validate
    from warden_agent.finance.replica import restore, snapshot
    from warden_agent.finance.transactions import enable_wal

    try:
        if args.operation == "restore":
            result = restore(
                args.source,
                args.db,
                args.sha256,
                validate=validate,
                manifest=args.manifest,
                max_age_minutes=args.max_age_minutes,
            )
        elif args.operation == "snapshot":
            result = snapshot(args.db, args.output, validate=validate)
        elif args.operation == "enable-wal":
            check(args.db)
            result = {"日志模式": enable_wal(args.db)}
        else:
            result = check(args.db)
    except (
        OSError,
        ValueError,
        RuntimeError,
        sqlite3.Error,
        OverflowError,
        KeyError,
        TypeError,
        IndexError,
    ) as exc:
        print(f"账库维护未完成，{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if warning := wal_advice(result.get("日志模式")):
        result["并发提示"] = warning
    print(json.dumps(result, ensure_ascii=False, indent=2))
