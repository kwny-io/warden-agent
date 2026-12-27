"""账套服务传输层。仅回环地址可用明文，业务端与仲裁端分别认证。"""

import base64
import json
import secrets
import sqlite3
import ssl
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from threading import Event, Thread
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from warden_agent.finance.arbiter import Arbiter, FencedError
from warden_agent.finance.group_commit import GroupCommit, OverloadedError
from warden_agent.finance.ha_dispatch import MAX_REQUEST_BYTES, Data, Local, Reply
from warden_agent.finance.ha_dispatch import Request as Job
from warden_agent.finance.ha_node import MAX_IMAGE, Node, Unavailable, sha, verify
from warden_agent.finance.page_delta import apply_delta
from warden_agent.finance.pg_finance import PgFinance
from warden_agent.finance.pg_writer import ParallelWriter


def read_key(path: Path) -> bytes:
    with path.open("rb") as stream:
        token = stream.read(33)
    if len(token) != 32:
        raise ValueError("密钥文件长度无效")
    return token


def endpoint(url: str) -> str:
    target = urlsplit(url)
    if not (
        target.hostname
        and target.path in ("", "/")
        and not target.query
        and not target.fragment
        and target.username is None
        and target.password is None
        and (
            target.scheme == "https"
            or (target.scheme == "http" and target.hostname in ("127.0.0.1", "::1"))
        )
    ):
        raise ValueError("节点请使用 HTTPS 根地址，明文仅支持 127.0.0.1 或 [::1]")
    # 以实际 HTTP 库解析结果再次核对，避免两种解析器对同一地址理解不同。
    parsed = httpx.URL(url)
    if parsed.host != target.hostname or parsed.port not in (None, target.port):
        raise ValueError("节点地址无效")
    return str(parsed).rstrip("/")


def connection(ca: Path | None) -> httpx.Client:
    return httpx.Client(
        verify=ssl.create_default_context(cafile=ca) if ca else True,
        trust_env=False,
        timeout=4,
        follow_redirects=False,
    )


def _token(request: Request) -> bytes:
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer ") and len(auth) == 71:
        try:
            raw = bytes.fromhex(auth[7:])
            if len(raw) == 32:
                return raw
        except ValueError:
            pass
    raise HTTPException(403, "需要有效凭据")


def _unique_fields(pairs: list[tuple[str, Any]]) -> Data:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("请求字段重复")
    return data


async def _read(request: Request, limit: int) -> Data:
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise HTTPException(413, "请求过大")
        raw.extend(chunk)
    try:
        value = json.loads(raw, object_pairs_hook=_unique_fields)
    except (RecursionError, ValueError) as exc:
        raise HTTPException(400, "无效请求") from exc
    if not isinstance(value, dict):
        raise HTTPException(400, "无效请求")
    return value


def execute(arbiter: Arbiter, op: str, **args: Any) -> Data:
    """仲裁服务只允许这五种操作，初始化不经网络。"""
    if op == "fetch":
        if "revision" in args:
            head, data = arbiter.fetch_since(**args)
        else:
            head, data = arbiter.fetch(**args)
        return {**head, "data": data}
    if op == "status":
        return arbiter.status(**args)
    if op == "acquire":
        return arbiter.acquire(**args)
    if op == "renew":
        return arbiter.renew(**args)
    if op == "publish":
        incremental = args.pop("incremental", False)
        if type(incremental) is not bool or "delta" in args:
            raise ValueError("无效增量参数")
        data = args["data"]
        if incremental:
            head, base = arbiter.fetch(args["cluster"])
            if not head["owner"] or any(
                head[k] != args[k] for k in ("revision", "digest", "term", "owner")
            ):
                raise FencedError("增量基线或任期不匹配")
            args["delta"] = data
            data = apply_delta(base, data, max_bytes=MAX_IMAGE)
            args["data"] = data
        verify(data, sha(data), args["cluster"])
        # 还原和校验可能耗时，提交事务再次检查任期、租约和基线。
        return arbiter.publish(**args)
    raise ValueError("未知操作")


def witness_app(arbiter: Arbiter, secret: bytes) -> FastAPI:
    app = FastAPI(openapi_url=None)

    @app.post("/rpc/{op}")
    async def rpc(op: str, request: Request) -> Data:
        if not secrets.compare_digest(_token(request), secret):
            raise HTTPException(403, "仲裁凭据无效")
        args = await _read(request, MAX_IMAGE * 4 // 3 + 4096 if op == "publish" else 4096)
        try:
            if op == "publish":
                args["data"] = base64.b64decode(args["data"], validate=True)
            result = await run_in_threadpool(execute, arbiter, op, **args)
            if op == "fetch":
                result["data"] = base64.b64encode(result["data"]).decode()
            return result
        except FencedError as exc:
            raise HTTPException(409, "拒绝仲裁请求") from exc
        except (ValueError, TypeError, KeyError, sqlite3.Error) as exc:
            raise HTTPException(400, "无效仲裁参数或镜像") from exc

    return app


class Remote:
    def __init__(self, client: httpx.Client, url: str, secret: bytes):
        self.client = client
        self.url = endpoint(url)
        self._headers = {"Authorization": "Bearer " + secret.hex()}

    def __call__(self, op: str, **args: Any) -> Data:
        if op == "publish":
            args["data"] = base64.b64encode(args["data"]).decode()
        response = self.client.post(
            self.url + "/rpc/" + op,
            json=args,
            headers=self._headers,
            timeout=60 if op in ("publish", "fetch") else 4,
        )
        if response.status_code == 409:
            raise FencedError("仲裁拒绝")
        response.raise_for_status()
        result: Data = response.json()
        if op == "fetch":
            result["data"] = base64.b64decode(result["data"], validate=True)
        return result


def service_app(
    node: Node | Local | PgFinance,
    *,
    interval: float = 0.5,
    window_ms: int = 8,
    batch_size: int = 32,
    capacity: int = 64,
) -> FastAPI:
    if not 0.05 <= interval <= 60:
        raise ValueError("同步间隔应为 0.05 到 60 秒")
    writer: GroupCommit[Job, Reply] | ParallelWriter
    # 同一事件循环内保留至提交完成，避免大量 16 MiB 输入同时进队。
    large_inflight = 0

    @asynccontextmanager
    async def admission(request: Request) -> AsyncIterator[None]:
        nonlocal large_inflight
        length = request.headers.get("content-length")
        if length and (not length.isdecimal() or len(length) > 12):
            raise HTTPException(400, "长度无效")
        size = int(length) if length else None
        if size is not None and size > MAX_REQUEST_BYTES:
            raise HTTPException(413, "请求过大")
        large = size is None or size > 2 * 1024 * 1024
        if large and large_inflight >= 3:
            raise HTTPException(429, "大文件队列已满")
        large_inflight += int(large)
        try:
            yield
        finally:
            large_inflight -= int(large)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        nonlocal writer
        stop = Event()
        worker = None
        with (
            nullcontext(ParallelWriter(node, capacity))
            if isinstance(node, PgFinance)
            else GroupCommit(
                node.process, capacity=capacity, batch_size=batch_size, window_ms=window_ms
            )
        ) as writer:
            if isinstance(node, Node):
                worker = Thread(target=node.watch, args=(stop, interval), name="finance-heartbeat")
                worker.start()
            try:
                yield
            finally:
                stop.set()
                if worker:
                    worker.join()

    app = FastAPI(lifespan=lifespan, openapi_url=None)

    @app.get("/status")
    def status() -> Data:
        return {**node.status(), "queue": writer.stats()}

    @app.post("/run/{cluster}")
    async def run(cluster: str, request: Request) -> JSONResponse:
        token = _token(request)
        if cluster != node.cluster:
            raise HTTPException(404, "集群不匹配")
        try:
            async with admission(request):
                body = await _read(request, MAX_REQUEST_BYTES)
                code, result = await run_in_threadpool(writer.submit, (token, body))
            return JSONResponse(result, status_code=code, headers={"Cache-Control": "no-store"})
        except OverloadedError as exc:
            raise HTTPException(429, "队列已满") from exc
        except (Unavailable, sqlite3.Error, OSError, RuntimeError) as exc:
            raise HTTPException(503, "提交未确认，请携原请求编号重试") from exc

    return app


def submit(
    client: httpx.Client,
    nodes: list[str],
    cluster: str,
    token: bytes,
    body: Data,
    timeout: float = 20,
) -> Data:
    if not nodes or not 0 < timeout <= 600:
        raise ValueError("需要节点地址和有效的重试时限")
    urls = [endpoint(n) + "/run/" + cluster for n in nodes]
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        for url in urls:
            left = until - time.monotonic()
            if left <= 0:
                break
            try:
                reply = client.post(
                    url,
                    json=body,
                    headers={"Authorization": "Bearer " + token.hex()},
                    timeout=httpx.Timeout(min(30.0, left), connect=min(2.0, left)),
                )
            except httpx.TransportError:
                continue
            if reply.status_code == 200:
                result: Data = reply.json()
                return result
            if reply.status_code in {400, 403, 404, 413, 422}:
                error = reply.json()
                raise ValueError(error.get("error") or error.get("detail") or "请求被拒绝")
        time.sleep(min(0.15, max(0, until - time.monotonic())))
    raise Unavailable("提交结果未确认，请保留原请求编号和内容重试")
