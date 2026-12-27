"""离线 ERP 适配器。一次读取两个文件，按配置解析人民币元，返回整数分。"""

import csv
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any

from warden_agent.finance.tables import Row

type Data = dict[str, Any]
_FIELDS = {"book", "id", "day", "number", "account", "debit", "credit"}
_KINDS = ("资产", "负债", "权益", "成本", "收入", "费用")


def _unique(pairs: list[tuple[str, Any]]) -> Data:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("ERP 映射存在重复键")
    return obj


def _text(value: object, label: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable():
        raise ValueError(f"{label}须为非空文本，不能含首尾空格或控制字符")
    if value.startswith(("=", "+", "-", "@")):
        raise ValueError(f"{label}不能以公式标记开头")
    return value


def _config(raw: str) -> tuple[str, dict[str, str], dict[str, dict[str, str]]]:
    try:
        cfg = json.loads(raw, object_pairs_hook=_unique)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("ERP 映射 JSON 格式错误") from exc
    if not isinstance(cfg, dict) or set(cfg) != {"system", "columns", "accounts"}:
        raise ValueError("ERP 映射只允许且必须包含 system、columns、accounts")
    system = cfg["system"]
    if not isinstance(system, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", system):
        raise ValueError("系统标识须为 1 至 32 位 ASCII 字母或数字，可含下划线和短横线")
    columns = cfg["columns"]
    if not isinstance(columns, dict) or set(columns) != _FIELDS:
        raise ValueError("ERP 列映射字段不完整或有多余字段")
    if len({_text(v, "外部列名") for v in columns.values()}) != len(_FIELDS):
        raise ValueError("ERP 列映射重复")
    accounts = cfg["accounts"]
    if not isinstance(accounts, dict) or not accounts:
        raise ValueError("ERP 科目映射不能为空")
    kinds: dict[str, str] = {}
    for code, spec in accounts.items():
        _text(code, "科目编码")
        if not isinstance(spec, dict) or set(spec) != {"account", "kind"}:
            raise ValueError("每个科目映射须且仅须包含 account 和 kind")
        account = _text(spec["account"], "科目名称")
        kind = spec["kind"]
        if account in {"工资费用", "应付职工薪酬"}:
            raise ValueError("工资专用科目必须通过工资批次入账")
        if kind not in _KINDS or kinds.setdefault(account, kind) != kind:
            raise ValueError("科目类别无效或同一科目类别不一致")
    return system, columns, accounts


def _line(row: Row, accounts: dict[str, dict[str, str]]) -> Data:
    code = _text(row.get("account"), "科目编码")
    if code not in accounts:
        raise ValueError("未知科目编码，请核对映射")
    debit = row.amount("debit") if row.get("debit") else 0
    credit = row.amount("credit") if row.get("credit") else 0
    if bool(debit) == bool(credit) or max(debit, credit) >= 2**63:
        raise ValueError("借贷金额必须恰有一方为正且在整数分范围内")
    return {**accounts[code], "debit": debit, "credit": credit}


def _parse(
    text: str, columns: dict[str, str], accounts: dict[str, dict[str, str]], book: str
) -> tuple[str, int, list[Data]]:
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    groups: dict[str, Data] = {}
    numbers: dict[str, str] = {}
    month = ""
    count = 0
    try:
        header = next(reader, [])
        if len(header) != len(columns) or set(header) != set(columns.values()):
            raise ValueError("表头与映射不一致，存在缺列、重复列或多余列")
        keys = {v: k for k, v in columns.items()}
        fields = [keys[name] for name in header]
        for cells in reader:
            if not cells:
                continue
            if len(cells) != len(fields):
                raise ValueError("数据列数与表头不一致")
            row = Row(reader.line_num, dict(zip(fields, cells, strict=True)))
            if row.get("book") != book:
                raise ValueError("存在与当前账套不一致的数据")
            day = row.day("day")
            month = month or day[:7]
            if day[:7] != month:
                raise ValueError("一次仅允许导入同一月份的数据")
            external = _text(row.get("id"), "来源单号")
            number = _text(row.get("number"), "凭证号")
            if number.upper().startswith("PAY-"):
                raise ValueError("PAY- 凭证号由工资批次专用")
            if numbers.setdefault(number, external) != external:
                raise ValueError("同月凭证号不能对应多个来源单号")
            item = groups.setdefault(
                external, {"day": day, "number": number, "external_id": external, "lines": []}
            )
            if item["day"] != day or item["number"] != number:
                raise ValueError("同一来源单号不能对应不同日期或凭证号")
            item["lines"].append(_line(row, accounts))
            count += 1
    except csv.Error as exc:
        raise ValueError(f"ERP CSV 第{reader.line_num}行格式错误") from exc
    except ValueError as exc:
        raise ValueError(f"ERP CSV 第{reader.line_num}行 {exc}") from exc
    if not groups:
        raise ValueError("ERP CSV 没有数据行")
    for item in groups.values():
        lines = item["lines"]
        if len({line["account"] for line in lines}) < 2:
            raise ValueError(f"凭证 {item['number']} 至少需要两个不同科目")
        if sum(line["debit"] - line["credit"] for line in lines):
            raise ValueError(f"凭证 {item['number']} 借贷不平衡")
    return month, count, list(groups.values())


def _snapshot(path: Path, suffix: str) -> bytes:
    if not isinstance(path, Path) or path.suffix.lower() != suffix:
        raise ValueError(f"请提供本地 {suffix} 文件")
    if str(path).startswith(("//", "\\\\")):
        raise ValueError("不允许网络共享路径")
    try:
        return path.read_bytes()
    except (OSError, ValueError) as exc:
        raise ValueError(f"无法读取 ERP {suffix} 文件") from exc


def read_erp(path: Path, mapping: Path, book: str) -> Data:
    _text(book, "账套")
    data = _snapshot(path, ".csv")
    config = _snapshot(mapping, ".json")
    try:
        system, columns, accounts = _config(config.decode("utf-8-sig"))
        month, count, items = _parse(data.decode("utf-8-sig"), columns, accounts, book)
    except UnicodeDecodeError as exc:
        raise ValueError("ERP 文件和映射必须使用 UTF-8 编码") from exc
    digest = hashlib.sha256(b"warden.finance.erp.v1\0")
    for raw in (data, config):
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return {
        "system": system,
        "book": book,
        "month": month,
        "digest": digest.hexdigest(),
        "rows": count,
        "vouchers": items,
    }
