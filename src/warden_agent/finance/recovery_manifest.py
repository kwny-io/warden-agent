"""恢复前核对独立保管的快照清单。它本身不能证明来源或阻止伪造。"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

Report = dict[str, Any]
_COUNTS = {"账套数", "工资批次", "凭证数", "已结月份", "风险事件", "待交付"}
_FIELDS = {"started_utc", "completed_utc", "source", "destination", "bytes", "sha256", "checks"}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_OFFSET = r"[+-](?:(?:0[0-9]|1[0-3]):?[0-5][0-9]|14:?00)"
_ISO = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    rf"(?:\.([0-9]{{1,7}}))?(?:Z|{_OFFSET})"
)
_MS = re.compile(rf"/Date\((-?[0-9]{{1,15}})(?:{_OFFSET})?\)/")


def _unique(pairs: list[tuple[str, Any]]) -> Report:
    result: Report = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("快照清单含重复键")
        result[key] = value
    return result


def _digest(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch("[0-9a-fA-F]{64}", value):
        raise ValueError("快照 SHA256 必须为 64 位十六进制字符串")
    return value.lower()


def _summary(size: Any, counts: Any) -> None:
    # 独立 SQLite 快照由完整页面组成，最小页长 512 字节。
    if type(size) is not int or not 0 < size < 2**63 or size % 512:
        raise ValueError("快照字节数无效")
    if not isinstance(counts, dict) or counts.keys() != _COUNTS:
        raise ValueError("账务检查计数字段不完整或不匹配")
    if any(type(n) is not int or not 0 <= n < 2**63 for n in counts.values()):
        raise ValueError("账务检查计数必须是非负整数")
    if not counts["账套数"] or counts["已结月份"] > counts["凭证数"]:
        raise ValueError("账套数或已结月份计数异常")
    if counts["风险事件"] and not counts["凭证数"]:
        raise ValueError("存在风险事件但没有凭证")


def _ticks(value: datetime) -> int:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("恢复时间必须明确时区")
    return ((value.astimezone(UTC) - _EPOCH) // timedelta(microseconds=1)) * 10


def _parse(value: Any) -> int:
    if isinstance(value, str):
        try:
            if ms := _MS.fullmatch(value):
                # .NET 的 Unix 毫秒已经按 UTC 计，后缀仅描述显示偏移。
                return _ticks(_EPOCH + timedelta(milliseconds=int(ms[1])))
            if iso := _ISO.fullmatch(value):
                # datetime 只保留微秒，另计 PowerShell 第七位，避免放过未来时间。
                extra = int((iso[1] or "")[6:] or "0")
                return _ticks(datetime.fromisoformat(value)) + extra
        except (ValueError, OverflowError) as exc:
            raise ValueError("快照时间超出有效范围") from exc
    raise ValueError("快照时间格式无效或缺少时区")


def _utc(ticks: int) -> str:
    micros, extra = divmod(ticks, 10)
    dt = _EPOCH + timedelta(microseconds=micros)
    if not extra:
        return dt.isoformat()
    return dt.isoformat(timespec="microseconds").replace("+00:00", f"{extra}+00:00")


def check_manifest(
    path: Path, expected: str, max_age_minutes: int, *, now: datetime | None = None
) -> Report:
    """仅打开传入的清单，忽略旧机文件名，返回可序列化的核对字段。"""
    if type(max_age_minutes) is not int or max_age_minutes <= 0:
        raise ValueError("恢复点时限必须是正整数分钟")
    digest = _digest(expected)
    # 防止误选大型 .db 时把整个账库载入内存。
    with path.open("rb") as stream:
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError("清单超过 1 MiB，请核对是否误选了账库文件")
    try:
        # json.loads 直接解析字节，兼容 UTF-8 BOM 和 PowerShell 的 UTF-16 BOM。
        doc = json.loads(data, object_pairs_hook=_unique)
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("快照清单不是有效的 JSON") from exc
    if not isinstance(doc, dict) or doc.keys() != _FIELDS:
        raise ValueError("快照清单字段不完整或不匹配")
    if any(not isinstance(doc[k], str) or not doc[k] for k in ("source", "destination")):
        raise ValueError("快照清单路径字段无效")
    if _digest(doc["sha256"]) != digest:
        raise ValueError("清单 SHA256 与独立保存的摘要不一致")
    _summary(doc["bytes"], doc["checks"])
    started = _parse(doc["started_utc"])
    completed = _parse(doc["completed_utc"])
    try:
        current = _ticks(datetime.now(UTC) if now is None else now)
    except OverflowError as exc:
        raise ValueError("恢复时间超出有效范围") from exc
    if started > completed or completed > current:
        raise ValueError("快照开始时间晚于完成时间，或完成时间在未来")
    if current - started > max_age_minutes * 60 * 10_000_000:
        raise ValueError("快照已超过允许的恢复点时限")
    return {
        "started_utc": _utc(started),
        "completed_utc": _utc(completed),
        "sha256": digest,
        "bytes": doc["bytes"],
        "checks": doc["checks"],
    }


def match_snapshot(manifest: Report, checks: Report, size: int) -> None:
    """在发布前比较暂存主文件字节数和全库业务校验结果。"""
    if not isinstance(manifest, dict):
        raise ValueError("快照清单无效")
    _summary(manifest.get("bytes"), manifest.get("checks"))
    _summary(size, checks)
    if size != manifest["bytes"]:
        raise ValueError("暂存账库字节数与快照清单不一致")
    if checks != manifest["checks"]:
        raise ValueError("暂存账库业务计数与快照清单不一致")
