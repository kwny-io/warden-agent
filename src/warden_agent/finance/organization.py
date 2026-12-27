"""F801 组织档案校验和单一期间汇率的合并试算。无数据库访问、授权或入账。

组织资料按账套整体分版，部门用 parent 构成森林。任职和薪资日期含首尾日，
省略 end 表示未指定结束日。合并按自然月闭区间，期初包括更早的全部凭证。
汇率是集团币种分对原币分的整数比。内部往来只抵消明确指定的期末专用科目，
不会从科目名称推断交易关系，也不自动生成内部损益或权益抵消。
"""

import re
from collections import Counter
from fractions import Fraction
from typing import Any

from warden_agent.finance.general_ledger import general_ledger
from warden_agent.finance.journal_store import _date, _hash, _text
from warden_agent.finance.tables import rounded
from warden_agent.finance.verified_history import History

type Row = dict[str, Any]
type Ref = tuple[str, str]
_ORG = "departments positions people salaries"
_MOVES = ("opening_fen", "debit_fen", "credit_fen")


def _fields(row: Row, required: str, optional: str = "") -> None:
    keys = set(required.split())
    if not isinstance(row, dict) or not keys <= row.keys() <= keys.union(optional.split()):
        raise ValueError("配置字段不完整或含未知字段")


def _amount(value: Any, label: str, minimum: int = 1) -> int:
    if type(value) is not int or not minimum <= value < 2**63:
        raise ValueError(f"{label}须为不小于 {minimum} 的 64 位整数")
    return value


def _currency(code: str) -> None:
    if not isinstance(code, str) or not re.fullmatch("[A-Z]{3}", code):
        raise ValueError("币种须为三位大写字母代码")


def _index(rows: list[Row], required: str, optional: str = "") -> dict[str, Row]:
    if not isinstance(rows, list):
        raise ValueError("档案或抵消明细须为列表")
    result: dict[str, Row] = {}
    for row in rows:
        _fields(row, "id " + required, optional)
        _text(row["id"], "编号")
        if row["id"] in result:
            raise ValueError("同类档案或抵消编号重复")
        if "name" in row:
            _text(row["name"], "名称")
        result[row["id"]] = row
    return dict(sorted(result.items()))


def _period(row: Row) -> tuple[str, str]:
    _date(row["start"])
    end = row.get("end")
    if end is not None:
        _date(end)
        if end < row["start"]:
            raise ValueError("任职或薪资结束日早于开始日")
    return row["start"], end or "9999-12-31"


def _tree(departments: dict[str, Row]) -> None:
    if not departments:
        raise ValueError("至少需要一个部门")
    done: set[str] = set()
    for key in departments:
        path: set[str] = set()
        current: str | None = key
        while current is not None:
            _text(current, "上级部门")
            if current in done:
                break
            if current not in departments:
                raise ValueError("上级部门不存在")
            if current in path:
                raise ValueError("部门层级存在循环")
            path.add(current)
            current = departments[current].get("parent")
        done.update(path)


def validate_org(config: dict[str, Any], book: str) -> dict[str, Any]:
    """验证单个快照，仅返回组织摘要。外层负责核对上版、授权及保管原件。"""
    _text(book, "账套")
    _fields(config, "book version name currency " + _ORG, "start end")
    if config["book"] != book:
        raise ValueError("组织档案与请求账套不一致")
    _text(config["name"], "企业名称")
    _amount(config["version"], "版本")
    _currency(config["currency"])
    if "start" in config or "end" in config:
        _date(config.get("start", ""), monthly=True)
        _date(config.get("end", ""), monthly=True)
        if config["start"] > config["end"]:
            raise ValueError("会计期间起止顺序错误")
    departments = _index(config["departments"], "name", "parent")
    positions = _index(config["positions"], "name department")
    people = _index(config["people"], "name position start", "end department")
    salaries = _index(config["salaries"], "person start base_fen", "end")
    _tree(departments)
    for position in positions.values():
        _text(position["department"], "所属部门")
        if position["department"] not in departments:
            raise ValueError("岗位所属部门不存在")
    employment: dict[str, tuple[str, str]] = {}
    for key, person in people.items():
        _text(person["position"], "任职岗位")
        job = positions.get(person["position"])
        if not job or person.get("department", job["department"]) != job["department"]:
            raise ValueError("人员岗位不存在或所属部门不符")
        employment[key] = _period(person)
    ranges: list[tuple[str, str, str]] = []
    for salary in salaries.values():
        _text(salary["person"], "薪资所属人员")
        _amount(salary["base_fen"], "基本工资分", 0)
        start, end = _period(salary)
        dates = employment.get(salary["person"])
        if not dates or start < dates[0] or end > dates[1]:
            raise ValueError("薪资所属人员不存在或生效期超出任职区间")
        ranges.append((salary["person"], start, end))
    last: dict[str, str] = {}
    for worker, start, end in sorted(ranges):
        if start <= last.get(worker, ""):
            raise ValueError("同一人员薪资档案生效区间重叠")
        last[worker] = end
    public: Row = {
        k: config[k] for k in ("book", "version", "name", "currency", "start", "end") if k in config
    }
    ordered = {k: sorted(config[k], key=lambda r: r["id"]) for k in _ORG.split()}
    return {
        **public,
        "summary": {k: len(rows) for k, rows in ordered.items()},
        "digest": _hash({**public, **ordered}),
    }


def _column(rows: list[Row], field: str, rate: Fraction) -> list[int]:
    # 同一账套各列先向下取整，再按最大余数补至整列四舍五入的目标金额。
    # 总账按原科目名排序，同余数时按此顺序分配，借贷两边独立守恒。
    n, d = rate.numerator, rate.denominator
    values = [row[field] * n for row in rows]
    amounts = [v // d for v in values]
    extra = rounded(sum(values), d) - sum(amounts)
    if extra:
        for i in sorted(range(len(values)), key=lambda i: -(values[i] % d))[:extra]:
            amounts[i] += 1
    return amounts


def _convert(rows: list[Row], rate: Fraction, mapping: dict[str, str]) -> list[Row]:
    if not isinstance(mapping, dict):
        raise ValueError("科目映射必须是对象")
    for source, target in mapping.items():
        _text(source, "原科目")
        _text(target, "合并科目")
    if mapping.keys() - {r["科目"] for r in rows}:
        raise ValueError("科目映射引用了截至期末不存在的原科目")
    opening_dr, opening_cr, debit, credit = (
        _column(rows, field, rate) for field in ("期初借方", "期初贷方", "借方发生", "贷方发生")
    )
    result: list[Row] = []
    for i, row in enumerate(rows):
        name = row["科目"]
        opening = opening_dr[i] - opening_cr[i]
        result.append(
            {
                "local_account": name,
                "account": mapping.get(name, name),
                "kind": row["类别"],
                "local_opening_fen": row["期初余额"],
                "local_debit_fen": row["借方发生"],
                "local_credit_fen": row["贷方发生"],
                "local_closing_fen": row["期末余额"],
                "opening_fen": opening,
                "debit_fen": debit[i],
                "credit_fen": credit[i],
                "closing_fen": opening + debit[i] - credit[i],
            }
        )
    return result


def _eliminate(rows: list[Row], local: dict[Ref, Row], group: dict[str, Row]) -> list[Row]:
    items = _index(rows, "receivable payable amount_fen")
    used: Counter[Ref] = Counter()
    pairs: set[tuple[Ref, Ref]] = set()
    result: list[Row] = []
    for code, row in items.items():
        amount = _amount(row["amount_fen"], "抵消金额分")
        refs: list[Ref] = []
        item: Row = {"id": code, "amount_fen": amount}
        for side, kind, sign in (("receivable", "资产", 1), ("payable", "负债", -1)):
            part = row[side]
            _fields(part, "book account")
            _text(part["book"], "抵消账套")
            _text(part["account"], "抵消原科目")
            key = (part["book"], part["account"])
            account = local.get(key)
            if not account or account["kind"] != kind or sign * account["closing_fen"] <= 0:
                raise ValueError("内部往来账套、原科目、类别或期末余额方向不符")
            used[key] += sign * amount
            refs.append(key)
            item[side] = {"book": key[0], "account": key[1], "group_account": account["account"]}
        left, right = refs
        if left[0] == right[0] or (left, right) in pairs:
            raise ValueError("禁止账套内部自抵或重复指定同一往来科目对")
        pairs.add((left, right))
        result.append(item)
    for ref, applied in used.items():
        source = local[ref]
        if source["closing_fen"] != applied:
            raise ValueError("抵消清单合计与指定内部往来科目折算后期末余额不符")
        dest = group[source["account"]]
        dest["elimination_debit_fen"] += max(-applied, 0)
        dest["elimination_credit_fen"] += max(applied, 0)
    return result


def _trial(rows: list[Row]) -> Row:
    trial: Row = {}
    for prefix in ("opening", "closing"):
        balances = [r[prefix + "_fen"] for r in rows]
        trial[prefix + "_debit_fen"] = sum(max(0, x) for x in balances)
        trial[prefix + "_credit_fen"] = sum(max(0, -x) for x in balances)
    for prefix in ("", "elimination_"):
        for side in ("debit_fen", "credit_fen"):
            trial[prefix + side] = sum(r.get(prefix + side, 0) for r in rows)
    if any(
        trial[p + "debit_fen"] != trial[p + "credit_fen"]
        for p in ("opening_", "", "elimination_", "closing_")
    ):
        raise ValueError("合并试算不平，暂停出表")
    return {**trial, "balanced": True}


def consolidate(
    histories: dict[str, History], start: str, end: str, config: dict[str, Any]
) -> dict[str, Any]:
    """按账套原科目折算，再按映射合并。期初、发生额、期末抵消分列，余额借正贷负。"""
    _date(start, monthly=True)
    _date(end, monthly=True)
    if start > end:
        raise ValueError("起始月份不能晚于截止月份")
    _fields(config, "currency books", "eliminations")
    currency = config["currency"]
    _currency(currency)
    specs = config["books"]
    if (
        not isinstance(specs, dict)
        or not specs
        or not isinstance(histories, dict)
        or histories.keys() != specs.keys()
    ):
        raise ValueError("合并账套清单须非空且与已核验历史一一对应")
    for book in specs:
        _text(book, "合并账套")
    rates = {currency: Fraction(1)}
    local: dict[Ref, Row] = {}
    group: dict[str, Row] = {}
    books: list[Row] = []
    for book in sorted(specs):
        spec = specs[book]
        _fields(spec, "currency rate_num rate_den", "accounts")
        code = spec["currency"]
        _currency(code)
        rate = Fraction(
            _amount(spec["rate_num"], "汇率分子"), _amount(spec["rate_den"], "汇率分母")
        )
        if rates.setdefault(code, rate) != rate:
            raise ValueError("同一币种汇率必须一致，集团本币折算率必须为一")
        ledger = general_ledger(histories[book], start, end)
        if ledger["账套"] not in (book, None):
            raise ValueError("凭证所属账套与合并映射不一致")
        rows = _convert(ledger["总账"], rate, spec.get("accounts", {}))
        books.append(
            {
                "book": book,
                "currency": code,
                "rate_num": rate.numerator,
                "rate_den": rate.denominator,
                "voucher_count": ledger["凭证数"],
                "accounts": rows,
                "trial": _trial(rows),
            }
        )
        for row in rows:
            local[book, row["local_account"]] = row
            name = row["account"]
            if name not in group:
                group[name] = {
                    "account": name,
                    "kind": row["kind"],
                    **dict.fromkeys(_MOVES, 0),
                    "elimination_debit_fen": 0,
                    "elimination_credit_fen": 0,
                }
            total = group[name]
            if total["kind"] != row["kind"]:
                raise ValueError("同一合并科目的类别不一致")
            for field in _MOVES:
                total[field] += row[field]
    eliminations = _eliminate(config.get("eliminations", []), local, group)
    accounts = [group[name] for name in sorted(group)]
    closing: Counter[str] = Counter()
    income = expense = 0
    for row in accounts:
        net = row["debit_fen"] - row["credit_fen"]
        row["before_elimination_fen"] = row["opening_fen"] + net
        row["closing_fen"] = (
            row["before_elimination_fen"]
            + row["elimination_debit_fen"]
            - row["elimination_credit_fen"]
        )
        closing[row["kind"]] += row["closing_fen"]
        if row["kind"] == "收入":
            income -= net
        elif row["kind"] == "费用":
            expense += net
    trial = _trial(accounts)
    unclosed = -closing["收入"] - closing["费用"]
    return {
        "currency": currency,
        "start": start,
        "end": end,
        "books": books,
        "accounts": accounts,
        "eliminations": eliminations,
        "trial": trial,
        "summary": {
            "book_count": len(books),
            "voucher_count": sum(b["voucher_count"] for b in books),
            "eliminated_fen": trial["elimination_debit_fen"],
            "assets_fen": closing["资产"] + closing["成本"],
            "unclosed_cost_fen": closing["成本"],
            "liabilities_fen": -closing["负债"],
            "equity_fen": -closing["权益"] + unclosed,
            "unclosed_profit_fen": unclosed,
            "income_fen": income,
            "expense_fen": expense,
            "profit_fen": income - expense,
        },
    }
