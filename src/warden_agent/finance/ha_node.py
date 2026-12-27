"""主备节点只在内存中试算。仲裁端确认任期、基础版本并持久化后才返回成功。"""

import hashlib
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from threading import Event, RLock
from uuid import uuid4

from warden_agent.finance.ha_dispatch import Data, Reply, Request, apply_batch
from warden_agent.finance.page_delta import apply_delta, build_delta, unpack_chain
from warden_agent.finance.standby import current_image, install_image, read_image, verify_image
from warden_agent.finance.vault import Vault


def _image_limit() -> int:
    value = os.environ.get("WARDEN_FINANCE_MAX_IMAGE_MIB", "256")
    if not value.isdecimal() or len(value) > 3 or not 64 <= int(value) <= 768:
        raise ValueError("WARDEN_FINANCE_MAX_IMAGE_MIB 须为 64 至 768 的整数")
    return int(value) * 1024 * 1024


MAX_IMAGE = _image_limit()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify(data: bytes, digest: str, cluster: str | None = None) -> None:
    if len(data) > MAX_IMAGE:
        raise ValueError(f"账库镜像超过 {MAX_IMAGE // (1024 * 1024)} MiB")
    checks = verify_image(data, digest)
    if checks.get("待交付"):
        raise ValueError("请先在原机完成所有待交付文件")
    if cluster is not None:
        with closing(sqlite3.connect(":memory:")) as db:
            db.deserialize(data)
            db.execute("PRAGMA trusted_schema=OFF")
            if db.execute("SELECT cluster FROM finance_ha_meta").fetchall() != [(cluster,)]:
                raise ValueError("镜像的集群标记不匹配")


def seed(source: Path, digest: str, cluster: str) -> bytes:
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(str(source) + suffix).exists():
            raise ValueError("仅接受独立快照，禁止使用活动账库")
    with source.open("rb") as stream:
        data = stream.read(MAX_IMAGE + 1)
    verify(data, digest)
    with closing(sqlite3.connect(":memory:")) as db:
        db.deserialize(data)
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("CREATE TABLE finance_ha_meta(cluster TEXT PRIMARY KEY NOT NULL)")
        db.execute("INSERT INTO finance_ha_meta VALUES (?)", (cluster,))
        db.commit()
        initial = db.serialize()
    verify(initial, sha(initial), cluster)
    return initial


class Unavailable(RuntimeError):
    """本节点无法证明当前提交权，客户端应携原请求编号重试。"""


class Node:
    def __init__(
        self,
        directory: Path,
        cluster: str,
        name: str,
        rpc: Callable[..., Data],
        *,
        vault: Vault | None = None,
    ):
        if name not in ("A", "B"):
            raise ValueError("节点编号只能为 A 或 B")
        self.directory = directory
        self.cluster = cluster
        self.owner = name + "-" + uuid4().hex
        self._rpc = rpc
        self._guard = RLock()
        self._role = "isolated"
        self._reason = "starting"
        self._term = 0
        self._image = b""
        self._revision = -1
        self._digest = ""
        self._vault = vault
        self._need_full = False
        self._sync = {
            "full_recoveries": 0,
            "sent_delta_bytes": 0,
            "sent_full_bytes": 0,
            "received_delta_bytes": 0,
            "received_full_bytes": 0,
            "delta_publications": 0,
            "delta_fetches": 0,
        }
        local = current_image(directory, cluster, vault=vault)
        if local:
            revision, digest, path = local
            data = read_image(path, vault)
            verify(data, digest, cluster)
            self._remember(revision, digest, data)

    def _remember(self, revision: int, digest: str, data: bytes) -> None:
        self._image = data
        self._revision = revision
        self._digest = digest

    def _install(self, head: Data, data: bytes) -> None:
        revision, digest = head["revision"], head["digest"]
        if head["cluster"] != self.cluster or revision <= self._revision:
            raise Unavailable("仲裁版本无效")
        verify(data, digest, self.cluster)
        install_image(self.directory, self.cluster, revision, digest, data, vault=self._vault)
        self._remember(revision, digest, data)

    def status(self) -> Data:
        with self._guard:
            return {
                "cluster": self.cluster,
                "node": self.owner[0],
                "role": self._role,
                "term": self._term,
                "revision": self._revision,
                "image_bytes": len(self._image),
                "max_image_bytes": MAX_IMAGE,
                "sync": dict(self._sync),
                "storage_encrypted": self._vault is not None,
                "digest": self._digest,
                "reason": self._reason,
            }

    def _call(self, op: str, **params: object) -> Data:
        head = self._rpc(op, cluster=self.cluster, **params)
        if bool(head.get("encrypted")) != (self._vault is not None):
            raise Unavailable("节点和仲裁的落盘加密模式不一致")
        if head["cluster"] != self.cluster or head["term"] < self._term:
            raise Unavailable("仲裁集群或任期不匹配")
        return head

    def _match(self, head: Data) -> None:
        if head["revision"] != self._revision or head["digest"] != self._digest:
            raise Unavailable("节点尚未同步")

    def _renew(self) -> None:
        renewed = self._call("renew", owner=self.owner, term=self._term)
        self._match(renewed)
        if renewed["owner"] != self.owner or renewed["term"] != self._term:
            raise Unavailable("任期失效")

    def _catch_up(self) -> Data:
        if self._image and not self._need_full:
            # 缓存或增量包损坏时本轮隔离，下次从同一仲裁重取完整、经认证的镜像。
            self._need_full = True
            head = self._call("fetch", revision=self._revision, digest=self._digest)
        else:
            head = self._call("fetch")
        payload = head.pop("data")
        if head.get("incremental"):
            chain = unpack_chain(payload, max_bytes=MAX_IMAGE)
            if not self._image or self._revision + len(chain) != head["revision"]:
                raise Unavailable("变更版本链不连续")
            data = self._image
            for delta in chain:
                data = apply_delta(data, delta, max_bytes=MAX_IMAGE)
            self._sync["received_delta_bytes"] += len(payload)
            self._sync["delta_fetches"] += 1
        else:
            data = payload
            self._sync["received_full_bytes"] += len(payload)
        self._install(head, data)
        if not head.get("incremental") and self._need_full:
            self._sync["full_recoveries"] += 1
        self._need_full = False
        return head

    def tick(self) -> None:
        with self._guard:
            try:
                head = self._call("status")
                if head["revision"] > self._revision:
                    head = self._catch_up()
                self._match(head)
                self._term = head["term"]
                if head["remaining"] <= 0 or not head["owner"]:
                    # 同步后磁盘可能损坏，接管前重新核实本机实际可用的镜像。
                    current = current_image(self.directory, self.cluster, vault=self._vault)
                    if current is None or current[:2] != (self._revision, self._digest):
                        raise Unavailable("本地镜像缺失或版本不一致")
                    head = self._call(
                        "acquire", owner=self.owner, revision=self._revision, digest=self._digest
                    )
                    self._match(head)
                    self._term = head["term"]
                elif head["owner"] == self.owner:
                    self._renew()
                self._role = "primary" if head["owner"] == self.owner else "standby"
                self._reason = ""
            except Exception as exc:
                self._role = "isolated"
                self._reason = type(exc).__name__

    def watch(self, stop: Event, interval: float) -> None:
        while not stop.is_set():
            self.tick()
            stop.wait(interval)

    def process(self, batch: list[Request]) -> list[Reply]:
        with self._guard:
            if self._role != "primary":
                raise Unavailable("请重试现任主节点")
            try:
                self._renew()
                with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
                    db.deserialize(self._image)
                    db.execute("PRAGMA trusted_schema=OFF")
                    db.execute("BEGIN IMMEDIATE")
                    replies, changed = apply_batch(db, batch)
                    db.commit()
                    if not changed:
                        self._renew()
                        return replies
                    data = db.serialize()
                digest = sha(data)
                verify(data, digest, self.cluster)
                delta = build_delta(self._image, data)
                incremental = len(delta) < len(data)
                payload = delta if incremental else data
                head = self._call(
                    "publish",
                    owner=self.owner,
                    term=self._term,
                    revision=self._revision,
                    digest=self._digest,
                    data=payload,
                    incremental=incremental,
                )
                if incremental:
                    self._sync["sent_delta_bytes"] += len(payload)
                    self._sync["delta_publications"] += 1
                else:
                    self._sync["sent_full_bytes"] += len(payload)
                if (
                    head["revision"] != self._revision + 1
                    or head["digest"] != digest
                    or head["term"] != self._term
                    or head["owner"] != self.owner
                ):
                    raise Unavailable("发布确认不一致")
                self._install(head, data)
                return replies
            except Exception as exc:
                self._role = "isolated"
                self._reason = type(exc).__name__
                raise Unavailable("未收到完整提交确认，使用原请求编号重试") from exc
