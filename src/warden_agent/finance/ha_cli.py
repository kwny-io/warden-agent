"""显式启用的单机写入服务和双机主备服务。"""

import argparse
import base64
import json
import re
import secrets
import sqlite3
import sys
from pathlib import Path
from uuid import uuid4

from warden_agent.finance.books_transport import MAX_CONFIG, parse_books
from warden_agent.finance.ha_dispatch import CSV_SIZE_ERROR, FIELDS, MAX_CSV, Data


def configure_ha(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="ha_action", required=True)
    init = actions.add_parser("init", help="从已核验快照新建仲裁库和共享密钥")
    init.add_argument("--snapshot", type=Path, required=True)
    init.add_argument("--sha256", required=True)
    witness = actions.add_parser("witness", help="运行独立仲裁与提交服务")
    witness.add_argument("--ttl", type=float, default=6.0, help="租约秒数")
    for p in (init, witness):
        p.add_argument("--state", type=Path, required=True, help="本机仲裁库")
    local = actions.add_parser("local", help="单机常驻合批写入，仅本机访问")
    local.add_argument("--db", type=Path, required=True)
    node = actions.add_parser("node", help="运行自动同步和接管的账套节点")
    node.add_argument("--directory", type=Path, required=True)
    node.add_argument("--node", choices=["A", "B"], required=True)
    node.add_argument("--witness", required=True)
    node.add_argument("--poll", type=float, default=0.5)
    for p in (witness, node, local):
        p.add_argument("--bind", default="127.0.0.1")
        p.add_argument("--port", type=int, required=True)
        p.add_argument("--cert")
        p.add_argument("--tls-key")
    for p in (local, node):
        p.add_argument("--window-ms", type=int, default=8)
        p.add_argument("--batch-size", type=int, default=32)
        p.add_argument("--capacity", type=int, default=64)
    for p in (init, node, witness):
        p.add_argument(
            "--storage-key",
            type=Path,
            help="独立的 32 字节落盘加密密钥，启用后仲裁与两端节点均须配置",
        )
        p.add_argument("--secret", type=Path, required=True, help="节点专用密钥文件")
    run = actions.add_parser("run", help="自动重试节点，超时后继续使用原请求编号")
    run.add_argument("--nodes", nargs="+", required=True, help="账套服务根地址，主备均列出")
    run.add_argument("--book", required=True)
    run.add_argument("--key", type=Path, required=True, help="本人账套凭据")
    run.add_argument("--request-id", required=True)
    run.add_argument("--operation", choices=sorted(FIELDS), required=True)
    run.add_argument("--month")
    run.add_argument("--batch", type=int)
    run.add_argument("--date")
    run.add_argument("--digest")
    run.add_argument("--csv", type=Path)
    run.add_argument(
        "--config",
        type=Path,
        help="--operation books 使用客户端 UTF-8 JSON，至多 8 MiB，config 内联",
    )
    run.add_argument("--timeout", type=float, default=20)
    for p in (node, run):
        p.add_argument("--cluster", required=True, help="集群编号，单机服务使用 local")
        p.add_argument("--ca", type=Path, help="内部 HTTPS 根证书")


def _params(args: argparse.Namespace) -> Data:
    body = {"operation": args.operation, "book": args.book, "request_id": args.request_id}
    fields = {
        f
        for f in ("month", "batch", "date", "digest", "csv", "config")
        if getattr(args, f, None) is not None
    }
    if fields != FIELDS[args.operation]:
        raise ValueError(
            "本操作需要以下参数 " + ", ".join("--" + f for f in sorted(FIELDS[args.operation]))
        )
    for f in fields:
        if f == "csv":
            with args.csv.open("rb") as stream:
                raw = stream.read(MAX_CSV + 1)
            if not 0 < len(raw) <= MAX_CSV:
                raise ValueError(CSV_SIZE_ERROR)
            body[f] = base64.b64encode(raw).decode()
        elif f == "config":
            with args.config.open("rb") as stream:
                raw = stream.read(MAX_CONFIG + 1)
            parse_books(raw)
            body[f] = base64.b64encode(raw).decode("ascii")
        else:
            body[f] = getattr(args, f)
    return body


def _start(args: argparse.Namespace) -> Data | None:
    import uvicorn

    from warden_agent.finance.arbiter import Arbiter
    from warden_agent.finance.ha_dispatch import Local
    from warden_agent.finance.ha_node import Node, seed
    from warden_agent.finance.ha_transport import (
        Remote,
        connection,
        read_key,
        service_app,
        submit,
        witness_app,
    )
    from warden_agent.finance.health import check
    from warden_agent.finance.ops_cli import wal_advice
    from warden_agent.finance.transactions import transaction
    from warden_agent.finance.vault import Vault
    from warden_agent.finance.workflow import _private_file

    action = args.ha_action
    vault = None
    if getattr(args, "storage_key", None):
        key = read_key(args.storage_key)
        if action != "init" and secrets.compare_digest(key, read_key(args.secret)):
            raise ValueError("通信密钥和落盘密钥必须独立")
        vault = Vault(key)
    if action == "init":
        cluster = uuid4().hex
        initial = seed(args.snapshot, args.sha256, cluster)
        if args.state.exists() or args.state.resolve() == args.secret.resolve():
            raise ValueError("仲裁库与密钥须分别使用新文件")
        _private_file(args.secret, secrets.token_bytes(32))
        return Arbiter(args.state, vault=vault).initialize(cluster, initial)
    if action in ("run", "node") and not re.fullmatch("local|postgres|[a-f0-9]{32}", args.cluster):
        raise ValueError("集群编号无效")
    if action == "run":
        with connection(args.ca) as client:
            return submit(
                client, args.nodes, args.cluster, read_key(args.key), _params(args), args.timeout
            )
    if not 1 <= args.port <= 65535 or bool(args.cert) != bool(args.tls_key):
        raise ValueError("请指定有效端口，证书与 TLS 私钥必须成对")
    if args.bind not in ("127.0.0.1", "::1") and (not args.cert or action == "local"):
        raise ValueError("单机仅限回环地址，跨机服务必须提供 HTTPS 证书和私钥")
    with connection(getattr(args, "ca", None)) as client:
        if action == "witness":
            if not args.state.is_file():
                raise ValueError("仲裁库不存在，禁止自动建库")
            app = witness_app(Arbiter(args.state, ttl=args.ttl, vault=vault), read_key(args.secret))
        else:
            service: Local | Node
            if action == "local":
                if warning := wal_advice(check(args.db)["日志模式"]):
                    print(warning, file=sys.stderr)
                with transaction(args.db):
                    # 注册写入服务前检查权限、日志模式并拒绝集群镜像。
                    service = Local(args.db)
            else:
                remote = Remote(client, args.witness, read_key(args.secret))
                service = Node(args.directory, args.cluster, args.node, remote, vault=vault)
            app = service_app(
                service,
                interval=getattr(args, "poll", 0.5),
                window_ms=args.window_ms,
                batch_size=args.batch_size,
                capacity=args.capacity,
            )
        uvicorn.run(
            app,
            host=args.bind,
            port=args.port,
            ssl_certfile=args.cert,
            ssl_keyfile=args.tls_key,
            access_log=False,
            proxy_headers=False,
            limit_concurrency=96,
            ws="none",
        )
    return None


def run_ha(args: argparse.Namespace) -> None:
    import httpx

    try:
        result = _start(args)
    except (
        ValueError,
        RuntimeError,
        sqlite3.Error,
        OSError,
        httpx.HTTPError,
        httpx.InvalidURL,
    ) as exc:
        print(f"财务服务操作未完成，{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    if result is not None:
        print(json.dumps(result, ensure_ascii=False, indent=2))
