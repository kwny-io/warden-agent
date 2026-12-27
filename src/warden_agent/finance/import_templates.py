"""按用户指定的版本和映射预检单张表。仅整表通过后返回标准 UTF-8 CSV 文本。

mapping 从原始列名映射到 tables.SCHEMAS 中的标准列名。header_row 从 1 开始。
错误记录保留原始数据行号，摘要涵盖来源字节、模板和预检结果，调用方负责归档。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Generator, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any
from zipfile import BadZipFile, ZipFile

from warden_agent.finance.data import _cash_pair, _claim, _entry, _key, _pay_row
from warden_agent.finance.records import Asset, Balance, Batch, CashMonth
from warden_agent.finance.tables import SCHEMAS, Row, _check_header, _value

type Data = dict[str, Any]
_MAX_BYTES = 64 * 1024 * 1024
_MAX_ROWS = 200_000


def _sha(data: Data) -> str:
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _text(s: str) -> str:
    if not isinstance(s, str) or not s or s.strip() != s or not s.isprintable():
        raise ValueError("模板名称、版本及列名须为非空规范文本")
    return s


def _template(config: Data) -> Data:
    required = {"kind", "name", "version", "mapping"}
    if (
        not isinstance(config, dict)
        or not required <= config.keys()
        or config.keys() - required - {"sheet", "header_row"}
    ):
        raise ValueError("模板字段缺失或多余")
    kind = _text(config["kind"])
    if kind not in SCHEMAS:
        raise ValueError("不支持的模板类别")
    _text(config["name"])
    version = config["version"]
    if not (type(version) is int and version > 0):
        _text(version)
    n = config.get("header_row", 1)
    if type(n) is not int or not 1 <= n <= _MAX_ROWS:
        raise ValueError("表头行号无效")
    if "sheet" in config:
        _text(config["sheet"])
    mapping = config["mapping"]
    if not isinstance(mapping, dict) or not mapping:
        raise ValueError("需要原始列名至标准列名的映射")
    for k in mapping:
        _text(k)
    _check_header([_text(v) for v in mapping.values()], kind)
    return {**config, "header_row": n, "mapping": dict(mapping)}


def _csv(raw: bytes) -> Generator[tuple[int, list[Any]], None, None]:
    with io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8-sig", newline="") as stream:
        reader = csv.reader(stream, strict=True)
        try:
            for cells in reader:
                yield reader.line_num, cells
        except (UnicodeDecodeError, csv.Error) as exc:
            raise ValueError(f"第{reader.line_num}行 CSV 格式错误或不是 UTF-8") from exc


def _excel(raw: bytes, sheet: str) -> Generator[tuple[int, list[Any]], None, None]:
    from openpyxl import load_workbook

    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            if sum(i.file_size for i in archive.infolist()) > _MAX_BYTES:
                raise ValueError("工作簿解压后超过 64 MiB")
        with closing(
            load_workbook(io.BytesIO(raw), read_only=True, data_only=False, keep_links=False)
        ) as wb:
            if sheet not in wb.sheetnames or wb[sheet].sheet_state != "visible":
                raise ValueError("工作表缺失或已隐藏")
            ws = wb[sheet]
            ws.reset_dimensions()
            for i, cells in enumerate(ws.iter_rows(), 1):
                yield i, list(cells)
    except (
        BadZipFile,
        KeyError,
        TypeError,
        IndexError,
        OverflowError,
        SyntaxError,
        EOFError,
    ) as exc:
        raise ValueError("工作簿损坏或格式无效") from exc


def _cell(cell: Any, field: str) -> str:
    raw = cell if isinstance(cell, str) else cell.value
    if isinstance(raw, str) and not raw.isprintable():
        raise ValueError("字段不能含控制字符或换行")
    value = cell.strip() if isinstance(cell, str) else _value(cell, field)
    if value.startswith(("=", "+", "@")) or (
        value.startswith("-") and field not in ("金额", "期末现金")
    ):
        raise ValueError("不允许公式标记")
    return value


class _Inspection:
    def __init__(self, cfg: Data) -> None:
        self.cfg = cfg
        self.errors: list[Data] = []
        self.count = self.bad = 0
        self.out = io.StringIO(newline="")
        self.writer = csv.writer(self.out, lineterminator="\n")
        self.header: list[str] = []
        self.seen: dict[tuple[str, ...], int] = {}
        self.kinds: dict[str, str] = {}
        self.vouchers: dict[str, Data] = {}
        self.period = ""
        self.pools: dict[str, Data] = {}

    def error(self, line: int, field: str, message: str) -> None:
        self.bad += 1
        if len(self.errors) < 200:
            self.errors.append({"row": line, "field": field, "message": message[:256]})

    def unique(self, n: int, *key: str) -> None:
        previous = self.seen.setdefault(key, n)
        if previous != n:
            raise ValueError(f"重复记录，首次出现于第{previous}行")

    def same_period(self, period: str) -> None:
        if self.period and self.period != period:
            raise ValueError("同一模板的期间或基准日不一致")
        self.period = period

    def validate(self, row: Row) -> None:
        k = self.cfg["kind"]
        n = row.number
        if "币种" in row.cells and row.get("币种") not in ("CNY", "人民币"):
            raise ValueError("只支持人民币，请核对币种")
        if k == "payroll":
            pay = _pay_row(row)
            self.same_period(pay.month)
            self.unique(n, pay.month, pay.employee)
        elif k in ("journal", "opening"):
            entry = _entry(row, opening=k == "opening")
            if self.kinds.setdefault(entry.account, entry.kind) != entry.kind:
                raise ValueError("同一科目的类别冲突")
            if k == "opening":
                self.unique(n, entry.account)
            else:
                self.same_period(entry.day[:7])
                if entry.account in (
                    "工资费用",
                    "应付职工薪酬",
                ) or entry.voucher.upper().startswith("PAY-"):
                    raise ValueError("工资专用科目和凭证号不能手工入账")
            if max(entry.debit, entry.credit) >= 2**63:
                raise ValueError("借贷金额超出入账范围")
            group = self.vouchers.setdefault(
                entry.voucher, {"first": n, "day": entry.day, "balance": 0}
            )
            if group["day"] != entry.day:
                raise ValueError("同一凭证号跨日")
            group["balance"] += entry.debit - entry.credit
            group.setdefault("first_account", entry.account)
            if group["first_account"] != entry.account:
                group["multiple"] = True
        elif k == "bank":
            row.day()
            row.nonzero("金额", signed=True)
            if row.get("流水号"):
                self.unique(n, row.get("流水号"))
        elif k == "cashbook":
            pair = _cash_pair(row, "银行存款")
            for item in pair:
                if self.kinds.setdefault(item.account, item.kind) != item.kind:
                    raise ValueError("同一科目的类别冲突")
            self.unique(n, pair[0].day[:7], pair[0].voucher)
        elif k == "claims":
            _claim(row)
        elif k == "rules":
            self.unique(n, *_key(row))
            row.require("规则编号")
            row.amount("每日限额")
            row.count("最少附件数")
        elif k == "assets":
            asset = Asset.parse(row)
            self.same_period(asset.month)
            self.unique(n, asset.code)
        elif k == "aging":
            balance = Balance.parse(row)
            self.same_period(balance.as_of.isoformat())
            self.unique(n, balance.side, balance.party, balance.reference)
        elif k == "costs":
            batch = Batch.parse(row)
            self.unique(n, batch.month, batch.code)
            pool = self.pools.setdefault(batch.month, {"first": n, "pool": batch.pool, "hours": 0})
            if pool["pool"] != batch.pool:
                raise ValueError("同月制造费用不一致")
            pool["hours"] += batch.hours
        elif k == "cashflow":
            self.unique(n, CashMonth.parse(row).month)
        else:
            raise ValueError("未定义模板校验规则")

    def inspect(self, rows: Iterator[tuple[int, list[Any]]], excel: bool) -> None:
        start = self.cfg["header_row"]
        offset = 0
        for number, cells in rows:
            if number > _MAX_ROWS or len(cells) > 256:
                raise ValueError("超过每张表20万行或256列的限制")
            if number < start:
                continue
            if excel:
                while cells and cells[-1].value in (None, ""):
                    cells.pop()
                if not self.header:
                    offset = next((i for i, c in enumerate(cells) if c.value not in (None, "")), 0)
                elif any(c.value not in (None, "") for c in cells[:offset]):
                    self.count += 1
                    self.error(number, "列数", "表头范围外存在数据")
                    continue
                cells = cells[offset:]
            if not self.header:
                try:
                    header = [_cell(cell, "") for cell in cells]
                    mapping = self.cfg["mapping"]
                    if (
                        number != start
                        or len(header) != len(mapping)
                        or set(header) != mapping.keys()
                    ):
                        raise ValueError("表头与模板不一致，存在缺列、重名或多余列")
                except ValueError as exc:
                    self.error(start, "表头", str(exc))
                    return
                self.header = [mapping[k] for k in header]
                self.writer.writerow(self.header)
                continue
            if not cells:
                continue
            self.count += 1
            if len(cells) > len(self.header) or (not excel and len(cells) != len(self.header)):
                self.error(number, "列数", "数据列数与表头不一致")
                continue
            values = {}
            for i, key in enumerate(self.header):
                try:
                    values[key] = _cell(cells[i], key) if i < len(cells) else ""
                except ValueError as exc:
                    self.error(number, key, str(exc))
            if len(values) != len(self.header):
                continue
            try:
                self.validate(Row(number, values))
            except ValueError as exc:
                field = next((k for k in self.header if k in str(exc)), "")
                self.error(number, field, str(exc))
                continue
            self.writer.writerow(values.values())
        if not self.header or not self.count:
            self.error(start, "表头", "缺少表头或数据行")
        for group in self.vouchers.values():
            if group["balance"] or not group.get("multiple"):
                self.error(group["first"], "借方/贷方", "须含两个科目且借贷平衡")
        for pool in self.pools.values():
            if pool["pool"] and not pool["hours"]:
                self.error(pool["first"], "分配工时", "当月制造费用非零，合计工时不能为零")


def inspect_import(path: Path, config: Data) -> Data:
    """来源只读取一次。格式错误在表内逐行定位，文件或模板本身不可用则拒绝。"""
    cfg = _template(config)
    suffix = path.suffix.lower()
    if suffix not in (".xlsx", ".csv"):
        raise ValueError("模板预检仅支持 CSV 和 XLSX")
    excel = suffix == ".xlsx"
    if excel != ("sheet" in cfg):
        raise ValueError("XLSX 需指定工作表，CSV 请移除 sheet")
    with path.open("rb") as stream:
        raw = stream.read(_MAX_BYTES + 1)
    if not raw or len(raw) > _MAX_BYTES:
        raise ValueError("输入不能为空且不能超过 64 MiB")
    check = _Inspection(cfg)
    with closing(_excel(raw, cfg["sheet"]) if excel else _csv(raw)) as rows:
        check.inspect(rows, excel)
    normalized = check.out.getvalue() if not check.bad else ""
    result: Data = {
        **cfg,
        "sheet": cfg.get("sheet"),
        "algorithm": "import-template-v1",
        "source_name": path.name,
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "template_sha256": _sha(cfg),
        "ok": check.bad == 0,
        "row_count": check.count,
        "error_count": check.bad,
        "errors": check.errors,
        "normalized_sha256": hashlib.sha256(normalized.encode()).hexdigest()
        if normalized
        else None,
    }
    return {**result, "digest": _sha(result), "normalized_csv": normalized}
