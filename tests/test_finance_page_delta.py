"""用模拟二进制镜像验证分页差量、传输量和错误边界。"""

import sqlite3
from contextlib import closing
from hashlib import sha256
from random import Random
from struct import Struct
from sys import maxsize

import pytest

from warden_agent.finance.page_delta import (
    MAX_CHAIN,
    PAGE_SIZE,
    apply_delta,
    build_delta,
    pack_chain,
    unpack_chain,
)

# 按协议独立构造报文，避免编解码器有相同错误时测试误通过。
HEADER = Struct(">4sQQ32s32sQ")
U64 = Struct(">Q")
P = PAGE_SIZE


def _header(base: bytes, target: bytes, count: int) -> bytes:
    return HEADER.pack(
        b"WPD1", len(base), len(target), sha256(base).digest(), sha256(target).digest(), count
    )


@pytest.mark.parametrize(
    ("base", "target", "changed"),
    [
        (b"", b"", 0),
        (b"", bytes(P + 1), 2),
        (b"abc", b"", 0),
        (b"abc", b"abc", 0),
        (b"a" * (P + 1), b"a" * (P - 1), 0),
        (b"a" * (P - 1), b"a" * (P + 1), 2),
        (b"a" * P, b"a" * P + b"x", 1),
        (b"a" * (2 * P), b"a" * P + b"X", 1),
        (b"a" * P, b"b" * P, 1),
    ],
)
def test_roundtrip(base: bytes, target: bytes, changed: int) -> None:
    delta = build_delta(base, target)
    assert delta.startswith(_header(base, target, changed))
    assert apply_delta(base, delta, max_bytes=max(1, len(target))) == target


def test_sparse_large_image_wire_size() -> None:
    size = 40 * 1024 * 1024 + 7
    base = bytes(size)
    edited = bytearray(base)
    edited[1] = 1
    edited[20 * 1024 * 1024 + 9] = 2
    edited[-1] = 3
    target = bytes(edited)
    del edited
    delta = build_delta(base, target)
    assert len(delta) == HEADER.size + 3 * U64.size + 2 * P + 7 == 8315
    assert len(pack_chain([delta])) == 8328
    assert apply_delta(base, delta, max_bytes=size) == target
    with pytest.raises(ValueError, match="上限"):
        apply_delta(base, delta, max_bytes=size - 1)


def test_sparse_sqlite_updates_across_three_versions() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("PRAGMA page_size=4096")
        db.execute("CREATE TABLE sample(id INTEGER PRIMARY KEY, cents INTEGER, padding BLOB)")
        db.executemany(
            "INSERT INTO sample VALUES(?,12345,zeroblob(3500))",
            ((i,) for i in range(1, 10241)),
        )
        db.commit()
        base = prior = db.serialize()
        frames = []
        for key in (2, 5120, 10239):
            db.execute("UPDATE sample SET cents=cents+1 WHERE id=?", (key,))
            db.commit()
            image = db.serialize()
            frames.append(build_delta(prior, image))
            prior = image
        packed = pack_chain(frames)
        assert len(base) > 32 * 1024**2
        assert len(packed) < len(base) // 1000
        restored = base
        for frame in unpack_chain(packed, max_bytes=len(packed)):
            restored = apply_delta(restored, frame, max_bytes=len(prior))
        assert restored == prior
        db.deserialize(restored)
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT count(*) FROM sample WHERE cents=12346").fetchone() == (3,)


def test_deterministic_random_lengths() -> None:
    rng = Random(7)
    for _ in range(80):
        base = rng.randbytes(rng.randrange(6 * P))
        size = rng.randrange(7 * P)
        edited = bytearray(base[:size])
        edited.extend(rng.randbytes(size - len(edited)))
        if size:
            edited[rng.randrange(size)] ^= 1
        target = bytes(edited)
        delta = build_delta(base, target)
        assert build_delta(base, target) == delta
        assert apply_delta(base, delta, max_bytes=7 * P) == target


def test_corruption_truncation_and_wrong_baseline() -> None:
    delta = build_delta(b"abc", b"xyz")
    for i in range(len(delta)):
        with pytest.raises(ValueError):
            apply_delta(b"abc", delta[:i], max_bytes=3)
        bad = bytearray(delta)
        bad[i] ^= 1
        with pytest.raises(ValueError):
            apply_delta(b"abc", bytes(bad), max_bytes=3)
    for base in (b"abcd", b"abd"):
        with pytest.raises(ValueError, match="基线"):
            apply_delta(base, delta, max_bytes=4)
    with pytest.raises(ValueError):
        apply_delta(b"abc", delta + b"x", max_bytes=3)


def test_reject_bad_page_numbers_even_with_valid_hashes() -> None:
    base, target = bytes(2 * P), b"x" * (2 * P)
    for left, right in ((0, 0), (1, 0), (0, 2), (0, 2**64 - 1)):
        data = _header(base, target, 2)
        data += U64.pack(left) + target[:P] + U64.pack(right) + target[P:]
        with pytest.raises(ValueError, match="页号"):
            apply_delta(base, data, max_bytes=len(target))
    redundant = _header(base, base, 1) + U64.pack(0) + base[:P]
    with pytest.raises(ValueError, match="未发生变化"):
        apply_delta(base, redundant, max_bytes=len(base))


def test_growth_cannot_skip_all_zero_pages_or_tail() -> None:
    base, target = bytes(P), b"x" * P + bytes(P)
    incomplete = _header(base, target, 1) + U64.pack(0) + target[:P]
    with pytest.raises(ValueError, match="尾页"):
        apply_delta(base, incomplete, max_bytes=len(target))
    target += b"y" * P
    gap = _header(base, target, 2) + U64.pack(0) + target[:P] + U64.pack(2) + target[-P:]
    with pytest.raises(ValueError, match="缺少"):
        apply_delta(base, gap, max_bytes=len(target))


def test_malicious_lengths_fail_before_allocation() -> None:
    h = sha256(b"").digest()
    for size, count in ((maxsize, 0), (maxsize, 1), (1, 2**64 - 1), (2**64 - 1, 1)):
        payload = HEADER.pack(b"WPD1", 0, size, h, h, count)
        with pytest.raises(ValueError):
            apply_delta(b"", payload, max_bytes=maxsize)
    with pytest.raises(ValueError):
        unpack_chain(b"WPC1\x01" + U64.pack(2**64 - 1), max_bytes=maxsize)


@pytest.mark.parametrize("limit", [True, 0, -1, maxsize + 1])
def test_invalid_limits(limit: int) -> None:
    delta = build_delta(b"a", b"b")
    with pytest.raises(ValueError):
        apply_delta(b"a", delta, max_bytes=limit)
    with pytest.raises(ValueError):
        unpack_chain(pack_chain([delta]), max_bytes=limit)


def test_full_chain_and_out_of_order() -> None:
    versions = [bytes([i]) * (100 + i) for i in range(MAX_CHAIN + 1)]
    chain = [build_delta(versions[i], versions[i + 1]) for i in range(MAX_CHAIN)]
    payload = pack_chain(chain)
    assert unpack_chain(payload, max_bytes=len(payload)) == chain
    restored = versions[0]
    for delta in unpack_chain(payload, max_bytes=len(payload)):
        restored = apply_delta(restored, delta, max_bytes=200)
    assert restored == versions[-1]
    with pytest.raises(ValueError, match="基线"):
        apply_delta(versions[0], chain[1], max_bytes=200)
    with pytest.raises(ValueError, match="上限"):
        unpack_chain(payload, max_bytes=len(payload) - 1)


def test_invalid_chain_framing() -> None:
    delta = build_delta(b"a", b"bc")
    for frames in ([], [b""], [delta] * 65):
        with pytest.raises(ValueError):
            pack_chain(frames)
    payload = pack_chain([delta, delta])
    for i in range(len(payload)):
        with pytest.raises(ValueError):
            unpack_chain(payload[:i], max_bytes=1024)
    for bad in (
        b"x" + payload[1:],
        b"WPC1\x00",
        b"WPC1\x41" + payload[5:],
        b"WPC1\x01" + U64.pack(0),
        payload + b"trailing",
    ):
        with pytest.raises(ValueError):
            unpack_chain(bad, max_bytes=1024)
