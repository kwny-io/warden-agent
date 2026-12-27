"""账套主备在断网、丢回执和延迟旧主提交下的业务验收。"""

import base64
import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from warden_agent.cli import main
from warden_agent.finance.arbiter import Arbiter
from warden_agent.finance.ha_dispatch import Data, Local, Request
from warden_agent.finance.ha_node import Node, Unavailable, seed
from warden_agent.finance.ha_transport import endpoint, execute, service_app, submit, witness_app
from warden_agent.finance.health import check, validate
from warden_agent.finance.replica import snapshot
from warden_agent.finance.standby import current_image, verify_image
from warden_agent.finance.transactions import enable_wal
from warden_agent.finance.workflow import init_book, open_payroll

CLUSTER = "1" * 32
MONTH = "2026-09"


def _request(token: bytes, number: str, amount: int = 100) -> Request:
    data = (
        "日期,凭证号,科目,类别,借方,贷方\n"
        f"2026-09-01,{number},银行存款,资产,{amount},\n"
        f"2026-09-01,{number},收入,收入,,{amount}\n"
    )
    return token, {
        "book": "demo",
        "operation": "import",
        "request_id": number,
        "csv": base64.b64encode(data.encode()).decode(),
    }


class Pair:
    def __init__(self, root: Path):
        db = root / "db"
        init_book(db, "demo", root / "keys", "甲", "乙", "丙")
        self.token = (root / "keys" / "maker.key").read_bytes()
        path = root / "snapshot.db"
        image = snapshot(db, path, validate=validate)
        self.now = 10.0
        self.arb = Arbiter(root / "arb.db", clock=lambda: self.now, ttl=3)
        self.arb.initialize(CLUSTER, seed(path, image["sha256"], CLUSTER))
        self.before: Callable[[], None] | None = None
        self.drop = False
        self.a = Node(root / "A", CLUSTER, "A", self.rpc)
        self.b = Node(root / "B", CLUSTER, "B", self.rpc)
        self.a.tick()
        self.b.tick()
        assert self.a.status()["role"] == "primary"
        assert self.b.status()["role"] == "standby"

    def rpc(self, op: str, **args: Any) -> Data:
        if op == "publish" and self.before:
            callback, self.before = self.before, None
            callback()
        head = execute(self.arb, op, **args)
        if op == "publish" and self.drop:
            self.drop = False
            raise ConnectionError("确认消息丢失")
        return head

    def count(self) -> int:
        head, data = self.arb.fetch(CLUSTER)
        return int(verify_image(data, head["digest"])["凭证数"])


def test_confirm_lost_then_takeover(tmp_path: Path) -> None:
    pair = Pair(tmp_path)
    request = _request(pair.token, "v1")
    pair.drop = True
    with pytest.raises(Unavailable):
        pair.a.process([request])
    assert pair.count() == 1
    pair.now += 4
    pair.b.tick()
    status, result = pair.b.process([request])[0]
    assert status == 200 and result["新增凭证数"] == 1
    assert pair.arb.status(CLUSTER)["revision"] == 1
    assert pair.b.process([_request(pair.token, "v1", 500)])[0][0] == 400
    assert pair.count() == 1
    pair.a.tick()
    assert pair.a.status()["role"] == "standby"
    assert pair.a.status()["digest"] == pair.b.status()["digest"]


def test_paused_writer_cannot_commit_after_successor(tmp_path: Path) -> None:
    pair = Pair(tmp_path)

    def suspend() -> None:
        pair.now += 4
        pair.b.tick()
        assert pair.b.process([_request(pair.token, "winner")])[0][0] == 200

    pair.before = suspend
    with pytest.raises(Unavailable):
        pair.a.process([_request(pair.token, "old")])
    assert pair.count() == 1
    assert pair.arb.status(CLUSTER)["owner"] == pair.b.owner
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(pair.arb.fetch(CLUSTER)[1])
        assert db.execute("SELECT number FROM finance_vouchers").fetchall() == [("winner",)]


def test_corrupt_standby_rechecks_disk_before_acquire(tmp_path: Path) -> None:
    pair = Pair(tmp_path)
    local = current_image(tmp_path / "B", CLUSTER)
    assert local
    local[2].write_bytes(b"broken")
    pair.now += 4
    pair.b.tick()
    assert pair.b.status()["role"] == "isolated"
    assert not pair.arb.status(CLUSTER)["owner"]
    with pytest.raises(Unavailable):
        pair.b.process([_request(pair.token, "damaged")])
    pair.a.tick()
    assert pair.a.status()["role"] == "primary"
    assert pair.count() == 0


def test_only_one_node_partitioned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pair = Pair(tmp_path)

    def offline(op: str, **kwargs: Any) -> Data:
        raise ConnectionError("只有 A 无法访问仲裁")

    with monkeypatch.context() as m:
        m.setattr(pair.a, "_rpc", offline)
        with pytest.raises(Unavailable):
            pair.a.process([_request(pair.token, "lost")])
        assert pair.a.status()["role"] == "isolated"
        pair.b.tick()
        assert pair.b.status()["role"] == "standby"
        pair.now += 4
        pair.b.tick()
        assert pair.b.process([_request(pair.token, "ok")])[0][0] == 200
    pair.a.tick()
    assert pair.a.status()["role"] == "standby"
    assert pair.a.status()["revision"] == 1
    assert pair.a.status()["digest"] == pair.b.status()["digest"]
    assert pair.count() == 1


def test_replica_is_not_local_book(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("uvicorn.run", lambda *a, **kw: pytest.fail("不得启动镜像写入服务"))
    Pair(tmp_path)
    local = current_image(tmp_path / "A", CLUSTER)
    assert local
    path = local[2]
    with (
        pytest.raises(sqlite3.OperationalError, match="集群"),
        open_payroll(path, "demo", tmp_path / "keys" / "maker.key"),
    ):
        pytest.fail("不能直接修改镜像")
    with pytest.raises(sqlite3.OperationalError, match="集群"):
        enable_wal(path)
    assert current_image(tmp_path / "A", CLUSTER) == local
    with pytest.raises(SystemExit) as exc:
        main(["finance-ha", "local", "--db", str(path), "--port", "56789"])
    assert exc.value.code == 2


def test_local_isolation_and_receipts(tmp_path: Path) -> None:
    pair = Pair(tmp_path)
    job = _request(pair.token, "v1")
    conflict = _request(pair.token, "v1", 123)
    conflict[1]["request_id"] = "another"
    denied = _request((tmp_path / "keys" / "reviewer.key").read_bytes(), "denied")
    path = tmp_path / "db"
    results = Local(path).process(
        [job, denied, conflict, (b"0" * 32, job[1]), job, _request(pair.token, "v2")]
    )
    assert [r[0] for r in results] == [200, 403, 400, 403, 200, 200]
    assert results[0] == results[4]
    assert check(path)["凭证数"] == 2
    assert Local(path).process([job])[0] == results[0]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM finance_ha_requests").fetchone() == (2,)


async def test_endpoints_and_secrets(tmp_path: Path) -> None:
    pair = Pair(tmp_path)
    secret = b"x" * 32
    auth = {"Authorization": "Bearer " + secret.hex()}
    user = {"Authorization": "Bearer " + pair.token.hex()}
    args = {"cluster": CLUSTER}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=witness_app(pair.arb, secret)), base_url="http://test"
    ) as witness:
        assert (await witness.post("/rpc/fetch", headers=user, json=args)).status_code == 403
        assert (await witness.post("/rpc/initialize", headers=auth, json=args)).status_code == 400
        assert (await witness.post("/rpc/status", headers=auth, json=args)).status_code == 200
        assert (
            await witness.post("/rpc/status", headers=auth, content=b"x" * 4100)
        ).status_code == 413
    app = service_app(Local(tmp_path / "db"))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as server,
    ):
        body = _request(pair.token, "V1")[1]
        assert (await server.post("/run/local", json=body, headers=auth)).status_code == 403
        assert (await server.post("/run/local", json=body, headers=user)).status_code == 200
        body["path"] = "C:/other.csv"
        assert (await server.post("/run/local", json=body, headers=user)).status_code == 400
        assert (await server.post("/run/local", json=body)).status_code == 403
        assert (await server.post("/run/other", json=body, headers=user)).status_code == 404
        assert (await server.get("/status")).json()["queue"]["accepted"] == 3


@pytest.mark.parametrize(
    "address",
    [
        "http://192.0.2.1",
        "http://localhost",
        "https://a@host",
        "http://127.0.0.1/other",
        "file:///tmp",
        "https://x?key=abc",
    ],
)
def test_forbid_addresses(address: str) -> None:
    with pytest.raises(ValueError):
        endpoint(address)


@pytest.mark.parametrize(
    ("version", "warn"),
    [
        ((3, 45, 3), True),
        ((3, 51, 2), True),
        ((3, 44, 6), False),
        ((3, 50, 7), False),
        ((3, 51, 3), False),
    ],
)
def test_wal_notice(
    monkeypatch: pytest.MonkeyPatch, version: tuple[int, int, int], warn: bool
) -> None:
    from warden_agent.finance.ops_cli import wal_advice

    monkeypatch.setattr(sqlite3, "sqlite_version_info", version)
    assert bool(wal_advice("wal")) == warn
    assert not wal_advice("delete")


def test_route_with_same_id() -> None:
    seen = []

    def send(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        if request.url.host == "a":
            return httpx.Response(503)
        return httpx.Response(200, json={"ok": True})

    token, req = _request(b"x" * 32, "v1")
    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        assert submit(client, ["https://a", "https://b"], CLUSTER, token, req)["ok"]
    assert seen == [req, req]


def test_cli_init(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    init_book(tmp_path / "source", "demo", tmp_path / "keys", "甲", "乙", "丙")
    snap = tmp_path / "snap"
    meta = snapshot(tmp_path / "source", snap, validate=validate)
    args = [
        "finance-ha",
        "init",
        "--snapshot",
        str(snap),
        "--state",
        str(tmp_path / "state"),
        "--secret",
        str(tmp_path / "secret"),
        "--sha256",
    ]
    with pytest.raises(SystemExit):
        main([*args, "0" * 64])
    assert not (tmp_path / "secret").exists()
    main([*args, meta["sha256"]])
    assert len(json.loads(capsys.readouterr().out)["cluster"]) == 32
    assert (tmp_path / "secret").stat().st_size == 32
    with pytest.raises(SystemExit):
        main([*args, meta["sha256"]])
