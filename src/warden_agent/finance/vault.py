"""财务静态加密。v1 = 格式标识及版本、12 字节随机 nonce、密文、16 字节标签。"""

from __future__ import annotations

import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_HEADER = b"WARDEN-FIN\x01"
_NONCE = 12
_OFFSET = len(_HEADER) + _NONCE
_TAG = 16
_INVALID = "财务密文认证失败"


class VaultError(ValueError):
    """可直接显示的错误，不含密钥、上下文或文件内容。"""


def _aad(context: bytes) -> bytes:
    if not isinstance(context, bytes) or not context:
        raise VaultError("加密上下文必须是非空字节串")
    # 格式和用途一起认证。调用方须从可信业务标识重建上下文。
    return _HEADER + context


class Vault:
    """使用独立的 32 字节随机密钥，每次加密由本模块生成 nonce。"""

    __slots__ = ("_cipher",)

    def __init__(self, key: bytes) -> None:
        if not isinstance(key, bytes) or len(key) != 32:
            raise VaultError("财务加密密钥必须为 32 字节")
        self._cipher = AESGCM(key)

    def seal(self, data: bytes, context: bytes) -> bytes:
        if not isinstance(data, bytes):
            raise VaultError("待加密内容必须是字节串")
        aad = _aad(context)
        nonce = secrets.token_bytes(_NONCE)
        try:
            encrypted = self._cipher.encrypt(nonce, data, aad)
        except (ValueError, OverflowError):
            raise VaultError("财务数据加密失败") from None
        return _HEADER + nonce + encrypted

    def open(self, data: bytes, context: bytes) -> bytes:
        aad = _aad(context)
        if (
            not isinstance(data, bytes)
            or len(data) < _OFFSET + _TAG
            or not data.startswith(_HEADER)
        ):
            raise VaultError(_INVALID)
        try:
            return self._cipher.decrypt(data[len(_HEADER) : _OFFSET], data[_OFFSET:], aad)
        except (InvalidTag, ValueError, OverflowError):
            raise VaultError(_INVALID) from None
