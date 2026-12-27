"""财务保险库的格式、认证和错误边界。"""

from __future__ import annotations

import secrets

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from warden_agent.finance.vault import Vault, VaultError

KEY = bytes(range(32))
CONTEXT = "账套甲/凭证/2026-09/007".encode()


@pytest.mark.parametrize(
    "data",
    [b"", b"\x00\xff\x1a\r\n", bytes(range(256)) * 8193],
    ids=["empty", "binary", "large"],
)
def test_v1_binary_roundtrip_with_fresh_nonce(data: bytes) -> None:
    vault = Vault(KEY)
    first, second = vault.seal(data, CONTEXT), vault.seal(data, CONTEXT)
    header = b"WARDEN-FIN\x01"
    offset = len(header)
    assert first.startswith(header)
    assert len(first) == offset + 12 + len(data) + 16
    assert first[offset : offset + 12] != second[offset : offset + 12]
    assert Vault(KEY).open(first, CONTEXT) == data
    assert vault.open(second, CONTEXT) == data
    nonce = first[offset : offset + 12]
    assert AESGCM(KEY).decrypt(nonce, first[offset + 12 :], header + CONTEXT) == data


@pytest.mark.parametrize("length", [0, 16, 24, 31, 33, 64])
def test_exact_key_length(length: int) -> None:
    with pytest.raises(VaultError, match="32"):
        Vault(secrets.token_bytes(length))


def test_authentication_failure_is_uniform() -> None:
    key = b"private-key-" + b"0" * 20
    data = b"private payroll data"
    vault = Vault(key)
    sealed = vault.seal(data, CONTEXT)
    assert data not in sealed and CONTEXT not in sealed and key not in sealed
    assert "private-key" not in repr(vault)
    with pytest.raises(VaultError) as wrong_key:
        Vault(secrets.token_bytes(32)).open(sealed, CONTEXT)
    assert str(wrong_key.value) == "财务密文认证失败"
    with pytest.raises(VaultError, match="^财务密文认证失败$"):
        vault.open(sealed, CONTEXT + b"/other")
    for index, byte in enumerate(sealed):
        changed = sealed[:index] + bytes([byte ^ 1]) + sealed[index + 1 :]
        with pytest.raises(VaultError, match="^财务密文认证失败$"):
            vault.open(changed, CONTEXT)
        with pytest.raises(VaultError, match="^财务密文认证失败$"):
            vault.open(sealed[:index], CONTEXT)
    with pytest.raises(VaultError, match="^财务密文认证失败$"):
        vault.open(sealed + b"\x00", CONTEXT)


def test_context_cannot_be_omitted_by_passing_empty_bytes() -> None:
    vault = Vault(KEY)
    with pytest.raises(VaultError, match="上下文"):
        vault.seal(b"data", b"")
    with pytest.raises(VaultError, match="上下文"):
        vault.open(vault.seal(b"data", CONTEXT), b"")
