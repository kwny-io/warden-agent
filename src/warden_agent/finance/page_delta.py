"""镜像增量协议。WPD1 固定 4 KiB 页，WPC1 按顺序封装多个增量，整数均为大端。"""

from hashlib import sha256
from struct import Struct
from sys import maxsize

PAGE_SIZE = 4096
MAX_CHAIN = 64

# 基线长度、目标长度、两份整库摘要、变更页数。每条记录为零起始页号和目标页内容。
_HEADER = Struct(">4sQQ32s32sQ")
_CHAIN = Struct(">4sB")
_U64 = Struct(">Q")


def _limit(max_bytes: int) -> None:
    if type(max_bytes) is not int or not 0 < max_bytes <= maxsize:
        raise ValueError("字节上限须为有效的正整数")


def build_delta(base: bytes, target: bytes) -> bytes:
    """只发送变化的目标页。纯截短由目标长度表达，新增页即使全零也必须显式发送。"""
    if not isinstance(base, bytes) or not isinstance(target, bytes):
        raise ValueError("基线和目标镜像须为字节串")
    view = memoryview(target)
    chunks: list[bytes | memoryview] = [b""]
    count = 0
    for start in range(0, len(target), PAGE_SIZE):
        end = min(start + PAGE_SIZE, len(target))
        if base[start:end] != target[start:end]:
            chunks.append(_U64.pack(start // PAGE_SIZE))
            chunks.append(view[start:end])
            count += 1
    chunks[0] = _HEADER.pack(
        b"WPD1", len(base), len(target), sha256(base).digest(), sha256(target).digest(), count
    )
    return b"".join(chunks)


def apply_delta(base: bytes, delta: bytes, *, max_bytes: int) -> bytes:
    """max_bytes 限制还原后的镜像大小。先验证内容和结构，再分配输出。"""
    _limit(max_bytes)
    if not isinstance(base, bytes) or not isinstance(delta, bytes) or len(delta) < _HEADER.size:
        raise ValueError("基线或差量格式无效，缺少完整头部")
    magic, old_size, size, old_sha, new_sha, count = _HEADER.unpack_from(delta)
    if magic != b"WPD1":
        raise ValueError("未知差量版本")
    if old_size != len(base):
        raise ValueError("基线长度不一致")
    if size > max_bytes:
        raise ValueError("目标镜像超过字节上限")

    # 仅末页允许不足一页。无压缩、无隐式填零，短报文不能展开为巨型镜像。
    pages = (size + PAGE_SIZE - 1) // PAGE_SIZE
    body = len(delta) - _HEADER.size - count * _U64.size
    padding = (-size) % PAGE_SIZE if count else 0
    if (
        count > pages
        or not count * PAGE_SIZE - padding <= body <= count * PAGE_SIZE
        or body < size - old_size
    ):
        raise ValueError("变更页数或差量正文长度无效")
    if sha256(base).digest() != old_sha:
        raise ValueError("基线 SHA256 摘要不一致")

    original, patch = memoryview(base), memoryview(delta)
    chunks: list[memoryview] = []
    cursor, offset = _HEADER.size, 0
    for _ in range(count):
        if cursor + _U64.size > len(delta):
            raise ValueError("差量页号不完整")
        (page,) = _U64.unpack_from(delta, cursor)
        cursor += _U64.size
        start = page * PAGE_SIZE
        if page >= pages or start < offset:
            raise ValueError("差量页号越界、重复或乱序")
        if start > offset:
            if start > old_size:
                raise ValueError("新增区域缺少变更页")
            chunks.append(original[offset:start])
        end = min(start + PAGE_SIZE, size)
        next_cursor = cursor + end - start
        if next_cursor > len(delta):
            raise ValueError("差量页内容不完整")
        changed = patch[cursor:next_cursor]
        if changed == original[start:end]:
            raise ValueError("差量包含未发生变化的页")
        chunks.append(changed)
        cursor, offset = next_cursor, end
    if cursor != len(delta):
        raise ValueError("差量包含尾随内容")
    if offset < size:
        if size > old_size:
            raise ValueError("缺少新增尾页")
        chunks.append(original[offset:size])

    actual = sha256()
    for chunk in chunks:
        actual.update(chunk)
    if actual.digest() != new_sha:
        raise ValueError("目标镜像 SHA256 摘要不一致")
    if not count and size == old_size:
        return base
    return b"".join(chunks)


def pack_chain(deltas: list[bytes]) -> bytes:
    """顺序打包 1 至 64 个非空帧，帧内容由 apply_delta 逐版本校验。"""
    if not isinstance(deltas, list) or not 1 <= len(deltas) <= MAX_CHAIN:
        raise ValueError("差量链须包含 1 至 64 个版本")
    chunks = [_CHAIN.pack(b"WPC1", len(deltas))]
    for delta in deltas:
        if not isinstance(delta, bytes) or not delta:
            raise ValueError("差量链的每一帧须为非空字节串")
        chunks.extend((_U64.pack(len(delta)), delta))
    return b"".join(chunks)


def unpack_chain(payload: bytes, *, max_bytes: int) -> list[bytes]:
    """限制含所有长度前缀在内的整包字节数，完全校验边界后才复制各帧。"""
    _limit(max_bytes)
    if not isinstance(payload, bytes) or not _CHAIN.size <= len(payload) <= max_bytes:
        raise ValueError("差量链不完整或超过字节上限")
    magic, count = _CHAIN.unpack_from(payload)
    if magic != b"WPC1" or not 1 <= count <= MAX_CHAIN:
        raise ValueError("差量链版本或帧数无效")
    cursor = _CHAIN.size
    spans: list[tuple[int, int]] = []
    for _ in range(count):
        if cursor + _U64.size > len(payload):
            raise ValueError("差量链帧长度前缀不完整")
        (length,) = _U64.unpack_from(payload, cursor)
        cursor += _U64.size
        if not 0 < length <= len(payload) - cursor:
            raise ValueError("差量链帧为空或越界")
        spans.append((cursor, cursor + length))
        cursor += length
    if cursor != len(payload):
        raise ValueError("差量链包含尾随内容")
    return [payload[start:end] for start, end in spans]
