"""PostgreSQL 财务业务。每次调用独立连接，写入按账套串行，读检查使用一致快照。"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from warden_agent.finance import ha_dispatch, health
from warden_agent.finance.workflow import _digest, _private_file

if TYPE_CHECKING:
    from warden_agent.finance.pg_schema import Connection, PgSession


def _lock_key(schema: str, book: str) -> int:
    raw = hashlib.sha256(f"warden.finance:{schema}:{book}".encode()).digest()
    return int.from_bytes(raw[:8], "big", signed=True)


class PgFinance:
    """DSN 由部署方提供。实例只保存连接配置，不在线程之间共享数据库连接。"""

    cluster = "postgres"

    def __init__(self, dsn: str, schema: str = "warden_finance") -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("请明确指定 PostgreSQL 连接配置")
        if (
            not isinstance(schema, str)
            or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,62}", schema)
            or schema.lower().startswith("pg_")
            or schema.lower() in {"public", "information_schema"}
        ):
            raise ValueError("请使用有效且独立的财务模式名")
        self._dsn = dsn
        self.schema = schema

    def _connect(self) -> Connection:
        import psycopg

        return psycopg.connect(self._dsn, autocommit=True, connect_timeout=10)

    def prepare_schema(self) -> None:
        """首次启用或迁移前建表，允许先建空库再导入已有身份。"""
        from warden_agent.finance.pg_schema import install_schema

        with self._connect() as conn:
            install_schema(conn, self.schema)

    def initialize(self, book: str, keys: Path, maker: str, reviewer: str, auditor: str) -> None:
        actors = {"maker": maker, "reviewer": reviewer, "auditor": auditor}
        if (
            any(
                not isinstance(s, str) or not s or not s.isprintable() or s != s.strip()
                for s in (book, *actors.values())
            )
            or len(book) > 256
        ):
            raise ValueError("账套和人员标识必须有效，账套名最多 256 字符")
        if len({s.casefold() for s in actors.values()}) != 3:
            raise ValueError("制单、复核和审计人员须各不相同")
        self.prepare_schema()
        with self.transaction([book]) as db:
            if db.execute("SELECT 1 FROM payroll_access WHERE book=?", (book,)).fetchone():
                raise ValueError("已有账套不能重新初始化")
            tokens = {role: secrets.token_bytes(32) for role in actors}
            db.executemany(
                "INSERT INTO payroll_access(book,actor,role,token_hash) VALUES (?,?,?,?)",
                [(book, actor, role, _digest(tokens[role])) for role, actor in actors.items()],
            )
            # 先独占创建凭据，写文件失败会使整个身份事务回滚。禁止覆盖旧凭据。
            keys.mkdir(mode=0o700)
            for role, token in tokens.items():
                _private_file(keys / f"{role}.key", token)

    @contextmanager
    def transaction(self, books: list[str]) -> Iterator[PgSession]:
        """调用方应传入本次写入涉及的全部账套，迁移时也遵循确定的加锁顺序。"""
        from warden_agent.finance.pg_schema import PgSession, set_schema

        if not isinstance(books, list) or any(
            not isinstance(book, str) or not book or not book.isprintable() for book in books
        ):
            raise ValueError("事务账套列表无效")
        locks = sorted({_lock_key(self.schema, book) for book in books})
        with self._connect() as conn, conn.transaction():
            # 等待同账套锁后需看见上一事务提交的回执，不能沿用等锁前的快照。
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED, READ WRITE")
            conn.execute("SET LOCAL lock_timeout = '30s'")
            conn.execute("SET LOCAL synchronous_commit = on")
            set_schema(conn, self.schema)
            for key in locks:
                conn.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (key,))
            session = PgSession(conn)
            yield session
            if not session.in_transaction:
                raise RuntimeError("财务事务已失败或提前结束")

    def process(self, batch: list[ha_dispatch.Request]) -> list[ha_dispatch.Reply]:
        if not batch:
            return []
        # 有效请求只含标量，复制后按同一份参数加锁及执行，避免等锁时账套被换掉。
        requests = [(token, req.copy()) for token, req in batch]
        # 无效账套参数仍交给 apply_batch 按请求拒绝，不能阻断同批其他请求。
        books = [
            name
            for _, req in requests
            if isinstance(name := req.get("book"), str)
            and 0 < len(name) <= 256
            and name.isprintable()
        ]
        with self.transaction(books) as db:
            replies, _ = ha_dispatch.apply_batch(cast(sqlite3.Connection, db), requests)
        return replies

    def check(self) -> dict[str, Any]:
        from warden_agent.finance.pg_schema import PgSession, set_schema

        with self._connect() as conn, conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            set_schema(conn, self.schema)
            db = PgSession(conn)
            summary = health.validate(cast(sqlite3.Connection, db))
            # 大批量回执分段读取，避免把所有历史报表一次性装入内存。
            with conn.cursor(name="finance_receipts") as rows:
                rows.execute(
                    """SELECT a.book, r.fingerprint, r.result FROM finance_ha_requests r
                       LEFT JOIN payroll_access a USING (book,actor,role)"""
                )
                for owner, fingerprint, result in rows:
                    if owner is None or not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
                        raise ValueError("业务回执所属身份或摘要无效")
                    try:
                        if not isinstance(json.loads(result), dict):
                            raise ValueError
                    except (ValueError, RecursionError) as exc:
                        raise ValueError("业务回执结果无效") from exc
            return {"完整性": "通过", "日志模式": "PostgreSQL", **summary}

    def status(self) -> dict[str, Any]:
        return {"cluster": self.cluster, "role": "postgres"}
