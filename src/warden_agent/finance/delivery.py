"""本地导出队列。调用方负责授权、时效检查和两次独立的 BEGIN IMMEDIATE。"""

import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path
from sqlite3 import Connection
from typing import Any

type Meta = dict[str, Any]
_VERIFY_SQL = """SELECT id,book,actor,role,batch,target,digest,done,seal,data
                 FROM finance_delivery"""
_PENDING_SQL = """SELECT id,book,actor,role,batch,target,digest,done,seal
                  FROM finance_delivery
                  WHERE book=? AND actor=? AND role=? AND done=0 ORDER BY id"""
_JOB_SQL = """SELECT id,book,actor,role,batch,target,digest,done,seal,data
              FROM finance_delivery WHERE book=? AND actor=? AND role=? AND id=?"""


def init_delivery(db: Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS finance_delivery(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        book TEXT NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL,
        batch INTEGER, target TEXT NOT NULL, digest TEXT NOT NULL,
        done INTEGER NOT NULL DEFAULT 0, seal TEXT NOT NULL, data BLOB
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS finance_delivery_owner
                  ON finance_delivery(book,actor,role,done,id)""")
    db.execute("""CREATE INDEX IF NOT EXISTS finance_delivery_batch
                  ON finance_delivery(book,batch) WHERE batch IS NOT NULL""")


def _identity(book: str, actor: str, role: str) -> None:
    for s in (book, actor, role):
        if not isinstance(s, str) or not s or not s.isprintable() or s != s.strip():
            raise ValueError("账套、操作人及角色须为有效标识")


def _number(n: int) -> None:
    if type(n) is not int or not 0 < n < 2**63:
        raise ValueError("交付任务或批次编号无效")


def _seal(fields: tuple[Any, ...]) -> str:
    return hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()


def _check(row: tuple[Any, ...]) -> Meta:
    key, book, actor, role, batch, target, digest, done, seal = row[:9]
    _number(key)
    _identity(book, actor, role)
    if batch is not None:
        _number(batch)
    if (
        not isinstance(target, str)
        or not target
        or not target.isprintable()
        or not isinstance(digest, str)
        or len(digest) != 64
        or type(done) is not int
        or done not in (0, 1)
        or _seal(row[:8]) != seal
    ):
        raise ValueError("交付任务元数据校验失败")
    if len(row) == 10:
        data = row[9]
        if done:
            if data is not None:
                raise ValueError("已完成的交付任务仍含正文")
        elif not isinstance(data, bytes) or hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("待交付正文缺失或摘要不符")
    return {"id": key, "batch": batch, "target": target, "digest": digest}


def verify_delivery(db: Connection) -> None:
    """只校验库内数据，不访问备份所记录的旧宿主路径。"""
    for row in db.execute(_VERIFY_SQL):
        _check(tuple(row))


def _path(target: Path) -> Path:
    if not isinstance(target, Path) or not target.name or target.name == "..":
        raise ValueError("导出目标须为文件路径")
    if not str(target).isprintable() or (
        os.name == "nt"
        and (":" in target.name or target.is_reserved() or target.name.endswith((" ", ".")))
    ):
        raise ValueError("导出文件名无效")
    # 只规范化父目录，末端链接必须保留给 lstat 拒绝。
    parent = target.parent.resolve(strict=True)
    if not parent.is_dir():
        raise NotADirectoryError("导出目录无效")
    return parent / target.name


def enqueue(
    db: Connection,
    book: str,
    actor: str,
    role: str,
    target: Path,
    data: bytes,
    *,
    batch: int | None = None,
) -> int:
    if not db.in_transaction:
        raise ValueError("入队需要业务事务")
    _identity(book, actor, role)
    if batch is not None:
        _number(batch)
    if not isinstance(data, bytes):
        raise ValueError("导出内容须为字节串")
    dest = _path(target)
    try:
        dest.lstat()
    except FileNotFoundError:
        pass
    else:
        raise FileExistsError("导出目标已存在，禁止覆盖")
    fields = (book, actor, role, batch, str(dest), hashlib.sha256(data).hexdigest(), 0)
    key = db.execute(
        """INSERT INTO finance_delivery(book,actor,role,batch,target,digest,done,seal,data)
           VALUES(?,?,?,?,?,?,?,'',?)""",
        (*fields, data),
    ).lastrowid
    if key is None:
        raise ValueError("交付任务创建失败")
    db.execute("UPDATE finance_delivery SET seal=? WHERE id=?", (_seal((key, *fields)), key))
    return key


def pending(
    db: Connection, book: str, actor: str, role: str, *, job: int | None = None
) -> list[Meta]:
    _identity(book, actor, role)
    rows = db.execute(
        _PENDING_SQL,
        (book, actor, role),
    )
    # 只重试指定任务时，其他待交付项的损坏不应阻断当前任务的验证。
    return [_check(tuple(r)) for r in rows if job is None or r[0] == job]


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise FileExistsError("目标是链接或非普通文件，禁止交付")
    return info


def _confirm(path: Path, digest: str) -> None:
    before = _regular(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_NONBLOCK", 0)), "rb") as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise FileExistsError("交付目标已变化")
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != digest or not os.path.samestat(before, _regular(path)):
            raise FileExistsError("目标内容不一致或不完整，禁止覆盖")


def _publish(dest: Path, data: bytes, digest: str) -> None:
    try:
        dest.lstat()
    except FileNotFoundError:
        fd, name = tempfile.mkstemp(dir=dest.parent, prefix=".warden-", suffix=".tmp")
        tmp = Path(name)
        moved = False
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                if os.name == "nt":
                    # Windows rename 在目标已存在时失败。POSIX rename 会覆盖。
                    os.rename(tmp, dest)
                    moved = True
                else:
                    os.link(tmp, dest)
            except FileExistsError:
                pass  # 并发创建时仍须通过下方的内容核验。
        finally:
            if not moved:
                tmp.unlink(missing_ok=True)
    _confirm(dest, digest)
    if os.name != "nt":
        directory = os.open(dest.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


def deliver(
    db: Connection,
    book: str,
    actor: str,
    role: str,
    job: int,
    *,
    target: Path | None = None,
) -> Meta:
    if not db.in_transaction:
        raise ValueError("交付需要独立事务")
    _identity(book, actor, role)
    _number(job)
    row = db.execute(
        _JOB_SQL,
        (book, actor, role, job),
    ).fetchone()
    if row is None:
        raise PermissionError("无权访问此交付任务")
    meta = _check(tuple(row))
    if row[7]:
        raise ValueError("任务已完成，禁止再次导出")
    if target is None:
        target = Path(meta["target"])
        if not target.is_absolute():
            raise ValueError("原路径不适用于当前主机，请指定新地址")
    dest = _path(target)
    if str(target) == meta["target"] and str(dest) != meta["target"]:
        raise ValueError("原导出目录已改变，请重新指定地址")
    _publish(dest, row[9], meta["digest"])
    meta["target"] = str(dest)
    seal = _seal((*row[:5], str(dest), meta["digest"], 1))
    updated = db.execute(
        """UPDATE finance_delivery SET target=?,done=1,seal=?,data=NULL
           WHERE id=? AND done=0 AND seal=?""",
        (str(dest), seal, job, row[8]),
    )
    if updated.rowcount != 1:
        raise ValueError("交付状态已变化，请重新核实")
    return meta
