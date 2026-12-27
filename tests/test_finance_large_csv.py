"""大于旧版双机上传限额的真实格式凭证、并发重试和边界校验。"""

import argparse
import asyncio
import base64
import hashlib
import json
import sqlite3
import tempfile
from collections.abc import AsyncIterator
from contextlib import closing
from importlib import import_module
from pathlib import Path
from typing import Never

import httpx
import pytest

from warden_agent.finance import ha_dispatch as dispatch
from warden_agent.finance.ha_cli import _params, configure_ha
from warden_agent.finance.ha_transport import service_app
from warden_agent.finance.health import check
from warden_agent.finance.tables import CsvUpload
from warden_agent.finance.workflow import init_book

large_journal = import_module("scripts.finance_delta_drill").large_journal


def _params_for(source: Path) -> dispatch.Data:
    parser = argparse.ArgumentParser()
    configure_ha(parser)
    args = parser.parse_args(
        [
            "run",
            "--cluster",
            "local",
            "--nodes",
            "http://127.0.0.1:9010",
            "--book",
            "模拟账套",
            "--key",
            "maker.key",
            "--request-id",
            "invoice-sept",
            "--operation",
            "import",
            "--csv",
            str(source),
        ]
    )
    return _params(args)


@pytest.fixture
def book(tmp_path: Path) -> tuple[Path, bytes]:
    path = tmp_path / "demo.db"
    init_book(path, "模拟账套", tmp_path / "keys", "甲", "乙", "丙")
    return path, (tmp_path / "keys" / "maker.key").read_bytes()


async def test_large_csv_concurrent_retry(tmp_path: Path, book: tuple[Path, bytes]) -> None:
    path, token = book
    source = tmp_path / "九月收入.csv"
    source.write_bytes(large_journal())
    assert source.stat().st_size > 1024 * 1024
    body = _params_for(source)
    assert 2 * 1024 * 1024 < len(body["csv"]) < dispatch.MAX_REQUEST_BYTES
    legacy = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    app = service_app(dispatch.Local(path), window_ms=25)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer " + token.hex()},
        ) as client,
    ):
        first, retry = await asyncio.gather(
            client.post("/run/local", json=body), client.post("/run/local", json=body)
        )
        assert first.status_code == retry.status_code == 200
        assert first.json() == retry.json()
        assert first.json()["新增凭证数"] == 6500
        changed = {**body, "csv": base64.b64encode(large_journal(1)).decode()}
        assert (await client.post("/run/local", json=changed)).status_code == 400
        assert (await client.get("/status")).json()["queue"]["accepted"] == 3
    assert check(path)["凭证数"] == 6500
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT fingerprint FROM finance_ha_requests").fetchall() == [(legacy,)]
        expected = 6500 * 6501 // 2 * 100 + 6500 * 25
        debit = credit = 0
        for (lines,) in db.execute("SELECT lines FROM finance_vouchers"):
            for line in json.loads(lines):
                debit += line["debit"]
                credit += line["credit"]
        assert debit == credit == expected


def test_exact_limit_and_oversize(tmp_path: Path) -> None:
    source = tmp_path / "boundary.csv"
    with source.open("wb") as stream:
        stream.truncate(dispatch.MAX_CSV)
    body = _params_for(source)
    dispatch._check(body)
    with CsvUpload() as dest:
        dispatch._write_csv(dest, body["csv"])
        assert dest.tell() == dispatch.MAX_CSV == 16 * 1024 * 1024
    assert len(json.dumps(body)) <= dispatch.MAX_REQUEST_BYTES
    for suffix in ("A=", "AA", "AAAAAA"):
        # 16 MiB 加 1 或 2 字节时，编码总长度仍等于上限。
        oversized = body["csv"][:-2] + suffix
        with pytest.raises(ValueError, match="16 MiB"):
            dispatch._check({**body, "csv": oversized})
    with source.open("ab") as stream:
        stream.write(b"1")
    with pytest.raises(ValueError):
        _params_for(source)


async def test_reject_large_http_body_before_queue(book: tuple[Path, bytes]) -> None:
    path, token = book
    app = service_app(dispatch.Local(path))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        result = await client.post(
            "/run/local",
            headers={"Authorization": "Bearer " + token.hex()},
            content=b" " * (dispatch.MAX_REQUEST_BYTES + 1),
        )
        assert result.status_code == 413
        assert (await client.get("/status")).json()["queue"]["accepted"] == 0


async def test_streamed_upload_budget_and_release(book: tuple[Path, bytes]) -> None:
    path, token = book
    app = service_app(dispatch.Local(path))
    release = asyncio.Event()
    active = [asyncio.Event() for _ in range(3)]

    async def hold(slot: asyncio.Event) -> AsyncIterator[bytes]:
        slot.set()
        await release.wait()
        yield b"{}"

    async def oversized() -> AsyncIterator[bytes]:
        block = b" " * 65536
        for _ in range(dispatch.MAX_REQUEST_BYTES // len(block) + 1):
            yield block

    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": "Bearer " + token.hex()},
        ) as client,
    ):
        # 缺少 Content-Length 的在途请求也要占用名额，且普通小单仍能通过。
        requests = [asyncio.create_task(client.post("/run/local", content=hold(s))) for s in active]
        try:
            await asyncio.wait_for(asyncio.gather(*(s.wait() for s in active)), timeout=5)
            assert (await client.post("/run/local", content=oversized())).status_code == 429
            body = {
                "book": "模拟账套",
                "operation": "import",
                "request_id": "small",
                "csv": base64.b64encode(large_journal(1)).decode(),
            }
            assert (await client.post("/run/local", json=body)).status_code == 200
        finally:
            release.set()
            results = await asyncio.gather(*requests)
        assert [r.status_code for r in results] == [400] * 3
        assert (await client.post("/run/local", content=oversized())).status_code == 413
        assert (await client.get("/status")).json()["queue"]["accepted"] == 4


def test_csv_errors_are_isolated(book: tuple[Path, bytes]) -> None:
    path, token = book
    invalid = [
        "",
        "éééé",
        "abcd!@#%",
        "A",
        "AAAA\nAAA",
        "A" * (dispatch._CHUNK - 4) + "YQ==Yg==",
        base64.b64encode(b"\xff\xfe\x00").decode(),
        base64.b64encode(large_journal(4) + b'"unterminated').decode(),
    ]
    req = {"book": "模拟账套", "operation": "import", "request_id": "single"}
    valid = {**req, "csv": base64.b64encode(large_journal(1)).decode()}
    jobs: list[dispatch.Request] = [(token, {**req, "csv": raw}) for raw in invalid]
    replies = dispatch.Local(path).process([*jobs, (b"x" * 32, valid), (token, valid)])
    assert [r[0] for r in replies] == [400] * len(invalid) + [403, 200]
    assert check(path)["凭证数"] == 1
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM finance_ha_requests").fetchone() == (1,)


def test_service_csv_without_plaintext_staging(
    book: tuple[Path, bytes], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path, maker = book
    reviewer = (tmp_path / "keys" / "reviewer.key").read_bytes()
    sample = Path(__file__).resolve().parents[1] / "src/warden_agent/finance/examples"
    service = dispatch.Local(path)
    streams: list[CsvUpload] = []

    class TrackedUpload(CsvUpload):
        def __init__(self) -> None:
            super().__init__()
            streams.append(self)

    def forbidden(*args: object, **kwargs: object) -> Never:
        pytest.fail("服务端上传内容处理期间禁止生成明文文件或读取任意路径")

    def encoded(name: str) -> str:
        content = (sample / name).read_text(encoding="utf-8-sig")
        return base64.b64encode(content.replace("\n", "\r\n").encode("utf-8-sig")).decode()

    payroll = {
        "book": "模拟账套",
        "operation": "submit",
        "request_id": "salary",
        "month": "2026-09",
        "csv": encoded("payroll_ready.csv"),
    }
    bank = {
        "book": "模拟账套",
        "operation": "reconcile",
        "request_id": "receipts",
        "csv": encoded("payroll_receipts.csv"),
    }
    journal = {
        "book": "模拟账套",
        "operation": "import",
        "request_id": "ledger",
        "csv": base64.b64encode(large_journal(1)).decode(),
    }
    bad = base64.b64encode(b"\xff\xfe").decode()
    with monkeypatch.context() as m:
        m.setattr(dispatch, "CsvUpload", TrackedUpload)
        m.setattr(Path, "open", forbidden)
        m.setattr(tempfile, "mkdtemp", forbidden)
        code, first = service.process([(maker, payroll)])[0]
        assert code == 200
        bank["batch"] = first["批次"]
        approve = {
            "book": "模拟账套",
            "operation": "approve",
            "request_id": "approved",
            "batch": first["批次"],
        }
        results = service.process(
            [
                (reviewer, approve),
                (reviewer, {**bank, "csv": bad}),
                (reviewer, bank),
                (maker, {**journal, "path": "C:/private.csv"}),
                (maker, {**journal, "csv": "AA==AAAA"}),
                (maker, journal),
                (maker, payroll),
            ]
        )
        assert [item[0] for item in results] == [200, 400, 200, 400, 400, 200, 200]
        assert results[2][1]["待复核项数"] == 0
        assert results[-1][1] == first
        assert len(streams) == 5 and all(stream.closed for stream in streams)
    checks = check(path)
    assert checks["工资批次"] == checks["凭证数"] == 1
