"""单一仲裁主机的整库提交栅栏。仅由管理员显式初始化，身份认证由上层负责。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from sys import float_info
from typing import Any

from warden_agent.finance.page_delta import pack_chain
from warden_agent.finance.transactions import transaction
from warden_agent.finance.vault import Vault

# 增量只作为传输缓存。权威快照和提交栅栏始终在同一个SQLite事务内更新。
HISTORY = 32
CACHE_BYTES = 96 * 1024 * 1024

State = dict[str, Any]


class FencedError(RuntimeError):
    """当前请求不能取得或行使提交权。"""


def _require(ok: bool, message: str) -> None:
    if not ok:
        raise FencedError(message)


def _number(value: float) -> float:
    _require(type(value) in (int, float) and 0 <= value <= float_info.max, "时间值无效")
    return float(value)


def _hash(data: bytes) -> str:
    _require(isinstance(data, bytes) and bool(data), "快照必须是非空字节串")
    return hashlib.sha256(data).hexdigest()


def _report(s: State) -> State:
    result = {k: s[k] for k in ("cluster", "owner", "term", "revision", "digest")}
    if s.get("encrypted"):
        result["encrypted"] = True
    result["remaining"] = max(0.0, s["until"] - s["seen"])
    return result


def _save(db: sqlite3.Connection, s: State, vault: Vault | None) -> None:
    raw = json.dumps(s, sort_keys=True, allow_nan=False).encode()
    if vault:
        raw = vault.seal(raw, b"authority:" + s["cluster"].encode())
    db.execute(
        """INSERT INTO authority VALUES(1,?,?)
           ON CONFLICT(id) DO UPDATE SET state=excluded.state, seal=excluded.seal""",
        (raw, _hash(raw)),
    )


def _advance(s: State, now: float) -> str:
    # 连被拒绝请求观察到的过期也要落盘，避免回拨或重启让旧租约复活。
    if now < s["seen"]:
        s["owner"], s["until"] = "", 0.0
        return "仲裁时钟倒退，撤销租约"
    s["seen"] = now
    if now >= s["until"]:
        s["owner"], s["until"] = "", 0.0
    return ""


class Arbiter:
    def __init__(
        self,
        path: Path,
        *,
        ttl: float = 6.0,
        clock: Callable[[], float] = time.time,
        vault: Vault | None = None,
    ) -> None:
        _require(not str(path).startswith(("//", "\\\\")), "仲裁库必须位于本机")
        self.path = path.absolute()
        self.ttl = _number(ttl)
        _require(self.ttl > 0 and callable(clock), "租期或时钟无效")
        self.clock = clock
        self.vault = vault

    def _encode(self, data: bytes, label: str) -> bytes:
        return self.vault.seal(data, label.encode()) if self.vault else data

    def _decode(self, data: bytes, label: str) -> bytes:
        if self.vault is None:
            return data
        try:
            return self.vault.open(data, label.encode())
        except Exception as exc:
            raise FencedError("仲裁数据认证失败") from exc

    def _cache(
        self, db: sqlite3.Connection, cluster: str, revision: int, digest: str, delta: bytes | None
    ) -> None:
        db.execute("""CREATE TABLE IF NOT EXISTS finance_delta(
            revision INTEGER PRIMARY KEY, base_digest TEXT NOT NULL, data BLOB NOT NULL)""")
        if not delta or len(delta) > CACHE_BYTES:
            db.execute("DELETE FROM finance_delta")
            return
        payload = self._encode(delta, f"delta:{cluster}:{revision}:{digest}")
        db.execute("INSERT INTO finance_delta VALUES (?,?,?)", (revision, digest, payload))
        total = 0
        for rev, size in db.execute(
            "SELECT revision,length(data) FROM finance_delta ORDER BY revision DESC"
        ).fetchall():
            total += size
            if total > CACHE_BYTES or rev <= revision - HISTORY:
                db.execute("DELETE FROM finance_delta WHERE revision<=?", (rev,))
                break

    def _changes(
        self, db: sqlite3.Connection, s: State, revision: int, digest: str, image_size: int
    ) -> bytes | None:
        gap = s["revision"] - revision
        if (
            not (0 < gap <= HISTORY)
            or not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='finance_delta'"
            ).fetchone()
        ):
            return None
        meta = db.execute(
            """SELECT revision,base_digest,length(data) FROM finance_delta
            WHERE revision>? AND revision<=? ORDER BY revision""",
            (revision, s["revision"]),
        ).fetchall()
        if (
            len(meta) != gap
            or meta[0][1] != digest
            or sum(r[2] for r in meta) >= min(image_size, CACHE_BYTES)
        ):
            return None
        items = []
        for rev, base, _ in meta:
            data = db.execute("SELECT data FROM finance_delta WHERE revision=?", (rev,)).fetchone()[
                0
            ]
            items.append(self._decode(data, f"delta:{s['cluster']}:{rev}:{base}"))
        packed = pack_chain(items)
        return packed if len(packed) < image_size else None

    @contextmanager
    def _db(self, cluster: str, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        _require(
            isinstance(cluster, str) and bool(re.fullmatch("[0-9a-f]{32}", cluster)), "集群标识无效"
        )
        try:
            if create:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                for suffix in ("", "-wal", "-shm", "-journal"):
                    _require(not os.path.lexists(str(self.path) + suffix), "仲裁库或旁文件已存在")
                self.path.touch(mode=0o600, exist_ok=False)
            # mode=rw，不在缺库时创建空库。每次请求独占一个 SQLite 写事务。
            with transaction(self.path, wait_seconds=min(self.ttl, 5.0)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                yield db
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError) as exc:
            raise FencedError("仲裁库不可用或数据无效，拒绝操作") from exc

    def initialize(self, cluster: str, data: bytes) -> State:
        digest = _hash(data)
        with self._db(cluster, create=True) as db:
            db.execute(
                "CREATE TABLE authority(id INTEGER PRIMARY KEY CHECK(id=1),state BLOB,seal TEXT)"
            )
            db.execute("CREATE TABLE image(id INTEGER PRIMARY KEY CHECK(id=1),data BLOB)")
            db.execute("INSERT INTO image VALUES(1,?)", (self._encode(data, f"image:{cluster}:0"),))
            s = {
                "cluster": cluster,
                "encrypted": self.vault is not None,
                "owner": "",
                "term": 0,
                "revision": 0,
                "digest": digest,
                "seen": _number(self.clock()),
                "until": 0.0,
            }
            _save(db, s, self.vault)
        return _report(s)

    def _run(
        self,
        cluster: str,
        op: str,
        owner: str = "",
        term: int = 0,
        revision: int = 0,
        digest: str = "",
        data: bytes = b"",
        delta: bytes | None = None,
    ) -> tuple[State, bytes]:
        if op in ("acquire", "renew", "publish"):
            _require(
                isinstance(owner, str)
                and bool(owner.strip())
                and owner.isprintable()
                and owner == owner.strip(),
                "主机实例标识无效",
            )
        if op in ("acquire", "publish"):
            _require(type(revision) is int and revision >= 0, "基础版本无效")
            _require(isinstance(digest, str), "基础摘要无效")
        if op in ("renew", "publish"):
            _require(type(term) is int and term > 0, "任期无效")
        new_hash = _hash(data) if op == "publish" else ""
        image = b""
        incremental = False
        with self._db(cluster) as db:
            row = db.execute(
                "SELECT state,seal,length(data) FROM authority JOIN image USING(id) WHERE id=1"
            ).fetchone()
            if not row or not row[2] or _hash(row[0]) != row[1]:
                raise FencedError("仲裁状态缺失或损坏")
            s: State = json.loads(self._decode(row[0], f"authority:{cluster}"))
            _require(bool(s.get("encrypted")) == (self.vault is not None), "仲裁存储密钥配置不一致")
            _require(s["cluster"] == cluster, "集群不匹配")
            # 续约与状态查询无需搬运整库。取库、接管、替换快照前核验实际内容。
            if op == "sync":
                change = self._changes(db, s, revision, digest, row[2])
                if change is not None:
                    image = change
                    incremental = True
            if not incremental and op in ("sync", "fetch", "acquire", "publish"):
                stored = db.execute("SELECT data FROM image WHERE id=1").fetchone()[0]
                image = self._decode(stored, f"image:{cluster}:{s['revision']}")
                _require(_hash(image) == s["digest"], "仲裁快照摘要不一致")

            error = _advance(s, _number(self.clock()))
            if not error:
                if op in ("renew", "publish") and (owner != s["owner"] or term != s["term"]):
                    error = "主机实例、任期不匹配或租约已过期"
                elif op == "acquire" and s["owner"]:
                    error = "已有有效主机"
                elif op in ("acquire", "publish") and (
                    revision != s["revision"] or digest != s["digest"]
                ):
                    error = "基础版本或摘要不匹配，请重新同步"
                elif op in ("acquire", "renew"):
                    until = s["seen"] + self.ttl
                    _require(math.isfinite(until) and until > s["seen"], "租约期限无效")
                    s.update(owner=owner, until=until, term=s["term"] + int(op == "acquire"))
                elif op == "publish":
                    # 写大快照可能耗尽租期。回滚数据时仍要提交撤销租约的状态。
                    db.execute("SAVEPOINT publishing")
                    encoded = self._encode(data, f"image:{cluster}:{revision + 1}")
                    db.execute("UPDATE image SET data=? WHERE id=1", (encoded,))
                    self._cache(db, cluster, revision + 1, digest, delta)
                    error = _advance(s, _number(self.clock()))
                    if error or not s["owner"]:
                        db.execute("ROLLBACK TO publishing")
                        error = error or "写入期间租约已过期"
                    else:
                        s.update(revision=revision + 1, digest=new_hash)
                    db.execute("RELEASE publishing")
            _save(db, s, self.vault)
        if error:
            raise FencedError(error)
        result = _report(s)
        if incremental:
            result["incremental"] = True
        return result, image

    def fetch_since(self, cluster: str, revision: int, digest: str) -> tuple[State, bytes]:
        _require(
            type(revision) is int and 0 <= revision < 2**63 and isinstance(digest, str),
            "增量基线无效",
        )
        return self._run(cluster, "sync", revision=revision, digest=digest)

    def status(self, cluster: str) -> State:
        return self._run(cluster, "status")[0]

    def fetch(self, cluster: str) -> tuple[State, bytes]:
        return self._run(cluster, "fetch")

    def acquire(self, cluster: str, owner: str, revision: int, digest: str) -> State:
        return self._run(cluster, "acquire", owner, revision=revision, digest=digest)[0]

    def renew(self, cluster: str, owner: str, term: int) -> State:
        return self._run(cluster, "renew", owner, term)[0]

    def publish(
        self,
        cluster: str,
        owner: str,
        term: int,
        revision: int,
        digest: str,
        data: bytes,
        *,
        delta: bytes | None = None,
    ) -> State:
        return self._run(cluster, "publish", owner, term, revision, digest, data, delta)[0]
