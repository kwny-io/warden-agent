"""单机队列和双机节点共用账套权限、业务处理、幂等回执。仅接收数据，不接收服务器路径。"""

import base64
import binascii
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from warden_agent.finance.books_transport import check_encoded, execute_books
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.tables import CsvUpload
from warden_agent.finance.transactions import transaction
from warden_agent.finance.workflow import Payroll, authenticate

type Data = dict[str, Any]
type Request = tuple[bytes, Data]
type Reply = tuple[int, Data]

FIELDS = {
    "books": {"config"},
    "import": {"csv"},
    "submit": {"month", "csv"},
    "approve": {"batch"},
    "reconcile": {"batch", "csv"},
    "replay": {"batch"},
    "post-payroll": {"batch", "date"},
    "report": {"month"},
    "review": {"month"},
    "request-close": {"month"},
    "close": {"month", "digest"},
    "audit": {"month"},
}
MAX_CSV = 16 * 1024 * 1024
_MAX_ENCODED_CSV = 4 * ((MAX_CSV + 2) // 3)
# 额外空间留给账套、请求编号、月份、JSON 字段和转义。
MAX_REQUEST_BYTES = _MAX_ENCODED_CSV + 16 * 1024
CSV_SIZE_ERROR = "CSV 必须非空且不超过 16 MiB"
_CHUNK = 256 * 1024  # 每块包含整数个 Base64 四元组。


def _check(req: Data) -> None:
    op = req.get("operation")
    if not isinstance(op, str) or op not in FIELDS:
        raise ValueError("不支持的账套操作")
    if req.keys() != FIELDS[op] | {"book", "operation", "request_id"}:
        raise ValueError("业务字段缺失或多余")
    for field, value in req.items():
        if field == "csv":
            if not isinstance(value, str) or not 0 < len(value) <= _MAX_ENCODED_CSV:
                raise ValueError(CSV_SIZE_ERROR)
            if len(value) % 4 or not value.isascii() or not value.isprintable():
                raise ValueError("CSV 编码无效")
            # 同样长度的 Base64 可代表三种原文长度，先拦截超限的末组。
            padding = int(value.endswith("=")) + int(value.endswith("=="))
            if len(value) // 4 * 3 - padding > MAX_CSV:
                raise ValueError(CSV_SIZE_ERROR)
        elif field == "config":
            check_encoded(value)
        elif field == "batch":
            if type(value) is not int or not 0 < value < 2**63:
                raise ValueError("无效批次")
        elif not isinstance(value, str) or not value or len(value) > 256 or not value.isprintable():
            raise ValueError("无效业务参数")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,96}", req["request_id"]):
        raise ValueError("请求编号须为 1 至 96 位英文、数字、点、下划线或短横线")


def _fingerprint(req: Data) -> str:
    """保持第六阶段 json.dumps(sort_keys=True) 摘要兼容，避免再复制整份编码字节。"""
    digest = hashlib.sha256()
    for part in json.JSONEncoder(sort_keys=True).iterencode(req):
        for start in range(0, len(part), _CHUNK):
            digest.update(part[start : start + _CHUNK].encode())
    return digest.hexdigest()


def _write_csv(stream: CsvUpload, encoded: str) -> None:
    total = 0
    for start in range(0, len(encoded), _CHUNK):
        part = encoded[start : start + _CHUNK]
        if start + _CHUNK < len(encoded) and "=" in part:
            raise ValueError("CSV 编码无效")
        try:
            chunk = base64.b64decode(part, validate=True)
        except binascii.Error as exc:
            raise ValueError("CSV 编码无效") from exc
        total += len(chunk)
        if total > MAX_CSV:
            raise ValueError(CSV_SIZE_ERROR)
        stream.write(chunk)
    if not total:
        raise ValueError(CSV_SIZE_ERROR)


def _operate(desk: Payroll, req: Data) -> Data:
    op = req["operation"]
    if op == "books":
        return execute_books(desk, req["config"])
    journal = Journal(desk)
    if "csv" in req:
        with CsvUpload() as source:
            _write_csv(source, req["csv"])
            if op == "submit":
                return desk.submit(req["month"], source)
            if op == "reconcile":
                return desk.process(op, req["batch"], receipts=source)
            return journal.import_journal(source)
    if op in ("approve", "replay"):
        return desk.process(op, req["batch"])
    if op == "post-payroll":
        return journal.post_payroll(req["batch"], req["date"])
    return journal.period(req["month"], op.replace("-", "_"), expected=req.get("digest"))


def _apply(db: sqlite3.Connection, token: bytes, req: Data) -> tuple[Data, bool]:
    _check(req)
    desk = authenticate(db, req["book"], token)
    key = (desk.book, desk.actor, desk.role, req["request_id"])
    fingerprint = _fingerprint(req)
    db.execute("""CREATE TABLE IF NOT EXISTS finance_ha_requests(
        book TEXT NOT NULL,actor TEXT NOT NULL,role TEXT NOT NULL,id TEXT NOT NULL,
        fingerprint TEXT NOT NULL,result TEXT NOT NULL,PRIMARY KEY(book,actor,role,id)
    ) WITHOUT ROWID""")
    previous = db.execute(
        """SELECT fingerprint,result FROM finance_ha_requests
           WHERE book=? AND actor=? AND role=? AND id=?""",
        key,
    ).fetchone()
    if previous:
        if previous[0] != fingerprint:
            raise ValueError("同一请求编号已用于不同内容")
        return json.loads(previous[1]), False
    result = _operate(desk, req)
    if desk._exports:
        raise ValueError("服务模式禁止本机文件导出")
    payload = json.dumps(result, ensure_ascii=False, allow_nan=False)
    db.execute("INSERT INTO finance_ha_requests VALUES (?,?,?,?,?,?)", (*key, fingerprint, payload))
    return result, True


def apply_batch(db: sqlite3.Connection, batch: list[Request]) -> tuple[list[Reply], bool]:
    """独立请求按顺序执行。业务错误仅撤销本条，存储错误必须使外层事务失败。"""
    if not db.in_transaction:
        raise RuntimeError("需要外层提交事务")
    changed = False
    replies: list[Reply] = []
    for token, req in batch:
        db.execute("SAVEPOINT request")
        try:
            result, created = _apply(db, token, req)
        except (PermissionError, ValueError, OverflowError) as exc:
            db.execute("ROLLBACK TO request")
            if isinstance(exc, PermissionError):
                replies.append((403, {"error": "无权执行该操作"}))
            else:
                replies.append((400, {"error": str(exc)[:240]}))
        else:
            changed |= created
            replies.append((200, result))
        db.execute("RELEASE request")
    return replies, changed


class Local:
    """一台主机、一个常驻写入进程。每组只申请一次 SQLite 写锁。"""

    cluster = "local"

    def __init__(self, path: Path):
        self.path = path

    def process(self, batch: list[Request]) -> list[Reply]:
        with transaction(self.path) as db:
            replies, _ = apply_batch(db, batch)
        return replies

    def status(self) -> Data:
        return {"cluster": self.cluster, "role": "local"}
