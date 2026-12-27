"""管理员离线迁移账库。目标目录须可信，恢复摘要应从独立渠道取得。"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sqlite3
import tempfile
import time
import traceback
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

Validator = Callable[[sqlite3.Connection], dict[str, Any]]
_SIDES = ("-wal", "-shm", "-journal")
_TIMEOUT = 60.0


def _no_sides(path: Path) -> None:
    for suffix in _SIDES:
        if os.path.lexists(str(path) + suffix):
            raise ValueError(f"发现 SQLite 旁文件，拒绝迁移：{path}{suffix}")


def _vacant(path: Path) -> None:
    if os.path.lexists(path):
        raise ValueError(f"目标已存在，拒绝覆盖：{path}")
    _no_sides(path)


def _backup(source: Path, staged: Path) -> None:
    deadline = time.monotonic() + _TIMEOUT

    def progress(status: int, remaining: int, total: int) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("账库在线快照超时，请稍后重试")

    # 活库不能用 immutable，已提交的页面可能仍在 WAL 中。
    uri = source.as_uri() + "?mode=ro"
    with (
        closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as src,
        closing(sqlite3.connect(staged, timeout=1.0)) as dst,
    ):
        src.execute("BEGIN")
        src.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        src.backup(dst, pages=256, progress=progress, sleep=0.05)
        if dst.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise ValueError("无法转换为独立 SQLite 快照")


def _digest(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _check(staged: Path, validate: Validator) -> dict[str, Any]:
    _no_sides(staged)
    with staged.open("rb") as file:
        header = file.read(100)
    if len(header) != 100 or header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise ValueError("文件不是独立的 SQLite 快照")
    uri = staged.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("账库完整性检查失败")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("账库外键校验失败")
        try:
            checks = validate(db)
        except Exception as exc:
            # 回调在遍历中出错时，异常栈仍持有未读完的 SQLite 游标。
            # 先释放已退出帧的局部引用，避免 Windows 清理暂存文件时掩盖原始错误。
            if exc.__traceback__ is not None:
                traceback.clear_frames(exc.__traceback__)
            raise
        if not isinstance(checks, dict) or checks.get("ok") is False:
            raise ValueError("账库业务校验失败")
        return checks


def _publish(staged: Path, destination: Path) -> None:
    _vacant(destination)
    try:
        if os.name == "nt":
            # Windows 的 rename 在目标已存在时拒绝覆盖。
            os.rename(staged, destination)
        else:
            # 同一文件系统内的硬链接原子创建新名字，临时名字随目录清理。
            os.link(staged, destination)
    except FileExistsError as exc:
        raise ValueError("发布时目标已存在，拒绝覆盖") from exc
    if os.name == "posix":
        fd = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _transfer(
    source: Path,
    destination: Path,
    expected: str | None,
    validate: Validator,
    before_publish: Callable[[dict[str, Any], int], None] | None = None,
) -> dict[str, Any]:
    started = datetime.now(UTC)
    if not source.is_file() or source.stat().st_size < 100:
        raise ValueError("源账库不存在或文件不完整")
    if destination.name.lower().endswith(_SIDES):
        raise ValueError("目标不能使用 SQLite 旁文件名")
    if os.name == "nt" and (":" in destination.name or destination.name.endswith((" ", "."))):
        raise ValueError("目标文件名无效")
    if expected is not None:
        _no_sides(source)
    source = source.resolve(strict=True)
    destination = destination.parent.resolve() / destination.name
    if source == destination:
        raise ValueError("源文件和目标文件不能相同")
    _vacant(destination)
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".warden-", dir=destination.parent) as folder:
        staged = Path(folder) / "image.db"
        staged.touch(mode=0o600, exist_ok=False)
        try:
            if expected is None:
                _backup(source, staged)
            else:
                _no_sides(source)
                # 只复制主文件，摘要和业务校验均针对将要发布的同一份暂存文件。
                shutil.copyfile(source, staged)
            checksum = _digest(staged)
            if expected is not None and checksum != expected:
                raise ValueError("快照 SHA256 与独立保存的摘要不一致")
            checks = _check(staged, validate)
        except sqlite3.Error as exc:
            raise ValueError(f"SQLite 快照或校验失败：{exc}") from exc
        _no_sides(staged)
        with staged.open("r+b") as file:
            os.fsync(file.fileno())
        if _digest(staged) != checksum:
            raise ValueError("校验期间暂存文件发生变化")
        size = staged.stat().st_size
        if before_publish is not None:
            before_publish(checks, size)
        _publish(staged, destination)
    # 恢复的执行时间不能替代原备份时间，避免把恢复回执用作新的恢复点。
    prefix = "" if expected is None else "restore_"
    return {
        f"{prefix}started_utc": started.isoformat(),
        f"{prefix}completed_utc": datetime.now(UTC).isoformat(),
        "source": str(source),
        "destination": str(destination),
        "bytes": size,
        "sha256": checksum,
        "checks": checks,
    }


def snapshot(source: Path, destination: Path, *, validate: Validator) -> dict[str, Any]:
    """在线备份活库。返回的 SHA256 需独立保存，外部身份密钥不在快照内。"""
    return _transfer(source, destination, None, validate)


def restore(
    source: Path,
    destination: Path,
    expected: str,
    *,
    validate: Validator,
    manifest: Path | None = None,
    max_age_minutes: int | None = None,
) -> dict[str, Any]:
    """只向新路径恢复已独立核验摘要的单文件快照。"""
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", expected):
        raise ValueError("需要独立保存的 64 位十六进制 SHA256 摘要")
    if (manifest is None) != (max_age_minutes is None):
        raise ValueError("--manifest 和 --max-age-minutes 须一起提供")

    def match(checks: dict[str, Any], size: int) -> None:
        if manifest is not None and max_age_minutes is not None:
            from warden_agent.finance.recovery_manifest import check_manifest, match_snapshot

            # 耗时较长的备份校验完成后，再按此刻核对恢复点时限。
            receipt = check_manifest(manifest, expected.lower(), max_age_minutes)
            match_snapshot(receipt, checks, size)

    result = _transfer(source, destination, expected.lower(), validate, match)
    result["manifest_verified"] = manifest is not None
    return result
