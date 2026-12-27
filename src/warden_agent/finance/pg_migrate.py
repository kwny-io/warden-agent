"""从独立 SQLite 财务快照迁往专用 PostgreSQL 模式，禁止合并或覆盖既有业务。"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from itertools import zip_longest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from psycopg import sql

from warden_agent.finance import health, replica
from warden_agent.finance.pg_finance import PgFinance
from warden_agent.finance.pg_schema import Connection

# 只允许本版本已登记的业务表，不从快照执行 DDL，也不静默丢弃新版本数据。
_TABLES = (
    "payroll_access",
    "finance_pay_rules",
    "finance_batches",
    "finance_audit_log",
    "finance_audit_heads",
    "payroll_checks",
    "payroll_receipts",
    "finance_accounts",
    "finance_vouchers",
    "finance_closures",
    "finance_closure_heads",
    "finance_journal_audit_log",
    "finance_journal_audit_heads",
    "finance_journal_evidence",
    "finance_book_archives",
    "finance_risk_ids",
    "finance_risk_events",
    "finance_risk_heads",
    "finance_delivery",
    "finance_ha_requests",
)
_IDENTITIES = {"finance_batches", "finance_vouchers", "finance_risk_ids", "finance_delivery"}


def _tables(db: sqlite3.Connection) -> set[str]:
    tables = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if "finance_ha_meta" in tables:
        raise ValueError("禁止迁移集群镜像，请先执行受控的集群退役和数据核对")
    if tables.difference(_TABLES, {"sqlite_sequence", "sqlite_stat1", "sqlite_stat4"}):
        raise ValueError("快照含未登记的表，请核对源版本")
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type IN ('trigger','view')").fetchone():
        raise ValueError("不支持迁移附带触发器或视图的快照")
    if "finance_ha_requests" in tables:
        for owner, fingerprint, result in db.execute("""
            SELECT p.book, r.fingerprint, r.result FROM finance_ha_requests r
            LEFT JOIN payroll_access p USING(book,actor,role)
        """):
            if (
                owner is None
                or not isinstance(fingerprint, str)
                or not re.fullmatch("[a-f0-9]{64}", fingerprint)
                or not isinstance(result, str)
                or not isinstance(json.loads(result), dict)
            ):
                raise ValueError("请求回执无效或所属岗位缺失")
    return tables


def _empty_target(conn: Connection) -> None:
    # 对所有目标业务表先取得写入互斥锁，再查空，直到核对完毕才释放。
    names = sql.SQL(",").join(map(sql.Identifier, _TABLES))
    conn.execute(sql.SQL("LOCK TABLE {} IN EXCLUSIVE MODE").format(names))
    present = {
        name
        for (name,) in conn.execute(
            "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname=current_schema()"
        )
    }
    if present != set(_TABLES):
        raise ValueError("目标模式含未登记的表，请使用独立财务模式")
    for name in _TABLES:
        query = sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(name))
        if conn.execute(query).fetchone() is not None:
            raise ValueError("目标财务模式已有业务数据，禁止迁移")


def _restart_identity(db: sqlite3.Connection, conn: Connection, name: str) -> None:
    if name not in _IDENTITIES:
        return
    table = sql.Identifier(name)
    row = conn.execute(sql.SQL("SELECT max(id) FROM {}").format(table)).fetchone()
    highest = int(row[0] or 0) if row else 0
    seq = db.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (name,)).fetchone()
    if seq and (type(seq[0]) is not int or seq[0] < 0):
        raise ValueError("源账库序列异常")
    # 即使源端删除过尾部记录，也不能再次分配已使用的编号。
    next_id = max(highest, seq[0] if seq else 0) + 1
    if not 0 < next_id < 2**63:
        raise ValueError("源账库序列已耗尽")
    # RESTART 随迁移事务回滚，避免 setval 的变更在业务失败后遗留。
    conn.execute(
        sql.SQL("ALTER TABLE {} ALTER COLUMN id RESTART WITH {}").format(
            table, sql.Literal(next_id)
        )
    )


def _transfer_table(db: sqlite3.Connection, conn: Connection, name: str) -> int:
    table = sql.Identifier(name)
    columns = conn.execute(
        """
        SELECT column_name, is_generated, data_type
        FROM information_schema.columns
        WHERE table_schema=current_schema() AND table_name=%s ORDER BY ordinal_position
    """,
        (name,),
    ).fetchall()
    source = db.execute(
        "SELECT name, hidden, pk FROM pragma_table_xinfo(?) ORDER BY pk", (name,)
    ).fetchall()
    expected = {column: generated == "ALWAYS" for column, generated, _ in columns}
    if not expected or {col: bool(hidden) for col, hidden, _ in source} != expected:
        raise ValueError(f"{name} 源库和目标库列定义不一致")
    # COPY 仅写普通列，由 PostgreSQL 重新生成凭证月份。复核时包括生成列。
    writable = sql.SQL(",").join(
        sql.Identifier(col) for col, generated in expected.items() if not generated
    )
    query = sql.SQL("SELECT {} FROM {}").format(writable, table)
    count = 0
    with (
        conn.cursor() as cur,
        cur.copy(sql.SQL("COPY {} ({}) FROM STDIN").format(table, writable)) as writer,
    ):
        for row in db.execute(query.as_string(conn)):
            writer.write_row(row)
            count += 1

    keys = [col for col, _, pk in source if pk]
    if not keys:
        raise ValueError(f"{name} 缺少主键")
    types = {col: kind for col, _, kind in columns}
    full = sql.SQL("SELECT {} FROM {} ORDER BY ").format(
        sql.SQL(",").join(map(sql.Identifier, expected)), table
    )
    # 同一主键顺序逐行比对。使用服务端游标，避免再将目标整表载入内存。
    local = full + sql.SQL(",").join(map(sql.Identifier, keys))
    remote = full + sql.SQL(",").join(
        sql.Identifier(col) + sql.SQL(' COLLATE "C"')
        if types[col] == "text"
        else sql.Identifier(col)
        for col in keys
    )
    with conn.cursor(name="warden_migration_verify") as check:
        check.execute(remote)
        for left, right in zip_longest(db.execute(local.as_string(conn)), check):
            if left != right:
                raise ValueError(f"{name} 迁移逐行核对失败")
    _restart_identity(db, conn, name)
    return count


def migrate(pg: PgFinance, snapshot: Path, digest: str) -> dict[str, Any]:
    """使用唯一受控暂存副本完成摘要检查、全库验证及数据转移。"""
    with TemporaryDirectory(prefix="warden-migration-") as directory:
        path = Path(directory) / "migrate.db"
        result = replica.restore(snapshot, path, digest, validate=health.validate)
        if result["checks"]["待交付"]:
            raise ValueError("存在待交付文件，请在源端完成交付后重新制作快照")
        uri = path.as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            tables = _tables(db)
            books = [row[0] for row in db.execute("SELECT DISTINCT book FROM payroll_access")]
            if any(len(book) > 256 for book in books):
                raise ValueError("源账套名称超出 PostgreSQL 财务入口的 256 字符限制")
            pg.prepare_schema()
            with pg.transaction(books) as target:
                conn = target.connection
                _empty_target(conn)
                counts = {
                    name: _transfer_table(db, conn, name) for name in _TABLES if name in tables
                }
                checks = health.validate(cast(sqlite3.Connection, target))
                if checks != result["checks"]:
                    raise ValueError("迁移前后账库核对不一致")
    return {"sha256": result["sha256"], "checks": checks, "rows": counts}
