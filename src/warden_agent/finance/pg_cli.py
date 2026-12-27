"""关系账库管理和并行服务。连接串只从环境读取。"""

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

from warden_agent.finance.pg_finance import PgFinance


def configure_pg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--schema", default="warden_finance", help="独立的 PostgreSQL 财务模式")
    actions = parser.add_subparsers(dest="pg_action", required=True)
    init = actions.add_parser("init", help="建立新账套，创建三份本地身份凭据")
    for name in ("book", "maker", "reviewer", "auditor"):
        init.add_argument("--" + name, required=True)
    init.add_argument("--keys", type=Path, required=True)
    transfer = actions.add_parser("migrate", help="从 SQLite 独立快照导入空的 PostgreSQL 模式")
    transfer.add_argument("--snapshot", required=True, type=Path)
    transfer.add_argument("--sha256", required=True)
    actions.add_parser("check", help="一致性快照中核对账务和审计链")
    actions.add_parser("prepare", help="初始化或补齐当前财务模式所需的数据表")
    serve = actions.add_parser("serve", help="以 postgres 集群标识接收 finance-ha run 请求")
    serve.add_argument("--port", required=True, type=int)
    serve.add_argument("--bind", default="127.0.0.1")
    serve.add_argument("--cert")
    serve.add_argument("--tls-key")
    serve.add_argument("--connections", type=int, default=12)


def run_pg(args: argparse.Namespace) -> None:
    try:
        import psycopg
    except ImportError:
        print("请安装 warden-agent[postgres] 可选依赖", file=sys.stderr)
        raise SystemExit(2) from None

    try:
        pg = PgFinance(os.environ.get("WARDEN_FINANCE_PG_DSN", ""), args.schema)
        if args.pg_action == "init":
            pg.initialize(args.book, args.keys, args.maker, args.reviewer, args.auditor)
            result = {"账套": args.book, "已初始化": True}
        elif args.pg_action == "migrate":
            from warden_agent.finance.pg_migrate import migrate

            result = migrate(pg, args.snapshot, args.sha256)
        elif args.pg_action == "prepare":
            pg.prepare_schema()
            result = {"已准备": True}
        elif args.pg_action == "check":
            result = pg.check()
        else:
            import uvicorn

            from warden_agent.finance.ha_transport import service_app

            if not 1 <= args.port <= 65535 or not 1 <= args.connections <= 128:
                raise ValueError("端口或并发连接限制无效")
            if bool(args.cert) != bool(args.tls_key) or (
                args.bind not in ("127.0.0.1", "::1") and not args.cert
            ):
                raise ValueError("跨机服务必须提供证书与 TLS 私钥")
            pg.check()
            uvicorn.run(
                service_app(pg, capacity=args.connections),
                host=args.bind,
                port=args.port,
                ssl_certfile=args.cert,
                ssl_keyfile=args.tls_key,
                access_log=False,
                proxy_headers=False,
                limit_concurrency=96,
                ws="none",
            )
            return
    except psycopg.Error:
        print("PostgreSQL 连接或事务失败，请核对实例、模式及权限", file=sys.stderr)
        raise SystemExit(2) from None
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"财务数据库操作未完成，{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    print(json.dumps(result, ensure_ascii=False, indent=2))
