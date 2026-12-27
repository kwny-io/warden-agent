"""主备和 PostgreSQL 共用的单文件账套请求。服务端仅解析内联 JSON。

外层信封仍是幂等账套请求。Base64 保留原始字节，避免 HTTP 反序列化抹去
配置里的重复键。同一请求号须使用相同文件内容重试，含空白和编码。
"""

import base64
import binascii
import json
import re
from typing import Any, Never

from warden_agent.finance.book_archive import archives
from warden_agent.finance.journal_controls import authorize_journal
from warden_agent.finance.journal_store import _date
from warden_agent.finance.workflow import Payroll

type Data = dict[str, Any]

MAX_CONFIG = 8 * 1024 * 1024
_SIZE_ERROR = "账套配置必须非空且不超过 8 MiB"
_TRANSACT = {"preview", "inspect", "review", "confirm"}
_KINDS = {"opening", "asset", "trade", "salary", "cost", "budget", "adjust"}
_REPORTS = {"ledger", "statements", "dimensions", "outlook"}
_FILE_KEYS = {"file", "filename", "path", "directory", "db", "dsn", "export", "output", "csv"}


def _unique(pairs: list[tuple[str, Any]]) -> Data:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("账套配置含重复字段")
    return obj


def _integer_only(_: str) -> Never:
    raise ValueError("账套配置仅接受整数，金额请使用分")


def _validate_tree(value: Any, depth: int = 0) -> None:
    # 拒绝路径字段和非法 Unicode，避免后续序列化失败影响同批其他请求。
    if depth > 64:
        raise ValueError("账套配置嵌套过深")
    if isinstance(value, dict):
        for key, child in value.items():
            key.encode("utf-8")
            folded = key.casefold()
            if folded in _FILE_KEYS or folded.endswith(
                ("_path", "_file", "_filename", "_directory")
            ):
                raise ValueError("服务模式不接收文件路径")
            _validate_tree(child, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_tree(item, depth + 1)
    elif isinstance(value, str):
        value.encode("utf-8")


def parse_books(raw: bytes) -> Data:
    """客户端与服务端采用相同白名单，绝不接收文件引用或覆盖外层账套和身份。"""
    if not 0 < len(raw) <= MAX_CONFIG:
        raise ValueError(_SIZE_ERROR)
    try:
        data = json.loads(
            raw.decode("utf-8-sig"),
            object_pairs_hook=_unique,
            parse_float=_integer_only,
            parse_constant=_integer_only,
        )
        _validate_tree(data)
    except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise ValueError("请提供有效的 UTF-8 账套 JSON 配置") from exc
    if not isinstance(data, dict):
        raise ValueError("账套配置须为 JSON 对象")
    op = data.get("operation")
    if not isinstance(op, str):
        raise ValueError("缺少账套操作")
    fields = {"operation"}
    if op in _TRANSACT:
        fields.update(("kind", "as_of", "config"))
        kind = data.get("kind")
        if not isinstance(kind, str) or kind not in _KINDS:
            raise ValueError("未知核算模块")
        if op in {"review", "confirm"}:
            fields.add("digest")
            digest = data.get("digest")
            if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError("请提供完整的预览摘要")
    elif op in _REPORTS:
        fields.update(("start", "end", "config"))
        data.setdefault("config", {})
        _date(data.get("start", ""), monthly=True)
        _date(data.get("end", ""), monthly=True)
    elif op == "publish":
        fields.update(("as_of", "config"))
    elif op == "replay":
        fields.add("seq")
        seq = data.get("seq")
        if type(seq) is not int or not 0 < seq < 2**63:
            raise ValueError("无效的账套档案序号")
    elif op != "archives":
        raise ValueError("不支持的账套子操作")
    if data.keys() != fields:
        raise ValueError("账套操作字段缺失或多余")
    if "as_of" in fields:
        _date(data["as_of"])
    if "config" in fields and not isinstance(data["config"], dict):
        raise ValueError("config 须为内联 JSON 对象")
    return data


def check_encoded(encoded: object) -> None:
    if not isinstance(encoded, str) or not 0 < len(encoded) <= 4 * ((MAX_CONFIG + 2) // 3):
        raise ValueError(_SIZE_ERROR)
    if not encoded.isascii() or len(encoded) % 4:
        raise ValueError("账套配置编码无效")
    padding = int(encoded.endswith("=")) + int(encoded.endswith("=="))
    if len(encoded) // 4 * 3 - padding > MAX_CONFIG:
        raise ValueError(_SIZE_ERROR)


def execute_books(desk: Payroll, encoded: str) -> Data:
    """只在原有已认证的账套事务内调用，复用业务服务的复核、锁期与归档。"""
    from warden_agent.finance.books_service import BooksService

    try:
        raw = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("账套配置编码无效") from exc
    item = parse_books(raw)
    op = item["operation"]
    service = BooksService(desk)
    if op == "archives":
        authorize_journal(desk.role, "review")
        rows = archives(desk.db, desk.book)
        return {
            "档案": [
                {"序号": seq, "模块": row["kind"], "业务日": row["as_of"]}
                for seq, row in rows.items()
            ]
        }
    if op == "replay":
        return service.replay(item["seq"])
    try:
        if op == "publish":
            return service.publish(item["config"], item["as_of"])
        if op in _REPORTS:
            return service.report(op, item["start"], item["end"], item["config"])
        return service.transact(
            item["kind"], item["config"], item["as_of"], op, expected=item.get("digest")
        )
    except (KeyError, TypeError, IndexError, AttributeError, RecursionError) as exc:
        # 非预期的业务字段结构只回滚本条。数据库与存储异常仍使整组失败。
        raise ValueError("账套配置中的业务字段类型或结构无效") from exc
