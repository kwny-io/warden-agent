"""独立本地目录保存只读镜像。版本和摘要随同一个文件名原子发布。"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import stat
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Any

from warden_agent.finance import health, replica
from warden_agent.finance.vault import Vault

type Image = tuple[int, str, Path]
_LOCK = ".warden-standby.lock"
_NAME = re.compile(r"w-([0-9a-f]{32})-(0|[1-9][0-9]{0,18})-([0-9a-f]{64})-[0-9a-f]{16}\.db")


def verify_image(data: bytes, digest: str) -> dict[str, Any]:
    """仅校验传入字节，绝不把待验证的文件当作可写账库打开。"""
    if (
        not isinstance(data, bytes)
        or not isinstance(digest, str)
        or hashlib.sha256(data).hexdigest() != digest.lower()
    ):
        raise ValueError("镜像 SHA256 摘要不符")
    size = int.from_bytes(data[16:18], "big")
    size = 65536 if size == 1 else size
    if (
        len(data) < 100
        or data[:16] != b"SQLite format 3\x00"
        or data[18:20] != b"\x01\x01"
        or data[24:28] != data[92:96]
        or not 512 <= size <= 65536
        or size & (size - 1)
        or int.from_bytes(data[28:32], "big") * size != len(data)
    ):
        raise ValueError("需要完整的非 WAL 单文件 SQLite 镜像")
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            db.deserialize(data)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("镜像完整性检查失败")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("镜像外键校验失败")
            return health.validate(db)
    except (sqlite3.Error, KeyError, TypeError, IndexError, OverflowError) as exc:
        raise ValueError("SQLite 镜像或财务数据校验失败") from exc


def _name(cluster: str, revision: int, digest: str) -> str:
    prefix = f"w-{cluster}-{revision}-{digest}"
    return f"{prefix}-{hashlib.sha256(prefix.encode()).hexdigest()[:16]}.db"


def _directory(directory: Path, cluster: str) -> Path:
    if not isinstance(cluster, str) or not re.fullmatch("[0-9a-f]{32}", cluster):
        raise ValueError("集群标识须为 32 位小写十六进制")
    if not isinstance(directory, Path) or str(directory).startswith(("//", "\\\\")):
        raise ValueError("请使用专用本地目录")
    if directory.is_symlink() or directory.is_junction():
        raise ValueError("镜像目录不能是链接或联接点")
    if directory.exists() and not directory.is_dir():
        raise ValueError("镜像目录已被其他文件占用")
    return directory.absolute()


def _regular(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise ValueError("镜像目录含链接或非普通文件")
    return info


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    # 固定的空锁文件不删除。进程中断时操作系统会释放锁。
    lock = root / _LOCK
    if not os.path.lexists(lock):
        if any(root.iterdir()) and not os.path.lexists(lock):
            raise ValueError("目录有异物或镜像锁丢失")
        with suppress(FileExistsError):
            lock.touch(mode=0o600, exist_ok=False)
    before = _regular(lock)
    if before.st_size:
        raise ValueError("镜像锁文件异常")
    fd = os.open(lock, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        if not os.path.samestat(os.fstat(fd), _regular(lock)):
            raise ValueError("镜像锁文件被替换")
        yield
    finally:
        os.close(fd)


def read_image(path: Path, vault: Vault | None = None) -> bytes:
    """文件名中的集群、版本和摘要一并参与认证。"""
    raw = path.read_bytes()
    return vault.open(raw, b"replica:" + path.name.encode()) if vault else raw


def _scan(root: Path, cluster: str, vault: Vault | None = None) -> list[Image]:
    found: list[Image] = []
    bound = False
    for path in root.iterdir():
        info = _regular(path)
        if path.name == _LOCK:
            continue
        if path.name == f".bound-{cluster}" and not info.st_size:
            bound = True
            continue
        # 崩溃可能留下未发布的暂存文件。不读取、删除或提升这类文件。
        if re.fullmatch(r"\.stage-[0-9a-f]{32}\.tmp", path.name):
            continue
        match = _NAME.fullmatch(path.name)
        if not match or match[1] != cluster:
            raise ValueError("镜像目录含其他集群、SQLite 旁文件或异物")
        rev, digest = int(match[2]), match[3]
        if rev >= 2**63 or path.name != _name(cluster, rev, digest):
            raise ValueError("镜像版本元数据损坏")
        found.append((rev, digest, path))
    if not found and bound:
        raise ValueError("已绑定目录的当前镜像丢失")
    found.sort(reverse=True)
    if len({i[0] for i in found}) != len(found):
        raise ValueError("同一版本存在不同摘要")
    for _, digest, path in found:
        verify_image(read_image(path, vault), digest)
    return found


def current_image(directory: Path, cluster: str, *, vault: Vault | None = None) -> Image | None:
    root = _directory(directory, cluster)
    if not root.exists() or not any(root.iterdir()):
        return None
    with _locked(root):
        images = _scan(root, cluster, vault)
        return images[0] if images else None


def _sync(root: Path) -> None:
    if os.name == "posix":
        fd = os.open(root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def install_image(
    directory: Path,
    cluster: str,
    revision: int,
    digest: str,
    data: bytes,
    *,
    vault: Vault | None = None,
) -> Path:
    root = _directory(directory, cluster)
    if type(revision) is not int or not 0 <= revision < 2**63:
        raise ValueError("镜像版本须为非负整数")
    verify_image(data, digest)
    digest = digest.lower()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _locked(root):
        images = _scan(root, cluster, vault)
        if images and revision < images[0][0]:
            raise ValueError("镜像版本倒退")
        if images and revision == images[0][0] and digest != images[0][1]:
            raise ValueError("同一版本的镜像摘要冲突")
        dest = root / _name(cluster, revision, digest)
        if not images or revision > images[0][0]:
            payload = vault.seal(data, b"replica:" + dest.name.encode()) if vault else data
            temp = root / f".stage-{secrets.token_hex(16)}.tmp"
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            original = os.fstat(fd)
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                if (
                    not os.path.samestat(original, _regular(temp))
                    or replica._digest(temp) != hashlib.sha256(payload).hexdigest()
                ):
                    raise ValueError("暂存镜像校验失败")
                replica._publish(temp, dest)
            finally:
                if os.path.lexists(temp) and os.path.samestat(original, _regular(temp)):
                    temp.unlink()
            images = _scan(root, cluster, vault)
            if not images or images[0] != (revision, digest, dest):
                raise ValueError("镜像发布期间目录发生变化")
        marker = root / f".bound-{cluster}"
        if not marker.exists():
            marker.touch(mode=0o600, exist_ok=False)
        _sync(root)
        for _, old_hash, old in images[1:]:
            before = _regular(old)
            observed = hashlib.sha256(read_image(old, vault)).hexdigest()
            if observed != old_hash or not os.path.samestat(before, _regular(old)):
                raise ValueError("旧镜像摘要不符，拒绝清理")
            old.unlink()
        _sync(root)
        return dest
