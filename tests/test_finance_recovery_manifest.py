"""可信清单核验。使用模拟数据和固定 UTC 时钟。"""

import json
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance.recovery_manifest import check_manifest, match_snapshot

DIGEST = "ab" * 32
NOW = datetime(2026, 1, 1, 0, 10, tzinfo=UTC)
COUNTS = {
    "账套数": 1,
    "工资批次": 0,
    "凭证数": 3,
    "已结月份": 1,
    "风险事件": 2,
    "待交付": 0,
}


def _data(**updates: Any) -> dict[str, Any]:
    return {
        "source": r"Z:\旧机\账库.db",
        "destination": r"Z:\旧机\备份.db",
        "started_utc": "2026-01-01T00:00:00+00:00",
        "completed_utc": "2026-01-01T00:09:59.999999+00:00",
        "bytes": 4096,
        "sha256": DIGEST,
        "checks": COUNTS.copy(),
        **updates,
    }


def _write(root: Path, **updates: Any) -> Path:
    path = root / "异地清单 #1.json"
    path.write_text(json.dumps(_data(**updates), ensure_ascii=False), encoding="utf-8-sig")
    return path


def test_exact_boundary_and_no_old_paths(tmp_path: Path) -> None:
    path = _write(tmp_path)
    now = NOW.astimezone(timezone(timedelta(hours=-4)))
    doc = check_manifest(path, DIGEST.upper(), 10, now=now)
    assert doc["sha256"] == DIGEST
    assert "source" not in doc and "destination" not in doc
    match_snapshot(doc, COUNTS, 4096)
    with pytest.raises(ValueError, match="时限"):
        check_manifest(path, DIGEST, 10, now=now + timedelta(microseconds=1))
    with pytest.raises(ValueError, match="时限"):
        check_manifest(path, DIGEST, 9, now=now)


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-01-01T08:00:00+08:00", "2026-01-01T00:10:00Z"),
        ("2025-12-31T19:00:00-0500", "2026-01-01 08:10:00+0800"),
        ("/Date(1767225600000+0800)/", "/Date(1767226200000)/"),
    ],
)
def test_powershell_times(tmp_path: Path, start: str, end: str) -> None:
    path = _write(tmp_path, started_utc=start, completed_utc=end)
    path.write_text(path.read_text(encoding="utf-8-sig"), encoding="utf-16")
    doc = check_manifest(path, DIGEST, 10, now=NOW)
    assert doc["started_utc"] == "2026-01-01T00:00:00+00:00"
    assert doc["completed_utc"] == NOW.isoformat()


def test_seventh_digit(tmp_path: Path) -> None:
    tick = "2026-01-01T00:00:00.0000001+00:00"
    path = _write(tmp_path, started_utc=tick)
    assert check_manifest(path, DIGEST, 10, now=NOW)["started_utc"] == tick
    path = _write(tmp_path, started_utc=tick, completed_utc="2026-01-01T00:00:00Z")
    with pytest.raises(ValueError):
        check_manifest(path, DIGEST, 10, now=NOW)
    path = _write(tmp_path, completed_utc="2026-01-01T00:10:00.0000001Z")
    with pytest.raises(ValueError):
        check_manifest(path, DIGEST, 10, now=NOW)


@pytest.mark.parametrize(
    "stamp",
    [
        "2026-01-01T00:00:00",
        "2026-01-01T00:00:00+00:60",
        "2026-01-01T00:00:00+24:00",
        "2026-02-30T00:00:00Z",
        "/Date(999999999999999)/",
        "0001-01-01T00:00:00+08:00",
        None,
    ],
)
def test_invalid_time(tmp_path: Path, stamp: str | None) -> None:
    path = _write(tmp_path, started_utc=stamp)
    with pytest.raises(ValueError):
        check_manifest(path, DIGEST, 10, now=NOW)


def test_untrusted_parameters(tmp_path: Path) -> None:
    path = _write(tmp_path)
    for expected in ("", "0" * 64, "g" * 64, DIGEST + " "):
        with pytest.raises(ValueError, match="SHA256"):
            check_manifest(path, expected, 10, now=NOW)
    for limit in (True, 0, -1):
        with pytest.raises(ValueError):
            check_manifest(path, DIGEST, limit, now=NOW)
    with pytest.raises(ValueError, match="时区"):
        check_manifest(path, DIGEST, 10, now=NOW.replace(tzinfo=None))


@pytest.mark.parametrize("key", ["sha256", "账套数"])
def test_duplicate_keys(tmp_path: Path, key: str) -> None:
    raw = json.dumps(_data(), ensure_ascii=False)
    path = tmp_path / "清单.json"
    path.write_text(raw.replace(f'"{key}":', f'"{key}": null, "{key}":'), encoding="utf-8")
    with pytest.raises(ValueError, match="重复"):
        check_manifest(path, DIGEST, 10, now=NOW)


@pytest.mark.parametrize(
    "fields",
    [
        {"sha256": "0" * 64},
        {"bytes": 0},
        {"bytes": 4096.0},
        {"bytes": True},
        {"bytes": 513},
        {"checks": {}},
        {"checks": {**COUNTS, "工资批次": False}},
        {"checks": {**COUNTS, "凭证数": 3.0}},
        {"checks": {**COUNTS, "账套数": 0}},
        {"checks": {**COUNTS, "待交付": -1}},
        {"checks": {**COUNTS, "已结月份": 4}},
        {"checks": {**COUNTS, "凭证数": 0, "已结月份": 0}},
        {"checks": {**COUNTS, "额外字段": 0}},
        {"伪造字段": True},
    ],
)
def test_invalid_fields(tmp_path: Path, fields: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        check_manifest(_write(tmp_path, **fields), DIGEST, 10, now=NOW)


def test_compare_staged_snapshot(tmp_path: Path) -> None:
    doc = check_manifest(_write(tmp_path), DIGEST, 10, now=NOW)
    with pytest.raises(ValueError, match="字节"):
        match_snapshot(doc, COUNTS, 8192)
    for name, n in COUNTS.items():
        with pytest.raises(ValueError, match="计数"):
            match_snapshot(doc, {**COUNTS, name: n + 1}, 4096)
    with pytest.raises(ValueError):
        match_snapshot(doc, {**COUNTS, "账套数": True}, 4096)
    with pytest.raises(ValueError):
        match_snapshot({**doc, "checks": {**COUNTS, "账套数": True}}, COUNTS, 4096)


def test_invalid_file(tmp_path: Path) -> None:
    path = tmp_path / "误选.db"
    for raw in (b"[]", b"{", b"\xff", b" " * (1024 * 1024 + 1)):
        path.write_bytes(raw)
        with pytest.raises(ValueError, match="清单"):
            check_manifest(path, DIGEST, 10, now=NOW)
