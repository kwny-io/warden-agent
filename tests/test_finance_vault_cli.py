"""只使用临时模拟文件，不依赖根 CLI 注册进度。"""

from __future__ import annotations

import argparse
import importlib
import json
import os
import stat
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance import vault_cli
from warden_agent.finance.vault import Vault, VaultError

CONTEXT = "仅限甲账套-凭证-112"
DATA = b"private-ledger\x00\xff\x1a\r\n" + bytes(range(256))


def _run(*args: str | Path) -> None:
    parser = argparse.ArgumentParser(prog="warden finance-vault")
    vault_cli.configure_vault(parser)
    vault_cli.run_vault(parser.parse_args([str(arg) for arg in args]))


def _failed(*args: str | Path) -> None:
    with pytest.raises(SystemExit) as failed:
        _run(*args)
    assert failed.value.code == 2


def _files(root: Path) -> tuple[Path, Path, Path]:
    key, source, sealed = root / "旧钥.key", root / "凭证 %1.dat", root / "原件.enc"
    _run("keygen", "--output", key)
    source.write_bytes(DATA)
    _run("encrypt", "--key", key, "--input", source, "--output", sealed, "--context", CONTEXT)
    return key, source, sealed


def test_cli_roundtrip_and_rekey(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    key, source, sealed = _files(tmp_path)
    new, rotated, out = tmp_path / "新钥.key", tmp_path / "换钥.enc", tmp_path / "恢复.dat"
    _run("keygen", "--output", new)
    old_key, new_key = key.read_bytes(), new.read_bytes()
    assert len(old_key) == len(new_key) == 32
    assert old_key != new_key
    original = sealed.read_bytes()
    assert DATA not in original
    assert Vault(old_key).open(original, CONTEXT.encode()) == DATA
    _run(
        "rekey",
        "--key",
        key,
        "--new-key",
        new,
        "--input",
        sealed,
        "--output",
        rotated,
        "--context",
        CONTEXT,
    )
    assert sealed.read_bytes() == original
    assert source.read_bytes() == DATA
    assert key.read_bytes() == old_key and new.read_bytes() == new_key
    with pytest.raises(VaultError):
        Vault(old_key).open(rotated.read_bytes(), CONTEXT.encode())
    _run("decrypt", "--key", new, "--input", rotated, "--output", out, "--context", CONTEXT)
    assert out.read_bytes() == DATA
    assert set(tmp_path.iterdir()) == {key, source, sealed, new, rotated, out}
    report = capsys.readouterr()
    assert not report.err
    rows = [json.loads(line) for line in report.out.splitlines()]
    assert [r["操作"] for r in rows] == ["keygen", "encrypt", "keygen", "rekey", "decrypt"]
    assert all(set(r) == {"操作", "完成"} and r["完成"] is True for r in rows)
    if os.name == "posix":
        for item in (key, new, sealed, rotated, out):
            assert not stat.S_IMODE(item.stat().st_mode) & 0o077


def test_empty_file(tmp_path: Path) -> None:
    key, source = tmp_path / "k", tmp_path / "原始"
    sealed, out = tmp_path / "密文", tmp_path / "解密"
    source.write_bytes(b"")
    _run("keygen", "--output", key)
    _run("encrypt", "--key", key, "--source", source, "--output", sealed)
    _run("decrypt", "--key", key, "--source", sealed, "--output", out)
    assert out.read_bytes() == b""


def test_invalid_inputs_never_publish_or_leak(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key, _, sealed = _files(tmp_path)
    other = tmp_path / "sensitive-other.key"
    other.write_bytes(b"X" * 32)
    out = tmp_path / "sensitive-output"
    capsys.readouterr()
    files = set(tmp_path.iterdir())
    common = ("--input", sealed, "--output", out, "--context", CONTEXT)
    _failed("decrypt", "--key", other, *common)
    _failed("decrypt", "--key", key, "--input", sealed, "--output", out, "--context", "错误")
    _failed("rekey", "--key", key, "--new-key", key, *common)
    other.write_bytes(b"X" * 33)
    _failed("rekey", "--key", key, "--new-key", other, *common)
    _failed("decrypt", "--key", other, *common)
    _failed("decrypt", "--key", tmp_path / "sensitive-missing", *common)
    other.write_bytes(b"X" * 32)
    sealed.write_bytes(sealed.read_bytes()[:-1])
    _failed("decrypt", "--key", key, *common)
    _failed("rotate", "--key", key, "--new-key", other, *common)
    report = capsys.readouterr()
    assert not report.out and "未完成" in report.err
    for secret in ("sensitive", "private-ledger", "X" * 32, CONTEXT, key.read_bytes().hex()):
        assert secret not in report.err
    assert set(tmp_path.iterdir()) == files and not out.exists()


def test_never_overwrite_existing_outputs(tmp_path: Path) -> None:
    key, source, sealed = _files(tmp_path)
    new = tmp_path / "new"
    _run("keygen", "--output", new)
    existing = {p: p.read_bytes() for p in tmp_path.iterdir()}
    _failed("keygen", "--output", key)
    _failed("encrypt", "--key", key, "--input", source, "--output", source)
    common = ("--key", key, "--input", sealed, "--context", CONTEXT)
    _failed("decrypt", *common, "--output", source)
    _failed("rekey", *common, "--new-key", new, "--output", key)
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == existing


def test_publication_race(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key, _, sealed = _files(tmp_path)
    out = tmp_path / "race"
    if os.name == "nt":
        files = importlib.import_module("win32file")
        flush = files.FlushFileBuffers

        def _race(handle: Any) -> None:
            flush(handle)
            out.write_bytes(b"other")

        monkeypatch.setattr(files, "FlushFileBuffers", _race)
    else:
        link = os.link

        def _link(*args: Any, **kwargs: Any) -> None:
            out.write_bytes(b"other")
            link(*args, **kwargs)

        monkeypatch.setattr(os, "link", _link)
    _failed("decrypt", "--key", key, "--input", sealed, "--context", CONTEXT, "--output", out)
    assert out.read_bytes() == b"other"
    assert not list(tmp_path.glob(".warden-*"))


def test_io_failure_no_plaintext_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    key, _, sealed = _files(tmp_path)
    out = tmp_path / "恢复文件"
    before = set(tmp_path.iterdir())
    capsys.readouterr()
    observations: list[bool] = []

    def _fail(handle: Any) -> None:
        observations.append(out.exists())
        if os.name == "nt":
            for p in tmp_path.glob(".warden-*/stage"):
                try:
                    p.read_bytes()
                except OSError:
                    continue
                observations.append(True)
        raise OSError("sensitive simulated failure")

    if os.name == "nt":
        monkeypatch.setattr(importlib.import_module("win32file"), "FlushFileBuffers", _fail)
    else:
        monkeypatch.setattr(os, "fsync", _fail)
    _failed("decrypt", "--key", key, "--input", sealed, "--context", CONTEXT, "--output", out)
    assert observations == [False]
    assert set(tmp_path.iterdir()) == before
    assert "sensitive" not in capsys.readouterr().err


def test_private_key_acl(tmp_path: Path) -> None:
    key = tmp_path / "独立加密钥匙"
    _run("keygen", "--output", key)
    if sys.platform != "win32":
        info = key.stat()
        assert info.st_uid == os.geteuid()
        assert stat.S_IMODE(info.st_mode) == 0o600
        return
    api = importlib.import_module("win32api")
    sec = importlib.import_module("win32security")
    with closing(sec.OpenProcessToken(api.GetCurrentProcess(), sec.TOKEN_QUERY)) as token:
        sid = sec.ConvertSidToStringSid(sec.GetTokenInformation(token, sec.TokenUser)[0])
    sd = sec.GetFileSecurity(str(key), sec.DACL_SECURITY_INFORMATION)
    assert sd.GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED
    acl = sd.GetSecurityDescriptorDacl()
    assert {sec.ConvertSidToStringSid(acl.GetAce(i)[2]) for i in range(acl.GetAceCount())} == {
        sid,
        "S-1-5-18",
    }


def test_missing_acl_blocks_before_key_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        # 实际打开一个权限过宽的文件，必须在写入任何字节前关闭并拒绝。
        target = tmp_path / "stage"
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.fchmod(fd, 0o640)
        with pytest.raises(VaultError, match="权限"):
            vault_cli._write(fd, b"dummy")
        assert target.read_bytes() == b""
        with pytest.raises(OSError):
            os.fstat(fd)
        return
    files = importlib.import_module("win32file")
    sec = importlib.import_module("win32security")
    wrote = False

    def _unexpected_write(*args: Any) -> None:
        nonlocal wrote
        wrote = True

    monkeypatch.setattr(files, "WriteFile", _unexpected_write)
    monkeypatch.setattr(sec, "GetSecurityInfo", lambda *args: sec.SECURITY_DESCRIPTOR())
    _failed("keygen", "--output", tmp_path / "key")
    assert not wrote
    assert not list(tmp_path.iterdir())
