"""独立的本机财务入口。会话短期保存在内存中，每笔请求在事务内重新鉴权。"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from warden_agent.finance.console_service import PERMISSIONS, execute, parse
from warden_agent.finance.transactions import transaction
from warden_agent.finance.workflow import Payroll, authenticate

type Data = dict[str, Any]
PUBLIC = Path(__file__).with_name("console")
FILES = {
    "": "index.html",
    "index.html": "index.html",
    "console.css": "console.css",
    "app.js": "app.js",
    "ui.js": "ui.js",
    "views.js": "views.js",
    "actions.js": "actions.js",
}
MIMES = {".html": "text/html", ".css": "text/css", ".js": "text/javascript"}
MAX_BYTES = 12 * 1024 * 1024
TTL = 1800
HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    ),
    "Cross-Origin-Resource-Policy": "same-origin",
}


def _reply(result: Data, status: int = 200) -> Response:
    return Response(
        json.dumps(result, ensure_ascii=False, allow_nan=False),
        status,
        headers=HEADERS,
        media_type="application/json",
    )


@dataclass
class Session:
    token: bytes = field(repr=False)
    actor: str
    role: str
    expires: float
    jobs: Any = None


class Console:
    def __init__(
        self,
        book: str,
        db: Path | None = None,
        *,
        schema: str | None = None,
        demo_keys: Path | None = None,
        directory: Path | None = None,
    ):
        if not book or (db is None) == (schema is None):
            raise ValueError("请提供账套和唯一数据源")
        if db is not None and not db.is_file():
            raise ValueError("请选择已有账库")
        self.db, self.book, self.directory = db, book, directory
        self.keys = demo_keys
        self.sessions: dict[str, Session] = {}
        self.lock = threading.RLock()
        self.pg: Any = None
        if schema:
            from warden_agent.finance.pg_finance import PgFinance

            self.pg = PgFinance(os.environ.get("WARDEN_FINANCE_PG_DSN", ""), schema)

    @contextmanager
    def desk(self, token: bytes) -> Iterator[Payroll]:
        if self.db is not None:
            with transaction(self.db) as db:
                yield authenticate(db, self.book, token)
        else:
            with self.pg.transaction([self.book]) as connection:
                yield authenticate(cast(sqlite3.Connection, connection), self.book, token)

    def _session(self, sid: str, renew: bool) -> Session:
        with self.lock:
            item = self.sessions.get(sid)
            if not item or item.expires <= time.monotonic():
                self.sessions.pop(sid, None)
                raise PermissionError("会话已过期，请重新登录")
            if renew:
                item.expires = time.monotonic() + TTL
            return item

    def _login(self, data: Data) -> Data:
        from warden_agent.finance.console_jobs import Scheduler

        if self.keys is not None:
            role = data.get("role")
            if role not in ("maker", "reviewer", "auditor"):
                raise PermissionError("请选择模拟岗位")
            token = (self.keys / f"{role}.key").read_bytes()
        else:
            if data.keys() != {"key"} or not isinstance(data["key"], str) or len(data["key"]) != 44:
                raise PermissionError("请使用个人凭据登录")
            token = base64.b64decode(data["key"], validate=True)
        with self.desk(token) as desk:
            session = Session(token, desk.actor, desk.role, time.monotonic() + TTL)
        sid = secrets.token_urlsafe(32)
        session.jobs = Scheduler(lambda op, body: self.dispatch(sid, op, body, scheduled=True))
        with self.lock:
            self._prune()
            if len(self.sessions) >= 48:
                raise ValueError("活跃会话已满，请先退出闲置会话")
            self.sessions[sid] = session
        return {"session": sid, **self._profile(session)}

    def _profile(self, s: Session) -> Data:
        return {
            "actor": s.actor,
            "role": s.role,
            "book": self.book,
            "demo": self.keys is not None,
            "backend": "SQLite" if self.db else "PostgreSQL",
            "permissions": sorted(PERMISSIONS[s.role]),
        }

    def _prune(self) -> None:
        with self.lock:
            for key, session in list(self.sessions.items()):
                if session.expires <= time.monotonic():
                    del self.sessions[key]

    def tick(self) -> None:
        self._prune()
        with self.lock:
            active = list(self.sessions.values())
        for s in active:
            s.jobs.tick(datetime.now())

    def dispatch(self, sid: str, op: str, body: Data, *, scheduled: bool = False) -> Data:
        if op == "login":
            return self._login(body)
        s = self._session(sid, not scheduled)
        if op == "logout":
            with self.lock:
                self.sessions.pop(sid, None)
            return {"ok": True}
        if op not in PERMISSIONS[s.role]:
            raise PermissionError("当前岗位无权操作")
        with self.desk(s.token) as desk:
            if (desk.actor, desk.role) != (s.actor, s.role):
                raise PermissionError("账户权限已变更，请重新登录")
            if op == "identity":
                return self._profile(s)
            if op == "jobs":
                return cast(Data, s.jobs.status())
            if op == "job-config":
                return cast(Data, s.jobs.configure(s.role, body["config"]))
            return execute(desk, op, body, directory=self.directory, demo=self.keys is not None)


def create_app(console: Console) -> Starlette:
    async def ticker() -> None:
        while True:
            await asyncio.sleep(30)
            await run_in_threadpool(console.tick)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        task = asyncio.create_task(ticker())
        try:
            yield
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
            with console.lock:
                console.sessions.clear()

    async def route(request: Request) -> Response:
        host = request.headers.get("host", "").lower()
        if (
            not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::\d{1,5})?", host)
            or (":" in host and not 1 <= int(host.partition(":")[2]) <= 65535)
            or (request.client and request.client.host not in {"127.0.0.1", "::1"})
        ):
            return _reply({"error": "仅允许本机访问"}, 403)
        path = request.path_params["path"]
        if request.method == "GET":
            if path == "mode":
                return _reply({"demo": console.keys is not None})
            if path not in FILES:
                return _reply({"error": "页面不存在"}, 404)
            file = PUBLIC / FILES[path]
            return Response(file.read_bytes(), media_type=MIMES[file.suffix], headers=HEADERS)
        if (
            not path.startswith("api/")
            or request.headers.get("origin") != "http://" + host
            or request.headers.get("content-type", "").split(";")[0] != "application/json"
            or request.headers.get("x-warden") != "finance"
        ):
            return _reply({"error": "请从本机财务页面发起请求"}, 403)
        op = path[4:]
        limit = 1024 if op == "login" else MAX_BYTES
        auth = request.headers.get("authorization", "")
        sid = auth[7:] if auth.startswith("Bearer ") else ""
        try:
            if op != "login":
                console._session(sid, False)
            data = bytearray()
            async for part in request.stream():
                if len(data) + len(part) > limit:
                    return _reply({"error": "请求超过容量上限"}, 413)
                data.extend(part)
            body = parse(bytes(data))
            return _reply(await run_in_threadpool(console.dispatch, sid, op, body))
        except PermissionError as exc:
            return _reply(
                {"error": str(exc) if not exc.filename else "没有访问权限"},
                401 if sid not in console.sessions else 403,
            )
        except (UnicodeError, json.JSONDecodeError):
            return _reply({"error": "请检查文件编码和 JSON 格式"}, 400)
        except ValueError as exc:
            return _reply(
                {
                    "error": str(exc)[:240]
                    if any("\u4e00" <= ch <= "\u9fff" for ch in str(exc))
                    else "输入值无效"
                },
                400,
            )
        except (KeyError, TypeError, AttributeError, IndexError, OverflowError, RecursionError):
            return _reply({"error": "请检查输入字段、类型与数据范围"}, 400)
        except (sqlite3.Error, OSError):
            return _reply({"error": "账库、文件或服务暂不可用，请核实权限和主备状态"}, 409)
        except Exception:
            return _reply({"error": "业务处理失败，请检查账套完整性和输入"}, 500)

    return Starlette(
        routes=[Route("/{path:path}", route, methods=["GET", "POST"])], lifespan=lifespan
    )


def configure_console(parser: argparse.ArgumentParser) -> None:
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo", action="store_true", help="临时模拟账套，退出即清理")
    mode.add_argument("--db", type=Path, help="已有的本机独立 SQLite 账库")
    mode.add_argument("--schema", help="已有的 PostgreSQL 财务模式")
    parser.add_argument("--book", help="固定账套名称，正式模式必填")
    parser.add_argument("--monitor-dir", type=Path, help="受信的本机备份及节点状态目录")
    parser.add_argument("--port", type=int, default=8765, help="本机端口，默认 8765")


def run_console(args: argparse.Namespace) -> None:
    import uvicorn

    try:
        if not 1 <= args.port <= 65535:
            raise ValueError("端口应在 1 至 65535 之间")
        with TemporaryDirectory(prefix="warden-finance-") as tmp:
            if args.demo:
                if args.book or args.monitor_dir:
                    raise ValueError("模拟模式不能连接正式账套或监测目录")
                from warden_agent.finance.console_demo import seed

                root = Path(tmp)
                seed(root)
                console = Console("衡川智造", root / "demo.db", demo_keys=root / "keys")
            else:
                if not args.book:
                    raise ValueError("必须指定 --book 账套名称")
                console = Console(
                    args.book, args.db, schema=args.schema, directory=args.monitor_dir
                )
            print(f"财务管理后台 http://127.0.0.1:{args.port}/", flush=True)
            uvicorn.run(
                create_app(console),
                host="127.0.0.1",
                port=args.port,
                access_log=False,
                proxy_headers=False,
                server_header=False,
                ws="none",
                limit_concurrency=32,
            )
    except (ValueError, sqlite3.Error, OSError, ImportError) as exc:
        print(f"后台启动失败，请核对参数、可选依赖及账库。{exc}", file=sys.stderr)
        raise SystemExit(2) from exc
