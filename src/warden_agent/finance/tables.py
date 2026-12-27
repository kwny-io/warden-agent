"""CSV 和 Excel 共用表头定义。只在本机读取明确指定的文件，不运行公式。"""

from __future__ import annotations

import csv
import re
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from io import BytesIO, TextIOWrapper
from pathlib import Path
from typing import Any, TextIO
from zipfile import BadZipFile, ZipFile


def money(cents: int) -> str:
    yuan, remainder = divmod(abs(cents), 100)
    return f"{'-' if cents < 0 else ''}{yuan}.{remainder:02d}"


@dataclass(frozen=True)
class Row:
    number: int
    cells: dict[str, str]

    def get(self, key: str) -> str:
        return self.cells.get(key, "")

    def require(self, key: str) -> str:
        if not self.get(key):
            raise ValueError(f"{key}不能为空")
        return self.get(key)

    def day(self, key: str = "日期") -> str:
        value = self.require(key)
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
        raise ValueError(f"{key}应为有效的 YYYY-MM-DD")

    def month(self, key: str = "月份") -> str:
        value = self.require(key)
        if not re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", value) or value.startswith("0000"):
            raise ValueError(f"{key}应为有效的 YYYY-MM")
        return value

    def hundredths(self, key: str, *, signed: bool = False) -> int:
        """金额、计薪天数和小时数均以百分之一为最小输入单位。"""
        value = self.require(key)
        if not re.fullmatch(r"-?[0-9]{1,18}(?:\.[0-9]{1,2})?", value):
            raise ValueError(f"{key}须为十进制数，整数最多18位，小数最多2位")
        whole, _, fraction = value.removeprefix("-").partition(".")
        cents = int(whole) * 100 + int(fraction.ljust(2, "0"))
        if value.startswith("-"):
            if not signed:
                raise ValueError(f"{key}不能为负数")
            return -cents
        return cents

    def amount(self, key: str, *, signed: bool = False) -> int:
        return self.hundredths(key, signed=signed)

    def nonzero(self, key: str, *, signed: bool = False) -> int:
        value = self.amount(key, signed=signed)
        if not value:
            raise ValueError(f"{key}不能为零")
        return value

    def count(self, key: str) -> int:
        if not re.fullmatch("[0-9]{1,6}", self.require(key)):
            raise ValueError(f"{key}须为最多6位的非负整数")
        return int(self.get(key))


def rounded(numerator: int, denominator: int) -> int:
    """非负金额按分四舍五入，避免中间结果舍入。"""
    whole, remainder = divmod(numerator, denominator)
    return whole + int(2 * remainder >= denominator)


# 类型、中文名、必填列、可选列。Excel 用完整列集判断类型，避免把收支表当银行表。
SCHEMAS = {
    "journal": ("凭证表", "日期 凭证号 科目 类别 借方 贷方", "流水号 摘要"),
    "opening": ("期初表", "科目 类别 借方 贷方", ""),
    "cashbook": ("收支表", "日期 凭证号 对方科目 类别 金额", "流水号 摘要"),
    "bank": ("银行表", "日期 金额", "流水号 摘要"),
    "claims": (
        "报销表",
        "日期 报销单号 费用类别 城市等级 职级 天数 金额 发票号 附件数",
        "票面金额 摘要",
    ),
    "rules": ("制度表", "规则编号 费用类别 城市等级 职级 每日限额 最少附件数", ""),
    "payroll": (
        "工资表",
        "月份 工号 月基本工资 应计薪天数 实际计薪天数 加班小时 加班时薪 奖金 津贴 "
        "个人社保 个人公积金 代扣个税 其他扣款",
        "已发金额",
    ),
    "aging": ("往来表", "基准日 方向 单据号 往来单位 发生日期 到期日 未结金额", ""),
    "assets": (
        "资产表",
        "基准月 资产编号 资产名称 开始折旧月 原值 预计净残值 折旧月数",
        "停止折旧月",
    ),
    "costs": ("成本表", "月份 批次号 产品 完工数量 直接材料 直接人工 分配工时 当月制造费用", ""),
    "cashflow": ("现金流表", "月份 现金流入 现金流出 期末现金", ""),
}
_ALIASES = {
    "凭证编号": "凭证号",
    "会计科目": "科目",
    "科目类别": "类别",
    "借方金额": "借方",
    "贷方金额": "贷方",
    "交易日期": "日期",
    "交易金额": "金额",
    "交易流水号": "流水号",
    "员工编号": "工号",
    "员工工号": "工号",
    "基本工资": "月基本工资",
    "工资月份": "月份",
    "实发工资": "已发金额",
    "加班时数": "加班小时",
    "个人所得税": "代扣个税",
    "账龄基准日": "基准日",
    "截止日期": "基准日",
    "到期日期": "到期日",
    "未结余额": "未结金额",
    "固定资产编号": "资产编号",
    "固定资产名称": "资产名称",
    "资产原值": "原值",
    "净残值": "预计净残值",
    "折旧起始月": "开始折旧月",
    "使用月数": "折旧月数",
    "生产批次": "批次号",
    "产品名称": "产品",
    "产量": "完工数量",
    "工时": "分配工时",
    "流入合计": "现金流入",
    "流出合计": "现金流出",
    "月末现金余额": "期末现金",
}
_IDS = {
    "凭证号",
    "流水号",
    "工号",
    "发票号",
    "报销单号",
    "资产编号",
    "单据号",
    "批次号",
    "规则编号",
}


@dataclass(frozen=True)
class Sheet:
    name: str
    header: list[str]
    line: int
    rows: list[tuple[int, list[str]]]


class CsvUpload(BytesIO):
    """请求内一次性 CSV 缓冲区。名称只用于报错，不对应本机路径。"""

    name = "input.csv"


type CsvSource = Path | CsvUpload
type Source = CsvSource | Sheet


def open_csv(source: CsvSource) -> TextIO:
    if isinstance(source, CsvUpload):
        source.seek(0)
        return TextIOWrapper(source, encoding="utf-8-sig", newline="")
    return source.open(encoding="utf-8-sig", newline="")


def _columns(kind: str) -> tuple[set[str], set[str]]:
    _, required, optional = SCHEMAS[kind]
    must = set(required.split())
    return must, must | set(optional.split()) | {"币种"}


def _check_header(header: list[str], kind: str) -> None:
    if not header or "" in header or len(set(header)) != len(header):
        raise ValueError("表头为空或列名重复")
    required, allowed = _columns(kind)
    if missing := required - set(header):
        raise ValueError("缺列 " + "、".join(sorted(missing)))
    if extra := set(header) - allowed:
        raise ValueError("未知列 " + "、".join(sorted(extra)))


def table_rows(source: Source, kind: str) -> Iterator[tuple[int, list[str], list[str]]]:
    if isinstance(source, Sheet):
        for number, fields in source.rows:
            yield number, source.header, fields
        return
    with open_csv(source) as file:
        reader = csv.reader(file, strict=True)
        try:
            header = [c.strip() for c in next(reader, [])]
            _check_header(header, kind)
            for fields in reader:
                if fields:
                    yield reader.line_num, header, fields
        except csv.Error as exc:
            raise ValueError(f"CSV 格式错误（第{reader.line_num}行）{exc}") from exc


def _label(text: str) -> str:
    text = re.sub(r"\s+|[（(]元[）)]", "", text)
    return _ALIASES.get(text, text)


def _value(cell: Any, field: str) -> str:
    v = cell.value
    if v is None:
        return ""
    if cell.data_type in ("f", "e") or isinstance(v, bool):
        raise ValueError(f"{cell.coordinate} 含公式、错误或布尔值，请核实后粘贴为值")
    if isinstance(v, date):
        if isinstance(v, datetime) and v.time() != datetime.min.time():
            raise ValueError(f"{cell.coordinate} 请使用纯日期")
        return v.isoformat()[: 7 if field in ("月份", "基准月", "开始折旧月", "停止折旧月") else 10]
    if isinstance(v, (int, float)):
        if field in _IDS:
            if v < 0 or int(v) != v or v >= 10**15:
                raise ValueError(f"{cell.coordinate} 编号可能丢失精度，请用文本格式")
            mask = str(cell.number_format)
            width = len(mask) if re.fullmatch("0{1,32}", mask) else 0
            return str(int(v)).zfill(width)
        if "%" in str(cell.number_format):
            raise ValueError(f"{cell.coordinate} 不能用百分数代替金额或数量")
        return str(int(v)) if int(v) == v else format(Decimal(str(v)), "f")
    return str(v).strip()


def _identify(header: list[str]) -> str:
    matches = []
    for kind in SCHEMAS:
        required, allowed = _columns(kind)
        if required <= set(header) <= allowed:
            matches.append(kind)
    if len(matches) != 1:
        nearest = min(SCHEMAS, key=lambda k: len(set(header) ^ _columns(k)[0]))
        try:
            _check_header(header, nearest)
        except ValueError as exc:
            raise ValueError(f"无法识别表头，按{SCHEMAS[nearest][0]}检查时{exc}") from exc
        raise ValueError("表头存在多种匹配")
    _check_header(header, matches[0])
    return matches[0]


def _sheet(ws: Any) -> tuple[str, Sheet]:
    header: list[str] = []
    result: list[tuple[int, list[str]]] = []
    start = line = 0
    kind = ""
    # 不信任第三方导出的 dimension，防止只读到一部分数据。
    ws.reset_dimensions()
    for number, cells in enumerate(ws.iter_rows(), 1):
        if number > 200_000 or len(cells) > 256:
            raise ValueError("超过每张表20万行或256列的限制")
        used = [i for i, cell in enumerate(cells) if cell.value is not None and cell.value != ""]
        if not used:
            continue
        if not header:
            if number > 10:
                raise ValueError("前10行未找到表头")
            if len(used) == 1 and cells[used[0]].data_type in ("s", "inlineStr"):
                continue
            start, line = used[0], number
            header = [_label(_value(c, "")) for c in cells[start : used[-1] + 1]]
            kind = _identify(header)
            continue
        if used[0] < start or used[-1] >= start + len(header):
            raise ValueError(f"第{number}行有表头范围外的数据")
        result.append(
            (
                number,
                [
                    _value(cells[start + i], key) if start + i < len(cells) else ""
                    for i, key in enumerate(header)
                ],
            )
        )
    if not header or not result:
        raise ValueError("缺少可识别的表头或数据行")
    return kind, Sheet(str(ws.title), header, line, result)


def read_excel(path: Path) -> dict[str, Sheet]:
    from openpyxl import load_workbook

    if path.suffix.lower() != ".xlsx":
        raise ValueError("请用 .xlsx 工作簿，旧版 .xls 需先另存")
    sheets: dict[str, Sheet] = {}
    try:
        with path.open("rb") as stream:
            with ZipFile(stream) as archive:
                if sum(i.file_size for i in archive.infolist()) > 64 * 1024 * 1024:
                    raise ValueError("Excel 解压后超过64 MiB，请拆分工作簿")
            with closing(
                load_workbook(stream, read_only=True, data_only=False, keep_links=False)
            ) as book:
                for ws in book.worksheets:
                    try:
                        if ws.sheet_state != "visible":
                            raise ValueError("请先核实并移除或显示隐藏表")
                        kind, sheet = _sheet(ws)
                        if kind in sheets:
                            raise ValueError(
                                f"与 {sheets[kind].name} 同属{SCHEMAS[kind][0]}，请先合并"
                            )
                        sheets[kind] = sheet
                    except ValueError as exc:
                        raise ValueError(f"{ws.title} / {exc}") from exc
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path.name} / {exc}") from exc
    except (
        BadZipFile,
        EOFError,
        KeyError,
        IndexError,
        TypeError,
        SyntaxError,
        OverflowError,
    ) as exc:
        raise ValueError(f"{path.name} 工作簿损坏或格式不受支持") from exc
    if not sheets:
        raise ValueError("工作簿没有数据表")
    return sheets


def read[T](source: Source, kind: str, parse: Callable[[Row], T]) -> tuple[T, ...]:
    items: list[T] = []
    line = 1
    try:
        for line, header, fields in table_rows(source, kind):
            if len(fields) != len(header):
                raise ValueError("列数与表头不一致")
            if any(not value.isprintable() for value in fields):
                raise ValueError("字段不能含控制字符或换行")
            row = Row(line, dict(zip(header, map(str.strip, fields), strict=True)))
            if "币种" in header and row.get("币种") not in ("CNY", "人民币"):
                raise ValueError("只支持人民币，请核对币种")
            items.append(parse(row))
        if not items:
            raise ValueError("没有数据行")
    except ValueError as exc:
        raise ValueError(f"{source.name} 第{line}行 {exc}") from exc
    return tuple(items)
