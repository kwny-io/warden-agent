"""本机仲裁快照离线归档。每次新建一份，不提供回滚、覆盖或清理历史的入口。"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sqlite3
import stat
import sys
from pathlib import Path
from struct import Struct
from typing import Any

from warden_agent.finance.arbiter import Arbiter, FencedError
from warden_agent.finance.ha_node import MAX_IMAGE, verify
from warden_agent.finance.replica import _vacant
from warden_agent.finance.standby import verify_image
from warden_agent.finance.vault import Vault, VaultError
from warden_agent.finance.vault_cli import _key, _publish

# 格式、集群、版本、SHA256 和紧随其后的完整镜像一起加密认证。
_HEADER = Struct(">4s16sQ32s")
_MAGIC = b"WFA1"
_CONTEXT = b"\xffwarden.finance.ha-archive.v1"
_MAX_FILE = MAX_IMAGE + _HEADER.size + 64  # 含 Vault v1 外层开销。


class _ArchiveError(ValueError):
    """只接收可公开显示的固定提示。"""


def configure_archive(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="archive_action", required=True)
    save = actions.add_parser("save", help="从本机仲裁库新建加密归档，每代使用不同文件名")
    check = actions.add_parser("check", help="仅在内存中解密并复核归档")
    extract = actions.add_parser("extract", help="提取到独立的新明文账库，仅供离线核查")
    save.add_argument("--state", type=Path, required=True, help="本机仲裁库")
    save.add_argument("--storage-key", type=Path, help="仲裁库启用加密时必填的落盘密钥")
    save.add_argument("--output", "--archive", type=Path, required=True, help="新归档文件")
    extract.add_argument("--output", type=Path, required=True, help="新明文文件，禁止覆盖")
    for command in (check, extract):
        command.add_argument("--input", "--archive", type=Path, required=True, help="加密归档")
        command.add_argument("--min-revision", type=int, default=0, help="可信的最低可接受版本")
    for command in (save, check, extract):
        command.add_argument("--cluster", required=True, help="预期的集群编号")
        command.add_argument(
            "--archive-key",
            "--backup-key",
            "--key",
            type=Path,
            required=True,
            help="独立的 32 字节归档密钥文件",
        )


def _new_file(path: Path, data: bytes) -> None:
    if path.name.lower().endswith(("-journal", "-wal", "-shm")):
        raise _ArchiveError("禁止将输出文件命名为 SQLite 旁文件")
    try:
        _vacant(path)
    except ValueError:
        raise _ArchiveError("目标或其旁文件已存在，拒绝覆盖") from None
    _publish(path, data)


def _revision(value: int) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise _ArchiveError("版本号须为非负的 64 位有符号整数")
    return value


def _save(args: argparse.Namespace, vault: Vault, key: bytes) -> tuple[int, str, int]:
    storage = None
    if args.storage_key is not None:
        raw = _key(args.storage_key)
        if secrets.compare_digest(raw, key):
            raise _ArchiveError("归档密钥必须独立于仲裁存储密钥")
        storage = Vault(raw)
    head, image = Arbiter(args.state, vault=storage).fetch(args.cluster)
    if head["cluster"] != args.cluster:
        raise _ArchiveError("仲裁集群不匹配")
    revision = _revision(head["revision"])
    digest = head["digest"]
    verify(image, digest, args.cluster)
    header = _HEADER.pack(_MAGIC, bytes.fromhex(args.cluster), revision, bytes.fromhex(digest))
    _new_file(args.output, vault.seal(header + image, _CONTEXT))
    return revision, digest, len(image)


def _read(path: Path, vault: Vault) -> bytes:
    if not path.is_file():
        raise _ArchiveError("归档必须是普通文件")
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not _HEADER.size < info.st_size <= _MAX_FILE:
            raise _ArchiveError("归档文件类型或长度无效")
        blob = stream.read(info.st_size + 1)
        if len(blob) != info.st_size:
            raise _ArchiveError("读取期间归档长度已改变")
    return vault.open(blob, _CONTEXT)


def _inspect(args: argparse.Namespace, vault: Vault) -> tuple[int, str, bytes]:
    floor = _revision(args.min_revision)
    data = _read(args.input, vault)
    if not _HEADER.size < len(data) <= MAX_IMAGE + _HEADER.size:
        raise _ArchiveError("归档内容长度无效")
    magic, cluster, revision, digest = _HEADER.unpack_from(data)
    if magic != _MAGIC or cluster.hex() != args.cluster:
        raise _ArchiveError("归档格式或集群不匹配")
    if _revision(revision) < floor:
        raise _ArchiveError("归档版本低于指定的最低版本")
    return revision, digest.hex(), data[_HEADER.size :]


def _run(args: argparse.Namespace) -> dict[str, Any]:
    if not re.fullmatch("[0-9a-f]{32}", args.cluster):
        raise _ArchiveError("集群编号须为 32 位小写十六进制")
    key = _key(args.archive_key)
    vault = Vault(key)
    action = args.archive_action
    result: dict[str, Any] = {"operation": action, "cluster": args.cluster}
    if action == "save":
        revision, digest, size = _save(args, vault, key)
    elif action in ("check", "extract"):
        revision, digest, image = _inspect(args, vault)
        size = len(image)
        verify(image, digest, args.cluster)
        # 节点核验接口只返回成功或异常，check 另取无个人信息的业务计数。
        if action == "check":
            result["checks"] = verify_image(image, digest)
        else:
            _new_file(args.output, image)
            result["提示"] = "已提取明文账库，请在受保护的目录离线核查"
    else:
        raise _ArchiveError("未知归档操作")
    result.update(revision=revision, sha256=digest, bytes=size, verified=True)
    return result


def run_archive(args: argparse.Namespace) -> None:
    try:
        result = _run(args)
    except (_ArchiveError, VaultError) as exc:
        print(f"归档操作未完成，{exc}", file=sys.stderr)
        raise SystemExit(2) from None
    except FencedError:
        print("无法读取仲裁快照，请核对集群、存储密钥和仲裁库", file=sys.stderr)
        raise SystemExit(2) from None
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, OverflowError, MemoryError):
        print("归档操作未完成，请检查文件权限、可用内存、镜像完整性及业务数据", file=sys.stderr)
        raise SystemExit(2) from None
    print(json.dumps(result, ensure_ascii=False))
