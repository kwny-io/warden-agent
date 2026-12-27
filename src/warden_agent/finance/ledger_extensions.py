"""单账套辅助核算、原凭证追溯、冲销与损益结转计划。金额为整数分。

调用方在同一账套事务中提供完整 verified_history，负责锁期、双人审批及落库。
辅助维度绑定凭证编号和从 1 开始的分录序号，省略 line 表示整张凭证。
"""

from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from typing import Any

from warden_agent.finance import journal_store as store
from warden_agent.finance.general_ledger import _post, _row, _trial, general_ledger
from warden_agent.finance.ledger import Totals
from warden_agent.finance.verified_history import History

type Data = dict[str, Any]
type Tags = tuple[str, str]
type Locator = tuple[int, int]

_PROFIT = "本年利润"
_RETAINED = "利润分配-未分配利润"
_PL = ("收入", "费用")
_PROTECTED = {
    _PROFIT,
    _RETAINED,
    "工资费用",
    "应付职工薪酬",
    "应收账款",
    "应付账款",
    "预收账款",
    "预付账款",
    "代扣个税",
    "个人社保",
    "个人公积金",
    "其他扣款",
    "固定资产",
    "累计折旧",
    "固定资产减值准备",
}


def _chart(accounts: object) -> tuple[dict[str, Data], dict[str, tuple[str, ...]], dict[str, str]]:
    if not isinstance(accounts, list) or not accounts:
        raise ValueError("必须提供分级科目表 accounts")
    nodes: dict[str, Data] = {}
    codes: dict[str, str] = {}
    required = {"code", "name", "kind"}
    for item in accounts:
        if not isinstance(item, dict) or item.keys() not in (required, required | {"parent"}):
            raise ValueError("科目表字段不正确")
        code, name = item["code"], item["name"]
        store._text(code, "科目编码")
        store._text(name, "科目名")
        if code in nodes or name in codes:
            raise ValueError("科目编码或科目名称重复")
        if item["kind"] not in store._KINDS:
            raise ValueError("科目类别无效")
        if item.get("parent") is not None:
            store._text(item["parent"], "上级编码")
        nodes[code] = item
        codes[name] = code

    paths: dict[str, tuple[str, ...]] = {}
    parents = set()
    for code, item in nodes.items():
        chain = []
        seen: set[str] = set()
        step: str | None = code
        while step is not None:
            if step in seen:
                raise ValueError("科目层级存在循环")
            if step not in nodes or nodes[step]["kind"] != item["kind"]:
                raise ValueError("上级科目不存在或类别不一致")
            seen.add(step)
            chain.append(step)
            step = nodes[step].get("parent")
            if step is not None:
                parents.add(step)
        paths[code] = tuple(reversed(chain))
    return nodes, paths, {name: code for name, code in codes.items() if code not in parents}


def _invert(voucher: Data) -> list[Data]:
    return [{**line, "debit": line["credit"], "credit": line["debit"]} for line in voucher["lines"]]


def _tags(settings: object, by_id: dict[int, Data]) -> dict[Locator, Tags]:
    if not isinstance(settings, list):
        raise ValueError("辅助核算 dimensions 必须为列表")
    result: dict[Locator, Tags] = {}
    for row in settings:
        if (
            not isinstance(row, dict)
            or row.keys() - {"voucher", "line", "department", "project"}
            or not row.keys() & {"department", "project"}
        ):
            raise ValueError("辅助核算字段不正确")
        key = row.get("voucher")
        if type(key) is not int or key not in by_id:
            raise ValueError("辅助核算引用不存在的原凭证")
        count = len(by_id[key]["lines"])
        if "line" in row and (type(row["line"]) is not int or not 1 <= row["line"] <= count):
            raise ValueError("分录序号无效")
        for field in ("department", "project"):
            if field in row:
                store._text(row[field], "辅助维度")
        for pos in [row["line"]] if "line" in row else range(1, count + 1):
            if (key, pos) in result:
                raise ValueError("同一分录不能重复指定维度")
            result[key, pos] = (row.get("department", ""), row.get("project", ""))

    # 冲销凭证必须跟随原始分录，禁止把冲销金额转移至另一部门或项目。
    for key, row in by_id.items():
        if not row["source"].startswith("adjust:reverse:"):
            continue
        raw = row["source"].removeprefix("adjust:reverse:")
        original = (
            by_id.get(int(raw))
            if 0 < len(raw) <= 19 and raw.isascii() and raw.isdecimal() and raw[0] != "0"
            else None
        )
        if (
            not original
            or original["id"] >= key
            or original["day"] > row["day"]
            or original["source"].startswith("adjust:")
            or row["lines"] != _invert(original)
        ):
            raise ValueError("冲销凭证与原凭证不符")
        for pos in range(1, len(row["lines"]) + 1):
            expected = result.get((original["id"], pos), ("", ""))
            if result.setdefault((key, pos), expected) != expected:
                raise ValueError("冲销维度不能偏离原凭证")
    return result


def _metrics(row: Data) -> Totals:
    return Totals(row["期初余额"], row["借方发生"], row["贷方发生"])


def _add(total: Totals, delta: Totals) -> None:
    total.opening += delta.opening
    total.debit += delta.debit
    total.credit += delta.credit


def _axis(
    fields: tuple[str, ...],
    groups: dict[tuple[str, ...], Totals],
    codes: dict[str, str],
    ledger: dict[str, Data],
) -> list[Data]:
    totals: dict[str, Totals] = defaultdict(Totals)
    result = []
    for key, total in sorted(groups.items()):
        account = key[-1]
        _add(totals[account], total)
        tags = {field: value or None for field, value in zip(fields, key[:-1], strict=True)}
        result.append(
            {**tags, "科目编码": codes[account], **_row(account, ledger[account]["类别"], total)}
        )
    if any(totals[name] != _metrics(row) for name, row in ledger.items()):
        raise ValueError("辅助核算与总账发生额或余额不一致")
    return result


def expand_ledger(history: History, start: str, end: str, config: Data) -> Data:
    """汇总分级科目和部门、项目、部门项目组合。未分配维度为 null，参与勾稽。"""
    if not isinstance(config, dict) or config.keys() - {"accounts", "dimensions"}:
        raise ValueError("分级总账配置字段不正确")
    nodes, paths, codes = _chart(config.get("accounts"))
    chart = {name: nodes[code]["kind"] for name, code in codes.items()}
    base = general_ledger(history, start, end, chart=chart)
    by_id = {item["id"]: item for m, rows in history.items() if m <= end for item in rows}
    tags = _tags(config.get("dimensions", []), by_id)
    ledger = {row["科目"]: row for row in base["总账"]}
    levels: dict[str, Totals] = defaultdict(Totals)
    for name, row in ledger.items():
        for code in paths[codes[name]]:
            _add(levels[code], _metrics(row))
    hierarchy = [
        {
            "科目编码": code,
            "上级编码": nodes[code].get("parent"),
            "层级": len(paths[code]),
            "末级": nodes[code]["name"] in codes,
            **_row(nodes[code]["name"], nodes[code]["kind"], levels[code]),
        }
        for code in sorted(nodes, key=paths.__getitem__)
    ]
    roots = _trial([row for row in hierarchy if row["上级编码"] is None])

    dimensions = {
        "部门辅助账": ("部门",),
        "项目辅助账": ("项目",),
        "部门项目辅助账": ("部门", "项目"),
    }
    groups: dict[str, dict[tuple[str, ...], Totals]] = {k: defaultdict(Totals) for k in dimensions}
    details = []
    for item in sorted(by_id.values(), key=lambda x: (x["day"], x["id"])):
        key = item["id"]
        prior = item["day"][:7] < start
        for pos, line in enumerate(item["lines"], 1):
            account = line["account"]
            dept, project = tags.get((key, pos), ("", ""))
            for group, bucket in (
                ("部门辅助账", (dept, account)),
                ("项目辅助账", (project, account)),
                ("部门项目辅助账", (dept, project, account)),
            ):
                _post(groups[group][bucket], prior, line["debit"], line["credit"])
            details.append(
                {
                    "日期": item["day"],
                    "凭证编号": key,
                    "凭证号": item["number"],
                    "来源": item["source"],
                    "凭证摘要": item["digest"],
                    "分录序号": pos,
                    "科目编码": codes[account],
                    "科目": account,
                    "部门": dept or None,
                    "项目": project or None,
                    "计入期初": prior,
                    "借方": line["debit"],
                    "贷方": line["credit"],
                }
            )
    auxiliary = {k: _axis(fields, groups[k], codes, ledger) for k, fields in dimensions.items()}
    return {
        **base,
        "科目层级": hierarchy,
        "辅助明细": details,
        **auxiliary,
        "勾稽": {"平衡": True, "一级科目试算": roots, "逐科目核对": list(auxiliary)},
    }


def _line(name: str, kind: str, amount: int) -> Data:
    return {"account": name, "kind": kind, "debit": max(0, amount), "credit": max(0, -amount)}


def _closing(ledger: Data, action: str) -> list[Data]:
    rows = ledger["总账"]
    if any(row["期初余额"] for row in rows if row["类别"] in _PL or row["科目"] == _PROFIT):
        raise ValueError("以前年度损益或本年利润尚未结清")
    balances = {row["科目"]: row["期末余额"] for row in rows}
    lines = [
        _line(row["科目"], row["类别"], -row["期末余额"])
        for row in rows
        if row["类别"] in _PL and row["期末余额"]
    ]
    if action == "year_close":
        if lines:
            raise ValueError("请先完成损益结转")
        profit = -balances.get(_PROFIT, 0)
        if not profit:
            raise ValueError("本年利润无余额，无需年度结转")
        return [_line(_PROFIT, "权益", profit), _line(_RETAINED, "权益", -profit)]
    if not lines:
        raise ValueError("没有需要结转的损益余额")
    transfer = sum(line["credit"] - line["debit"] for line in lines)
    if transfer:
        lines.append(_line(_PROFIT, "权益", transfer))
    return lines


def correction_plan(history: History, config: Data, as_of: str) -> Data:
    """仅生成一张新凭证。月末按年初至当月尚未转出余额结转，年末再分配本年利润。"""
    store._date(as_of)
    if not isinstance(config, dict) or config.get("action") not in (
        "reverse",
        "period_close",
        "year_close",
    ):
        raise ValueError("未知调整类型")
    action = config["action"]
    fields = {"action", "voucher", "reason"} if action == "reverse" else {"action"}
    if config.keys() != fields:
        raise ValueError("调整配置字段不正确")
    month, year = as_of[:7], as_of[:4]
    ledger = general_ledger(history, f"{year}-01", month)
    rows = [r for group in history.values() for r in group]
    sources = {row["source"] for row in rows}
    if any(
        source.startswith("adjust:year:") and source.removeprefix("adjust:year:") >= year
        for source in sources
    ):
        raise ValueError("年度已结转，禁止重复或追溯调整")
    origin = None
    if action == "reverse":
        store._text(config["reason"], "冲销原因")
        key = config["voucher"]
        if type(key) is not int or key <= 0:
            raise ValueError("原凭证编号无效")
        original = next((row for row in rows if row["id"] == key), None)
        if not original or original["day"] > as_of:
            raise ValueError("找不到基准日之前或当天的原凭证")
        if not original["source"].startswith(("manual:", "erp:")) or any(
            line["account"] in _PROTECTED for line in original["lines"]
        ):
            raise ValueError("专用业务、期初和调整凭证不得直接冲销")
        origin = {field: original[field] for field in ("id", "day", "number", "source", "digest")}
        lines = _invert(original)
        number, source = f"ADJ-R-{key}", f"adjust:reverse:{key}"
    else:
        if int(as_of[-2:]) != monthrange(int(year), int(month[-2:]))[1]:
            raise ValueError("损益结转必须在月末")
        if action == "year_close":
            if not as_of.endswith("-12-31"):
                raise ValueError("年度结转必须在 12 月 31 日")
            number, source = f"ADJ-Y-{year}", f"adjust:year:{year}"
        else:
            number, source = f"ADJ-P-{month}", f"adjust:period:{month}"
        if source in sources:
            raise ValueError("同一期间不得重复结转")
        if any(ledger["科目表"].get(account, "权益") != "权益" for account in (_PROFIT, _RETAINED)):
            raise ValueError("结转科目必须为权益类")
        lines = _closing(ledger, action)
    if source in sources:
        raise ValueError("原凭证已经冲销")
    if action != "year_close" and any(
        s.startswith("adjust:period:") and s.removeprefix("adjust:period:") >= month
        for s in sources
    ):
        raise ValueError("损益已结转，禁止重复或追溯调整")
    if any(r["number"] == number for r in history.get(month, [])):
        raise ValueError("本月调整凭证号已占用")
    store._kinds(lines)
    entry = {"day": as_of, "number": number, "source": source, "lines": lines}
    return {
        "action": action,
        "as_of": as_of,
        "origin": origin,
        "reason": config.get("reason"),
        "entries": [entry],
    }
