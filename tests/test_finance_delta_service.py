"""跨组件验收。使用真实仲裁库和节点，故障仅注入缓存或报文。"""

import base64
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance import arbiter as leases
from warden_agent.finance.arbiter import Arbiter, FencedError
from warden_agent.finance.ha_dispatch import Data, Request
from warden_agent.finance.ha_node import Node, _image_limit, seed, sha
from warden_agent.finance.ha_transport import execute
from warden_agent.finance.health import validate
from warden_agent.finance.replica import snapshot
from warden_agent.finance.standby import current_image, read_image
from warden_agent.finance.vault import Vault
from warden_agent.finance.workflow import init_book

GROUP = "0123456789abcdef" * 2
MARKER = "private-ledger-7"


class Cluster:
    def __init__(self, path: Path, history: int = 0):
        self.path = path
        self.vault = Vault(b"v" * 32)
        src = path / "local.db"
        init_book(src, MARKER, path / "keys", "甲", "乙", "丙")
        self.key = (path / "keys" / "maker.key").read_bytes()
        # 小账库三次改动的累计差量会比整库更大，增加既有历史页测试多版本补齐。
        if history:
            with closing(sqlite3.connect(src)) as db, db:
                db.execute("CREATE TABLE past(payload BLOB)")
                db.execute("INSERT INTO past VALUES(zeroblob(?))", (history,))
        target = path / "snapshot.db"
        info = snapshot(src, target, validate=validate)
        self.arb = Arbiter(path / "authority", ttl=60, vault=self.vault)
        self.arb.initialize(GROUP, seed(target, info["sha256"], GROUP))
        self.a = Node(path / "A", GROUP, "A", self.rpc, vault=self.vault)
        self.b = Node(path / "B", GROUP, "B", self.rpc, vault=self.vault)
        self.a.tick()
        self.b.tick()
        assert self.a.status()["role"] == "primary"
        assert self.b.status()["role"] == "standby"

    def rpc(self, op: str, **args: Any) -> Data:
        return execute(self.arb, op, **args)

    def write(self, number: int) -> None:
        csv = (
            "日期,凭证号,科目,类别,借方,贷方\n"
            f"2026-09-21,V{number},银行存款,资产,{number},\n"
            f"2026-09-21,V{number},服务收入,收入,,{number}\n"
        )
        job: Request = (
            self.key,
            {
                "book": MARKER,
                "operation": "import",
                "request_id": f"doc-{number}",
                "csv": base64.b64encode(csv.encode()).decode(),
            },
        )
        assert self.a.process([job])[0][1]["新增凭证数"] == 1


def test_delta_chain_encrypted_and_restart(tmp_path: Path) -> None:
    c = Cluster(tmp_path, history=1024 * 1024)
    for i in range(1, 4):
        c.write(i)
    assert c.a.status()["sync"]["delta_publications"] == 3
    c.b.tick()
    assert c.b.status()["sync"]["delta_fetches"] == 1
    head, data = c.arb.fetch(GROUP)
    assert head["revision"] == 3
    assert MARKER.encode() in data
    assert MARKER.encode() not in (tmp_path / "authority").read_bytes()
    for name in ("A", "B"):
        img = current_image(tmp_path / name, GROUP, vault=c.vault)
        assert img and img[:2] == (3, sha(data)) and MARKER.encode() not in img[2].read_bytes()
        assert read_image(img[2], c.vault) == data
        with pytest.raises(ValueError):
            read_image(img[2], Vault(b"w" * 32))
    c.b = Node(tmp_path / "B", GROUP, "B", c.rpc, vault=c.vault)
    c.b.tick()
    assert c.b.status()["sync"]["received_full_bytes"] == 0
    assert c.b.status()["role"] == "standby"
    for wrong in (None, Vault(b"w" * 32)):
        with pytest.raises(FencedError):
            Arbiter(tmp_path / "authority", vault=wrong).fetch(GROUP)
    bad = Node(tmp_path / "clear", GROUP, "A", c.rpc)
    bad.tick()
    assert bad.status()["role"] == "isolated"
    assert not (tmp_path / "clear").exists()


def test_expensive_chain_uses_full_image(tmp_path: Path) -> None:
    c = Cluster(tmp_path)
    for i in range(1, 7):
        c.write(i)
    c.b.tick()
    assert c.b.status()["sync"]["full_recoveries"] == 1
    assert c.b.status()["revision"] == 6
    assert c.b.status()["digest"] == c.a.status()["digest"]


def test_history_trim_falls_back_to_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(leases, "HISTORY", 1)
    c = Cluster(tmp_path)
    c.write(1)
    c.write(2)
    c.b.tick()
    assert c.b.status()["revision"] == 2
    assert c.b.status()["sync"]["full_recoveries"] == 1
    assert c.b.status()["digest"] == c.a.status()["digest"]
    with closing(sqlite3.connect(tmp_path / "authority")) as db:
        assert db.execute("select revision from finance_delta").fetchall() == [(2,)]


def test_damaged_cache_cannot_be_promoted(tmp_path: Path) -> None:
    c = Cluster(tmp_path)
    c.write(1)
    with closing(sqlite3.connect(tmp_path / "authority")) as db, db:
        db.execute("UPDATE finance_delta SET data=X'01'")
    c.b.tick()
    assert c.b.status()["role"] == "isolated"
    assert c.b.status()["revision"] == 0
    c.b.tick()
    assert c.b.status()["sync"]["full_recoveries"] == 1
    assert c.b.status()["digest"] == c.a.status()["digest"]


def test_invalid_publish_never_advances(tmp_path: Path) -> None:
    c = Cluster(tmp_path)
    start = c.arb.status(GROUP)
    with pytest.raises(ValueError):
        execute(
            c.arb,
            "publish",
            cluster=GROUP,
            owner=c.a.owner,
            term=start["term"],
            revision=0,
            digest=start["digest"],
            data=b"broken",
            incremental=True,
        )
    assert c.arb.status(GROUP)["revision"] == 0
    c.write(1)
    with pytest.raises(FencedError):
        execute(
            c.arb,
            "publish",
            cluster=GROUP,
            owner=c.a.owner,
            term=start["term"],
            revision=0,
            digest=start["digest"],
            data=b"broken",
            incremental=True,
        )
    assert c.arb.status(GROUP)["revision"] == 1


def test_limits_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WARDEN_FINANCE_MAX_IMAGE_MIB", "512")
    assert _image_limit() == 512 * 1024 * 1024
    for value in ("32", "0", "999", "-1", "xx"):
        monkeypatch.setenv("WARDEN_FINANCE_MAX_IMAGE_MIB", value)
        with pytest.raises(ValueError):
            _image_limit()
