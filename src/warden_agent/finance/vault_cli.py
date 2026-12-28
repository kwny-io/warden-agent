"""离线文件加密。只处理静态文件，活动账库应先通过 finance-ops 创建一致快照。"""

from __future__ import annotations

import argparse
import errno
import importlib
import json
import os
import secrets
import sys
import tempfile
from contextlib import closing
from pathlib import Path

from warden_agent.finance.vault import Vault, VaultError


def configure_vault(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="vault_action", required=True)
    keygen = actions.add_parser("keygen", help="新建独立的 32 字节随机密钥，须与密文分开保管")
    keygen.add_argument("--output", "--key", type=Path, required=True, help="新密钥文件")
    encrypt = actions.add_parser("encrypt", help="加密原始凭证、静态快照或其他二进制文件")
    decrypt = actions.add_parser("decrypt", help="认证通过后解密到受保护的新路径")
    rekey = actions.add_parser("rekey", aliases=["rotate"], help="使用新密钥重新加密，保留原文件")
    rekey.add_argument("--key", "--old-key", type=Path, required=True, help="原密钥文件")
    rekey.add_argument("--new-key", type=Path, required=True, help="事先生成的新密钥文件")
    for command in (encrypt, decrypt):
        command.add_argument("--key", type=Path, required=True, help="当前密钥文件")
    for command in (encrypt, decrypt, rekey):
        command.add_argument("--input", "--source", type=Path, required=True, help="输入文件")
        command.add_argument("--output", type=Path, required=True, help="新文件，禁止覆盖")
        command.add_argument(
            "--context",
            default="warden.finance.file",
            help="非秘密的用途标识，建议包含账套和凭证编号，解密与换钥时须原样提供",
        )


def _windows_publish(output: Path, data: bytes) -> None:
    """受保护的 DACL、独占句柄、异常关闭时删除，通过同一文件句柄发布。"""
    api = importlib.import_module("win32api")
    con = importlib.import_module("win32con")
    sec = importlib.import_module("win32security")
    files = importlib.import_module("win32file")
    with closing(sec.OpenProcessToken(api.GetCurrentProcess(), sec.TOKEN_QUERY)) as token:
        sid = sec.ConvertSidToStringSid(sec.GetTokenInformation(token, sec.TokenUser)[0])
    attrs = sec.SECURITY_ATTRIBUTES()
    attrs.bInheritHandle = False
    attrs.SECURITY_DESCRIPTOR = sec.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"D:P(A;;FA;;;{sid})(A;;FA;;;SY)", sec.SDDL_REVISION_1
    )
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".warden-") as folder:
        handle = files.CreateFile(
            str(Path(folder) / "stage"),
            con.GENERIC_WRITE | con.DELETE,
            0,  # 在完成发布并关闭句柄前，禁止其他句柄读取、写入或删除。
            attrs,
            con.CREATE_NEW,
            con.FILE_ATTRIBUTE_NORMAL,
            None,
        )
        with closing(handle):
            info = files.SetFileInformationByHandle
            info(handle, files.FileDispositionInfo, True)
            # 部分可移动介质不支持文件权限。写入密钥或明文前检查实际生效的授权。
            sd = sec.GetSecurityInfo(handle, sec.SE_FILE_OBJECT, sec.DACL_SECURITY_INFORMATION)
            acl = sd.GetSecurityDescriptorDacl()
            if acl is None or not sd.GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED:
                raise OSError("文件系统不支持受保护的访问控制")
            users = {sec.ConvertSidToStringSid(acl.GetAce(i)[2]) for i in range(acl.GetAceCount())}
            if users != {sid, "S-1-5-18"}:
                raise OSError("文件访问范围异常")
            status, count = files.WriteFile(handle, data)
            if status or count != len(data):
                raise OSError("文件写入不完整")
            files.FlushFileBuffers(handle)
            target = {"ReplaceIfExists": False, "RootDirectory": None, "FileName": str(output)}
            info(handle, files.FileDispositionInfo, False)
            try:
                info(handle, files.FileRenameInfo, target)
            except BaseException:
                info(handle, files.FileDispositionInfo, True)
                raise


def _write(fd: int, data: bytes) -> None:
    with os.fdopen(fd, "wb") as stream:
        # 在同一文件描述符上复核实际权限，拒绝向组或其他用户可访问的文件写入。
        if os.fstat(stream.fileno()).st_mode & 0o077:
            raise VaultError("输出文件权限不安全")
        if stream.write(data) != len(data):
            raise OSError("文件写入不完整")
        stream.flush()
        os.fsync(stream.fileno())


def _posix_publish(output: Path, data: bytes) -> None:
    anonymous = getattr(os, "O_TMPFILE", 0)
    if anonymous and Path("/proc/self/fd").is_dir():
        try:
            fd = os.open(output.parent, os.O_WRONLY | anonymous, 0o600)
        except OSError as exc:
            if exc.errno not in (errno.EOPNOTSUPP, errno.EINVAL, errno.EISDIR, errno.ENOSYS):
                raise
        else:
            try:
                # 匿名文件需在关闭前建立最终链接，保留原句柄。
                _write(os.dup(fd), data)
                directory = os.open(output.parent, os.O_RDONLY)
                try:
                    # 传入 dst_dir_fd 让 Python 使用 linkat，目标已存在时操作失败。
                    os.link(
                        f"/proc/self/fd/{fd}",
                        output.name,
                        dst_dir_fd=directory,
                        follow_symlinks=True,
                    )
                finally:
                    os.close(directory)
            finally:
                os.close(fd)
            return
    # 无匿名文件支持的文件系统只在当前用户可访问的 0700 目录内暂存。
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=".warden-") as folder:
        stage = Path(folder) / "stage"
        _write(os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), data)
        os.link(stage, output)


def _publish(path: Path, data: bytes) -> None:
    output = path.parent.resolve(strict=True) / path.name
    if os.path.lexists(output):
        raise VaultError("输出目标已存在，禁止覆盖")
    if os.name == "nt":
        is_reserved = getattr(os.path, "isreserved", None)
        reserved = is_reserved(path.name) if is_reserved else path.is_reserved()
        if ":" in path.name or path.name.endswith((" ", ".")) or reserved:
            raise VaultError("输出文件名无效")
        try:
            _windows_publish(output, data)
        except Exception:
            # pywin32 异常可能包含文件名，不向终端转发。
            raise VaultError("无法安全发布文件，请检查目录权限及目标是否已存在") from None
    else:
        _posix_publish(output, data)


def _key(path: Path) -> bytes:
    if not path.is_file():
        raise VaultError("密钥必须是普通文件")
    with path.open("rb") as stream:
        return stream.read(33)  # Vault 校验精确长度，禁止截短过长文件凑成密钥。


def _result(args: argparse.Namespace) -> bytes:
    if args.vault_action == "keygen":
        return secrets.token_bytes(32)
    context = args.context.encode("utf-8")
    key = _key(args.key)
    vault = Vault(key)
    if not args.input.is_file():
        raise VaultError("请输入普通文件")
    if args.vault_action == "encrypt":
        return vault.seal(args.input.read_bytes(), context)
    if args.vault_action == "decrypt":
        return vault.open(args.input.read_bytes(), context)
    if args.vault_action not in ("rekey", "rotate"):
        raise VaultError("未知的财务加密操作")
    replacement = _key(args.new_key)
    if secrets.compare_digest(key, replacement):
        raise VaultError("换钥需要不同的新密钥")
    new_vault = Vault(replacement)
    # 旧密文认证失败时不创建任何输出，换钥明文只存在于内存。
    return new_vault.seal(vault.open(args.input.read_bytes(), context), context)


def run_vault(args: argparse.Namespace) -> None:
    try:
        _publish(args.output, _result(args))
    except VaultError as exc:
        print(f"财务文件操作未完成，{exc}", file=sys.stderr)
        raise SystemExit(2) from None
    except (OSError, ValueError, OverflowError, MemoryError):
        print("财务文件操作未完成，请检查文件、可用内存及目录权限", file=sys.stderr)
        raise SystemExit(2) from None
    print(json.dumps({"操作": args.vault_action, "完成": True}, ensure_ascii=False))
