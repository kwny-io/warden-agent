"""由真实临时账套核对服务透传、权限、归档、幂等和故障接管。"""

import argparse
import base64
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from warden_agent.finance.arbiter import Arbiter
from warden_agent.finance.books_transport import MAX_CONFIG, parse_books
from warden_agent.finance.ha_cli import _params, configure_ha
from warden_agent.finance.ha_dispatch import Data, Local, Request
from warden_agent.finance.ha_node import Node, Unavailable, seed
from warden_agent.finance.ha_transport import execute, service_app
from warden_agent.finance.health import validate
from warden_agent.finance.replica import snapshot
from warden_agent.finance.rule_engine import example_policy
from warden_agent.finance.workflow import init_book

DAY = "2026-09-30"
MONTH = "2026-09"
EXAMPLES = Path(__file__).parents[1] / "src" / "warden_agent" / "finance" / "examples"
COST: Data = {
    "events": [{"type": "purchase", "day": DAY, "id": "P", "sku": "M", "qty": 10, "amount": 1001}]
}
BUDGET: Data = {
    "events": [
        {
            "type": "set",
            "day": DAY,
            "id": "B",
            "department": "研发",
            "account": "差旅费",
            "period": MONTH,
            "amount_fen": 10000,
        }
    ]
}


def _preview(kind: str, config: Data | None = None) -> Data:
    if config is None:
        config = json.loads((EXAMPLES / f"books_{kind}.json").read_text(encoding="utf8"))
    return {"operation": "preview", "kind": kind, "as_of": DAY, "config": config}


def _encode(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _request(item: Data, identifier: str = "r1") -> Data:
    return {
        "operation": "books",
        "book": "甲",
        "request_id": identifier,
        "config": _encode(json.dumps(item, ensure_ascii=False).encode()),
    }


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "账套.db"
    init_book(path, "甲", tmp_path / "keys", "制单人", "复核人", "审计员")
    return path


def _key(db: Path, role: str = "maker") -> bytes:
    return (db.parent / "keys" / f"{role}.key").read_bytes()


def _ok(db: Path, item: Data, identifier: str, role: str = "maker") -> Data:
    code, result = Local(db).process([(_key(db, role), _request(item, identifier))])[0]
    assert code == 200, result
    return result


def _params_file(path: Path, *extra: str) -> Data:
    parser = argparse.ArgumentParser()
    configure_ha(parser)
    args = parser.parse_args(
        [
            "run",
            "--operation",
            "books",
            "--nodes",
            "http://127.0.0.1",
            "--cluster",
            "local",
            "--book",
            "甲",
            "--key",
            "maker.key",
            "--request-id",
            "cli1",
            "--config",
            str(path),
            *extra,
        ]
    )
    return _params(args)


async def test_cli_to_asgi_and_transaction_scope(db: Path) -> None:
    path = db.parent / "请求.json"
    content = json.dumps(_preview("asset"), ensure_ascii=False).encode("utf-8-sig")
    path.write_bytes(content)
    request = _params_file(path)
    assert request == {
        "book": "甲",
        "request_id": "cli1",
        "operation": "books",
        "config": _encode(content),
    }
    with pytest.raises(ValueError):
        _params_file(path, "--month", MONTH)
    path.unlink()
    init_book(db, "乙", db.parent / "keys2", "甲", "乙", "丙")
    app = service_app(Local(db))
    url = "/run/local"
    auth = {"Authorization": "Bearer " + _key(db).hex()}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as server,
    ):
        assert (await server.post(url, json=request)).status_code == 403
        duplicate = b'{"book":"ignored",' + json.dumps(request).encode()[1:]
        assert (await server.post(url, content=duplicate, headers=auth)).status_code == 400
        assert (
            await server.post(url, json={**request, "book": "乙"}, headers=auth)
        ).status_code == 403
        reply = await server.post(url, json=request, headers=auth)
        assert reply.status_code == 200 and reply.json()["模块"] == "asset"
        assert (await server.post(url, json=request, headers=auth)).json() == reply.json()
        changed = {**request, "config": _request(_preview("salary"))["config"]}
        assert (await server.post(url, json=changed, headers=auth)).status_code == 400
        assert (
            await server.post(url, json={**request, "path": str(path)}, headers=auth)
        ).status_code == 400
        assert (
            await server.post(url, json={**request, "config": str(path)}, headers=auth)
        ).status_code == 400
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT count(*) FROM finance_ha_requests").fetchone() == (1,)
        assert conn.execute(
            "SELECT count(*) FROM finance_journal_audit_log WHERE action='book_preview'"
        ).fetchone() == (1,)


@pytest.mark.parametrize("kind", ["opening", "trade", "asset", "salary", "cost", "budget"])
def test_transaction_review_and_replay(db: Path, kind: str) -> None:
    item = _preview(kind, {"cost": COST, "budget": BUDGET}.get(kind))
    preview = _ok(db, item, "preview")
    inspected = _ok(db, {**item, "operation": "inspect"}, "inspect", "reviewer")
    assert inspected["摘要"] == preview["摘要"]
    confirm = {**item, "operation": "confirm", "digest": preview["摘要"]}
    attempts = [(_key(db, role), _request(confirm, "confirm")) for role in ("auditor", "reviewer")]
    assert [r[0] for r in Local(db).process(attempts)] == [403, 403]
    if kind == "budget":
        assert Local(db).process([(_key(db), _request(confirm, "confirm"))])[0][0] == 403
    assert _ok(db, {**confirm, "operation": "review"}, "review", "reviewer")["复核通过"]
    committed = _ok(db, confirm, "confirm")
    assert _ok(db, confirm, "confirm") == committed
    seq = committed["档案序号"]
    assert _ok(db, {"operation": "archives"}, "index")["档案"] == [
        {"序号": seq, "模块": kind, "业务日": DAY}
    ]
    replay = _ok(db, {"operation": "replay", "seq": seq}, "replay", "reviewer")
    assert replay["历史校验"] == "重算一致" and replay["结果"] == preview["计划"]


@pytest.mark.parametrize("event", ["estimate", "shortage", "surplus", "returns", "writeoffs"])
def test_risky_events_require_review_even_without_new_voucher(db: Path, event: str) -> None:
    if event in {"returns", "writeoffs"}:
        bill = {"id": "I", "party": "C", "day": DAY, "due": DAY, "amount": 11300, "tax": 1300}
        cfg: Data = {"parties": [{"id": "C", "side": "AR", "name": "甲"}], "invoices": [bill]}
        kind = "trade"
        changed = {**cfg, event: [{"id": "R", "day": "2026-10-01", "invoice": "I", "amount": 1130}]}
    else:
        kind = "asset"
        card = {"id": "A", "name": "设备", "day": DAY, "cost": 12000, "months": 12}
        cfg = {"assets": [card]}
        if event == "surplus":
            changed = {
                "assets": [card, {**card, "id": "B", "origin": "surplus", "day": "2026-10-01"}]
            }
        else:
            change: Data = {"id": "E", "day": "2026-10-01", "asset": "A", "type": event}
            if event == "estimate":
                change["remaining_months"] = 5
                changed = {**cfg, "events": [change]}
            else:
                missing = {**change, "id": "I", "type": "inventory", "found": False}
                changed = {**cfg, "events": [missing, change]}
    initial = _preview(kind, cfg)
    digest = _ok(db, initial, "first")["摘要"]
    _ok(db, {**initial, "operation": "confirm", "digest": digest}, "first-save")
    item = {**_preview(kind, changed), "as_of": "2026-10-01"}
    preview = _ok(db, item, "preview")
    assert preview["规则结论"] == "review"
    count = 0 if event == "estimate" else 1
    assert preview["预计新增"] == count
    confirm = {**item, "operation": "confirm", "digest": preview["摘要"]}
    assert Local(db).process([(_key(db), _request(confirm, "save"))])[0][0] == 403
    _ok(db, {**confirm, "operation": "review"}, "review", "reviewer")
    saved = _ok(db, confirm, "save")
    assert saved["新增凭证数"] == count
    assert (
        _ok(db, {"operation": "replay", "seq": saved["档案序号"]}, "history")["历史校验"]
        == "重算一致"
    )
    assert _ok(db, {**item, "as_of": "2026-10-31"}, "next")["规则结论"] == "allow"


def test_publish_reports_and_adjustment(db: Path) -> None:
    policy = {"operation": "publish", "as_of": DAY, "config": example_policy()}
    assert Local(db).process([(_key(db), _request(policy))])[0][0] == 403
    saved = _ok(db, policy, "policy", "reviewer")
    replay = _ok(db, {"operation": "replay", "seq": saved["档案序号"]}, "history", "reviewer")
    assert replay["结果"] == example_policy()
    content = (
        "日期,凭证号,科目,类别,借方,贷方\n"
        "2026-09-01,J1,银行存款,资产,10,\n"
        "2026-09-01,J1,收入,收入,,10\n"
    )
    legacy = {
        "book": "甲",
        "operation": "import",
        "request_id": "import",
        "csv": _encode(content.encode()),
    }
    assert Local(db).process([(_key(db), legacy)])[0][0] == 200
    for op in ("ledger", "statements", "outlook", "dimensions"):
        item: Data = {"operation": op, "start": MONTH, "end": MONTH}
        if op == "dimensions":
            item["config"] = {
                "accounts": [
                    {"code": "1002", "name": "银行存款", "kind": "资产"},
                    {"code": "6001", "name": "收入", "kind": "收入"},
                ]
            }
        result = _ok(db, item, op, "auditor")
        assert result["账套"] == "甲" and "台账核对" in result["结果"]
    item = _preview("adjust", {"action": "reverse", "voucher": 1, "reason": "金额更正"})
    preview = _ok(db, item, "preview")
    assert preview["规则结论"] == "review"
    reviewed = _ok(
        db, {**item, "operation": "review", "digest": preview["摘要"]}, "review", "reviewer"
    )
    committed = _ok(db, {**item, "operation": "confirm", "digest": reviewed["摘要"]}, "confirm")
    assert committed["新增凭证数"] == 1
    assert (
        _ok(db, {"operation": "replay", "seq": committed["档案序号"]}, "replay")["历史校验"]
        == "重算一致"
    )


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"[]",
        b"\xff",
        b"null",
        b'{"operation":"archives","operation":"archives"}',
        b'{"operation":"ledger","start":"2026-09","end":"2026-09","config":{"x":1,"x":2}}',
        b'{"operation":"ledger","start":"2026-09","end":"2026-09","config":{"nested":[{"input_path":"x"}]}}',
        b'{"operation":"ledger","start":"2026-09","end":"2026-09","config":"/etc/private"}',
        b'{"operation":"archives","book":"override"}',
        b'{"operation":"archives","token":"override"}',
        b'{"operation":"archives","filename":"server.csv"}',
        b'{"operation":"archives","x":1.0}',
        b'{"operation":"archives","x":NaN}',
        b'{"operation":"archives","x":"\\ud800"}',
        b'{"operation":"export"}',
        b'{"operation":"replay","seq":true}',
        b'{"operation":"replay","seq":0}',
        b'{"operation":"preview","kind":[],"as_of":"2026-09-01","config":{}}',
        b'{"operation":"confirm","kind":"asset","as_of":"2026-09-01","config":{},"digest":"x"}',
        b'{"operation":"publish","as_of":"2026-02-30","config":{}}',
        b'{"operation":"archives","x":' + b"[" * 70 + b"]" * 70 + b"}",
    ],
)
def test_malformed_config_rejected_by_client_and_server(db: Path, raw: bytes) -> None:
    path = db.parent / "bad.json"
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        _params_file(path)
    good = _request({"operation": "archives"})
    bad = {**good, "config": _encode(raw)}
    results = Local(db).process([(_key(db), bad), (_key(db), good)])
    assert [x[0] for x in results] == [400, 200]


def test_size_limit_and_mixed_batch(db: Path) -> None:
    # 8 MiB 原文与多一字节的文件编码后长度相同，须检查填充。
    path = db.parent / "limit.json"
    raw = b'{"operation":"archives"}'.ljust(MAX_CONFIG)
    assert parse_books(raw) == {"operation": "archives"}
    path.write_bytes(raw + b" ")
    with pytest.raises(ValueError, match="8 MiB"):
        _params_file(path)
    good = _request({"operation": "archives"})
    token = _key(db)
    values = [_encode(raw + b" "), _encode(raw + b"    "), "!!!!", "not_base64", [], _encode(raw)]
    batch: list[Request] = [(token, {**good, "config": value}) for value in values]
    assert [status for status, _ in Local(db).process(batch)] == [400, 400, 400, 400, 400, 200]


def test_confirm_loss_and_retry_after_takeover(db: Path) -> None:
    cluster = "a" * 32
    path = db.parent / "snapshot.db"
    info = snapshot(db, path, validate=validate)
    now = 10.0
    arb = Arbiter(db.parent / "arb", clock=lambda: now, ttl=3)
    arb.initialize(cluster, seed(path, info["sha256"], cluster))
    drop = False

    def rpc(op: str, **args: Any) -> Data:
        nonlocal drop
        result = execute(arb, op, **args)
        if op == "publish" and drop:
            drop = False
            raise ConnectionError("已提交但确认回执丢失")
        return result

    a, b = (Node(db.parent / n, cluster, n, rpc) for n in ("A", "B"))
    a.tick()
    b.tick()
    token = _key(db)
    item = _preview("opening")
    code, preview = a.process([(token, _request(item))])[0]
    assert code == 200
    confirm = token, _request({**item, "operation": "confirm", "digest": preview["摘要"]}, "save")
    drop = True
    with pytest.raises(Unavailable):
        a.process([confirm])
    now += 4
    b.tick()
    status, saved = b.process([confirm])[0]
    assert status == 200 and saved["新增凭证数"] == 1
    assert arb.status(cluster)["revision"] == 2
    assert b.process([confirm])[0] == (200, saved)
    assert arb.status(cluster)["revision"] == 2
    code, report = b.process(
        [(token, _request({"operation": "replay", "seq": saved["档案序号"]}, "check"))]
    )[0]
    assert code == 200 and report["历史校验"] == "重算一致"
