"""通过内存 ASGI 请求覆盖财务控制台，不监听真实端口或连接外部服务。"""

from __future__ import annotations

import argparse
import base64
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.applications import Starlette

from warden_agent.finance import console_server as server
from warden_agent.finance.assurance_tools import drift_example
from warden_agent.finance.console_server import Console, create_app
from warden_agent.finance.transactions import transaction
from warden_agent.finance.workflow import init_book

type Data = dict[str, Any]
_ORIGIN = "http://127.0.0.1:8765"
_HEAD = {"origin": _ORIGIN, "x-warden": "finance", "content-type": "application/json"}
_PERIOD = {"start": "2026-09", "end": "2026-09", "day": "2026-09-30"}


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "synthetic.db"
    init_book(path, "demo", tmp_path / "keys", "甲", "乙", "丙")
    return path


def _key(db: Path, role: str) -> str:
    return base64.b64encode((db.parent / "keys" / f"{role}.key").read_bytes()).decode("ascii")


@asynccontextmanager
async def _client(console: Console) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(console)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=_ORIGIN, headers=_HEAD
        ) as client,
    ):
        yield client


async def _login(client: httpx.AsyncClient, db: Path, role: str) -> str:
    key = _key(db, role)
    response = await client.post("/api/login", json={"key": key})
    assert response.status_code == 200 and key not in response.text
    profile = response.json()
    assert profile["role"] == role and profile["book"] == "demo"
    assert not profile["demo"] and profile["backend"] == "SQLite"
    return str(profile["session"])


async def _call(
    client: httpx.AsyncClient, sid: str, op: str, body: Data | None = None, status: int = 200
) -> Data:
    response = await client.post(
        f"/api/{op}", headers={"authorization": f"Bearer {sid}"}, json={} if body is None else body
    )
    assert response.status_code == status, (op, response.text)
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert isinstance(result, dict)
    if status >= 400:
        assert set(result) == {"error"} and sid not in response.text
    return result


def test_console_requires_existing_single_source(db: Path) -> None:
    with pytest.raises(ValueError):
        Console("demo")
    with pytest.raises(ValueError):
        Console("demo", db, schema="other")
    with pytest.raises(ValueError):
        Console("demo", db.parent / "missing.db")
    with pytest.raises(ValueError):
        Console("", db)


def test_loopback_only_launcher_and_port_validation(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uvicorn = pytest.importorskip("uvicorn")
    launched = []

    def fake_run(app: Starlette, **options: Any) -> None:
        assert isinstance(app, Starlette)
        launched.append(options)

    monkeypatch.setattr(uvicorn, "run", fake_run)
    parser = argparse.ArgumentParser()
    server.configure_console(parser)
    args = parser.parse_args(["--db", str(db), "--book", "demo"])
    for port in (0, -1, 65536):
        args.port = port
        with pytest.raises(SystemExit):
            server.run_console(args)
    args.port = 8765
    server.run_console(args)
    (opts,) = launched
    assert opts["host"] == "127.0.0.1" and opts["port"] == 8765
    assert not opts["access_log"] and not opts["proxy_headers"]


async def test_mode_and_local_headers(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    public = db.parent / "public"
    public.mkdir()
    (public / "index.html").write_text("<title>local</title>", encoding="utf-8")
    monkeypatch.setattr(server, "PUBLIC", public)
    async with _client(Console("demo", db)) as client:
        page = await client.get("/")
        assert page.status_code == 200 and "local" in page.text
        assert page.headers["x-frame-options"] == "DENY"
        assert page.headers["x-content-type-options"] == "nosniff"
        assert "connect-src 'self'" in page.headers["content-security-policy"]
        assert (await client.get("/mode")).json() == {"demo": False}
        assert (await client.get("/not-listed")).status_code == 404
        assert (await client.get("/api/login")).status_code == 404
        assert (await client.get("/mode", headers={"host": "example.invalid"})).status_code == 403
        assert (await client.post("/mode", json={})).status_code == 403


@pytest.mark.parametrize(
    "headers",
    [
        {"origin": ""},
        {"origin": "null"},
        {"origin": "http://127.0.0.1:8000"},
        {"origin": "https://127.0.0.1:8765"},
        {"origin": "http://other.invalid:8765"},
        {"host": "example.invalid:8765", "origin": "http://example.invalid:8765"},
        {"x-warden": ""},
        {"x-warden": "other"},
        {"content-type": "text/plain"},
    ],
)
async def test_request_guards_before_login(db: Path, headers: dict[str, str]) -> None:
    console = Console("demo", db)
    async with _client(console) as client:
        response = await client.post("/api/login", headers=headers, json={"key": _key(db, "maker")})
        assert response.status_code == 403 and not console.sessions


async def test_loopback_and_authorization_scheme(db: Path) -> None:
    console = Console("demo", db)
    async with _client(console) as client:
        for port in (0, 65536):
            host = f"127.0.0.1:{port}"
            response = await client.get("/mode", headers={"host": host, "origin": "http://" + host})
            assert response.status_code == 403
        sid = await _login(client, db, "maker")
        response = await client.post("/api/identity", headers={"authorization": sid}, json={})
        assert response.status_code == 401
    app = create_app(console)
    transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 43200))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url=_ORIGIN, headers=_HEAD) as remote,
    ):
        assert (await remote.get("/mode")).status_code == 403
        assert (await remote.post("/api/login", json={"key": _key(db, "maker")})).status_code == 403
        assert not console.sessions


async def test_real_session_lifecycle_and_role_isolation(db: Path) -> None:
    console = Console("demo", db)
    async with _client(console) as client:
        for bad in (
            {"role": "maker"},
            {"key": _key(db, "maker"), "role": "auditor"},
            {"key": base64.b64encode(b"x" * 32).decode()},
        ):
            response = await client.post("/api/login", json=bad)
            assert response.status_code == 401 and not console.sessions
        await _call(client, "expired-sid", "identity", status=401)
        maker = await _login(client, db, "maker")
        auditor = await _login(client, db, "auditor")
        reviewer = await _login(client, db, "reviewer")
        assert len({maker, auditor, reviewer}) == 3
        profile = await _call(client, maker, "identity")
        assert "session" not in profile and "schedule-audit" not in profile["permissions"]
        await _call(client, maker, "schedule-audit", {**_PERIOD, "role": "auditor"}, 403)
        await _call(client, reviewer, "schedule-audit", _PERIOD, 403)
        await _call(client, auditor, "journal-import", _PERIOD, 403)
        await _call(client, maker, "drift", _PERIOD, 403)
        assert (await _call(client, reviewer, "drift", {**_PERIOD, "config": drift_example()}))[
            "漂移"
        ]
        assert (await _call(client, maker, "logout"))["ok"]
        await _call(client, maker, "identity", status=401)
        console.sessions[reviewer].expires = -1.0
        await _call(client, reviewer, "identity", status=401)
        assert set(console.sessions) == {auditor}
    assert not console.sessions


async def test_reauthenticate_on_each_request(db: Path) -> None:
    console = Console("demo", db)
    async with _client(console) as client:
        sid = await _login(client, db, "auditor")
        with transaction(db) as connection:
            connection.execute("UPDATE payroll_access SET actor='新审计员' WHERE role='auditor'")
        await _call(client, sid, "identity", status=403)
        await _call(client, sid, "schedule-audit", _PERIOD, 403)


async def test_explicit_demo_mode_and_session_capacity(db: Path) -> None:
    console = Console("demo", db, demo_keys=db.parent / "keys")
    async with _client(console) as client:
        assert (await client.get("/mode")).json() == {"demo": True}
        assert (await client.post("/api/login", json={"role": "fake"})).status_code == 401
        response = await client.post("/api/login", json={"role": "maker"})
        profile = response.json()
        assert profile["demo"] and profile["actor"] == "甲"
        # 模拟已满的会话表，避免连续创建几十个账套连接。
        current = console.sessions[profile["session"]]
        for n in range(47):
            console.sessions[f"other-{n}"] = current
        assert (await client.post("/api/login", json={"role": "maker"})).status_code == 400
        current.expires = -1
        assert (await client.post("/api/login", json={"role": "reviewer"})).status_code == 200
        assert len(console.sessions) == 1


@pytest.mark.parametrize(
    "body", [b"{", b"\xff", b'{"a":1,"a":2}', b"[]", b'{"num":0.1}', b'{"num":NaN}']
)
async def test_malformed_requests(db: Path, body: bytes) -> None:
    async with _client(Console("demo", db)) as client:
        response = await client.post("/api/login", content=body)
        assert response.status_code == 400 and list(response.json()) == ["error"]


async def test_reject_oversized_stream_before_business(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def parts() -> AsyncIterator[bytes]:
        yield b" " * 32
        yield b" " * 33

    async with _client(Console("demo", db)) as client:
        assert (await client.post("/api/login", content=b"a" * 1025)).status_code == 413
        sid = await _login(client, db, "auditor")
        monkeypatch.setattr(server, "MAX_BYTES", 64)
        response = await client.post(
            "/api/jobs", headers={"authorization": "Bearer " + sid}, content=parts()
        )
        assert response.status_code == 413
        assert (await _call(client, sid, "jobs"))["state"] == "disabled"


@pytest.mark.parametrize(
    "error,status",
    [
        (sqlite3.OperationalError("private"), 409),
        (OSError("private"), 409),
        (RuntimeError("private"), 500),
        (KeyError("private"), 400),
    ],
)
async def test_errors_do_not_return_internals(
    db: Path, monkeypatch: pytest.MonkeyPatch, error: Exception, status: int
) -> None:
    async with _client(Console("demo", db)) as client:
        sid = await _login(client, db, "auditor")

        def fail(*args: Any, **opts: Any) -> Data:
            raise error

        monkeypatch.setattr(server, "execute", fail)
        response = await _call(client, sid, "cases", _PERIOD, status)
        assert "private" not in json.dumps(response)


async def test_session_scheduler_does_not_renew_or_leak_to_others(db: Path) -> None:
    console = Console("demo", db)
    async with _client(console) as client:
        audit = await _login(client, db, "auditor")
        maker = await _login(client, db, "maker")
        assert (await _call(client, audit, "jobs"))["state"] == "disabled"
        await _call(client, audit, "job-config", status=400)
        cfg = {"config": {"enabled": True, "time": "00:00"}}
        started = await _call(client, audit, "job-config", cfg)
        assert started["op"] == "schedule-audit"
        expiry = console.sessions[audit].expires
        console.tick()
        console.tick()
        assert console.sessions[audit].expires == expiry
        state = await _call(client, audit, "jobs")
        assert state["state"] == "succeeded" and len(state["history"]) == 1
        assert not (await _call(client, maker, "jobs"))["enabled"]
        assert (await _call(client, maker, "job-config", cfg))["op"] == "statements"
        assert not (await _call(client, audit, "job-config", {"config": {"enabled": False}}))[
            "enabled"
        ]
        await _call(client, maker, "logout")
        console.tick()
        assert set(console.sessions) == {audit}


async def test_journal_to_assignment_and_proof(db: Path) -> None:
    raw = (
        "日期,凭证号,科目,类别,借方,贷方\n"
        "2026-09-03,V1,银行存款,资产,1,\n2026-09-03,V1,服务收入,收入,,1\n"
        "2026-09-03,V2,银行存款,资产,1,\n2026-09-03,V2,服务收入,收入,,1\n"
    )
    body: Data = {**_PERIOD, "format": "csv", "file": base64.b64encode(raw.encode()).decode()}
    async with _client(Console("demo", db)) as client:
        maker = await _login(client, db, "maker")
        auditor = await _login(client, db, "auditor")
        reviewer = await _login(client, db, "reviewer")
        await _call(client, maker, "journal-import", body, 400)
        preview = await _call(client, maker, "journal-preview", body)
        body["digest"] = preview["摘要"]
        assert (await _call(client, maker, "journal-import", body))["新增凭证数"] == 2
        scheduled = await _call(client, auditor, "schedule-audit", _PERIOD)
        (event,) = scheduled["新增工单"]
        assert (await _call(client, auditor, "schedule-audit", _PERIOD))["重复"]
        proof = base64.b64encode(b"fictional sample").decode()
        submit = {
            **_PERIOD,
            "file": proof,
            "config": {
                "request_id": "one",
                "action": "submit",
                "note": "模拟证据",
                "case": event["工单"],
                "expected_seq": event["序号"],
            },
        }
        assert (await _call(client, maker, "case", submit))["状态"] == "submitted"
        compare = {**_PERIOD, "case": event["工单"], "file": proof}
        await _call(client, maker, "case-verify", compare, 403)
        assert (await _call(client, reviewer, "case-verify", compare))["一致"]
        compare["file"] = base64.b64encode(b"replacement").decode()
        assert not (await _call(client, auditor, "case-verify", compare))["一致"]
