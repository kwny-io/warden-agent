"""企业内部三表展示。输入为经授权取得的 statements 结果，金额单位为分。

rows 每行指定 name 和同类别 accounts。cash_rows 按 activity、direction 和
非现金对方科目 accounts 细分。compare 可传入同账套更早期间的完整三表。
"""

import re
from collections import Counter, defaultdict
from typing import Any

from warden_agent.finance import journal_store as store
from warden_agent.finance.statements import statements as build_statements

type Row = dict[str, Any]
type CashKey = tuple[str, str, str]
_ACTIVITIES = ("经营", "投资", "筹资")
_PL = ("收入", "费用")
_SIDES = ("流入", "流出")


def _verified(report: Row) -> tuple[Row, set[str]]:
    """按原分录重算三表，防止仅修改通过标志、科目金额或索引。"""
    if not isinstance(report, dict) or report["汇总"]["全部通过"] is not True:
        raise ValueError("三表尚有待复核项或勾稽未通过，禁止出表")
    if "台账核对" in report and report["台账核对"]["核对状态"] not in ("一致", "无已启用台账"):
        raise ValueError("台账核对未通过")
    info, trace, flow = report["汇总"], report["凭证追溯"], report["现金流量表"]
    book = info["账套"]
    store._text(book, "账套")
    history: dict[str, list[Row]] = defaultdict(list)
    transfers: set[str] = set()
    for key, voucher in trace.items():
        day, number, lines = voucher["日期"], voucher["凭证号"], voucher["分录"]
        store._date(day)
        month = day[:7]
        if key != f"{month}/{number}":
            raise ValueError("凭证追溯索引与日期、凭证号不符")
        entry: Row = {
            "id": voucher["voucher_id"],
            "book": book,
            "day": day,
            "number": number,
            "lines": lines,
        }
        digest = voucher["凭证摘要"]
        if digest is not None:
            if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
                raise ValueError("凭证摘要格式不正确")
            # 三表不公开来源。只对系统生成的月结凭证核对其固定来源，
            # 普通凭证的真实性由上游 verified_history 核验。
            source = f"adjust:period:{month}"
            if store._hash([book, day, number, lines, source]) == digest:
                entry.update(source=source, digest=digest)
                transfers.add(key)
        history[month].append(entry)
    labels = {r["凭证"]: r["分类"] for r in flow["明细"] if r["分类"] != "内部互转"}
    actual = build_statements(
        history,
        info["起始月份"],
        info["截止月份"],
        cash_accounts=flow["现金科目"],
        classifications=labels,
    )
    if report.keys() - actual.keys() - {"台账核对"}:
        raise ValueError("三表包含未知字段")
    for key, voucher in actual["凭证追溯"].items():
        voucher["凭证摘要"] = trace[key]["凭证摘要"]
    for field, value in actual.items():
        # Python 的等号会把 True、1、1.0 视为相同，另核对 JSON 数值类型。
        if value != report[field] or store._json(value) != store._json(report[field]):
            raise ValueError(f"{field}与凭证重算结果不一致")
    return actual, transfers


def _template(config: Row, chart: dict[str, str], cash: set[str]) -> dict[CashKey, str]:
    if not isinstance(config, dict) or config.keys() - {"rows", "cash_rows", "compare"}:
        raise ValueError("模板仅支持 rows、cash_rows 和可选 compare")
    names: set[str] = set()
    assigned: set[str] = set()
    mapping: dict[CashKey, str] = {}
    for field in ("rows", "cash_rows"):
        if not isinstance(config.get(field), list):
            raise ValueError(f"{field} 必须是行列表")
        fields = {"name", "accounts"}
        if field == "cash_rows":
            fields.update(("activity", "direction"))
        for row in config[field]:
            if not isinstance(row, dict) or row.keys() != fields:
                raise ValueError(f"{field} 行字段不完整或含多余字段")
            name, accounts = row["name"], row["accounts"]
            store._text(name, "行名")
            if name in names:
                raise ValueError(f"模板行名重复：{name}")
            names.add(name)
            if not isinstance(accounts, list) or not accounts:
                raise ValueError("每行须指定非空科目列表")
            for account in accounts:
                store._text(account, "科目")
                if account not in chart:
                    raise ValueError(f"模板引用未知科目：{account}")
                if field == "rows":
                    if account in assigned:
                        raise ValueError(f"科目重复映射：{account}")
                    if chart[account] != chart[accounts[0]]:
                        raise ValueError("同一报表行不能跨科目类别")
                    assigned.add(account)
                else:
                    activity, side = row["activity"], row["direction"]
                    if activity not in _ACTIVITIES or side not in _SIDES or account in cash:
                        raise ValueError("现金细分须指定活动、流入或流出和非现金对方科目")
                    key = (activity, side, account)
                    if key in mapping:
                        raise ValueError(f"现金细分重复映射：{account}")
                    mapping[key] = name
    missing = chart.keys() - assigned
    if missing:
        raise ValueError(f"科目未映射：{min(missing)}")
    return mapping


def _accounts(report: Row) -> dict[str, Row]:
    return {a["科目"]: a for k in ("资产负债表", "利润表") for a in report[k]["明细"]}


def _groups(config: Row, chart: dict[str, str], report: Row) -> tuple[list[Row], list[Row]]:
    index = _accounts(report)
    balance: list[Row] = []
    profit: list[Row] = []
    for spec in config["rows"]:
        accounts = sorted(spec["accounts"])
        kind = chart[accounts[0]]
        members = [index[n] for n in accounts if n in index]
        row: Row = {"行名": spec["name"], "类别": kind, "科目": accounts}
        for field in ("期初", "借方", "贷方", "期末", "本期金额", "结转净额"):
            if kind in _PL or field not in ("本期金额", "结转净额"):
                row[field] = sum(a[field] for a in members)
        for field in ("期初凭证", "本期凭证"):
            row[field] = sorted({key for a in members for key in a[field]})
        row["本期"] = row["本期金额"] if kind in _PL else row["期末"]
        (profit if kind in _PL else balance).append(row)
    return balance, profit


def _split(config: Row, mapping: dict[CashKey, str], report: Row) -> list[Row]:
    flow = report["现金流量表"]
    cash = set(flow["现金科目"])
    rows: dict[str, Row] = {
        r["name"]: {
            "行名": r["name"],
            "活动": r["activity"],
            "方向": r["direction"],
            "对方科目": sorted(r["accounts"]),
            "本期": 0,
            "本期凭证": [],
            "拆分": [],
        }
        for r in config["cash_rows"]
    }
    for item in flow["明细"]:
        if item["分类"] == "内部互转":
            continue
        key, activity = item["凭证"], item["分类"]
        side, column = ("流入", "credit") if item["流入"] else ("流出", "debit")
        portions: Counter[str] = Counter()
        for line in report["凭证追溯"][key]["分录"]:
            account = line["account"]
            if account in cash or not line[column]:
                continue
            name = mapping.get((activity, side, account))
            if name is None:
                raise ValueError(f"现金对方科目未映射：{key} {activity}{side} {account}")
            portions[name] += line[column]
        # 非现金两侧同时有发生额时，不能按对方科目总额猜测每行实收实付。
        if portions.total() != item[side]:
            if len(portions) != 1:
                raise ValueError(f"多行现金收付无法唯一拆分，请先拆分凭证：{key}")
            portions[next(iter(portions))] = item[side]
        for name, amount in portions.items():
            row = rows[name]
            row["本期"] += amount
            row["本期凭证"].append(key)
            row["拆分"].append({"凭证": key, "金额": amount})
    return list(rows.values())


def _bridge(report: Row, transfers: set[str]) -> Row:
    """逐凭证解释利润与经营现金的差额，不猜测未提供的业务标签。"""
    cash = report["现金流量表"]
    operating = {r["凭证"]: r["净额"] for r in cash["明细"] if r["分类"] == "经营"}
    details = []
    for key, item in report["凭证追溯"].items():
        if key[:7] < report["汇总"]["起始月份"] or key in transfers:
            continue
        profit = sum(line["credit"] - line["debit"] for line in item["分录"] if line["kind"] in _PL)
        net = operating.get(key, 0)
        if profit != net:
            details.append(
                {"凭证": key, "损益影响": profit, "经营净流量": net, "差额": net - profit}
            )
    return {
        "净利润": report["利润表"]["净利润"],
        "差异明细": details,
        "调整合计": sum(d["差额"] for d in details),
        "经营净流量": cash["经营"]["净额"],
        "内部互转": [
            {"凭证": r["凭证"], "金额": r["内部互转"]} for r in cash["明细"] if r["内部互转"]
        ],
    }


def _period(
    report: Row,
    transfers: set[str],
    config: Row,
    chart: dict[str, str],
    mapping: dict[CashKey, str],
    label: str,
) -> Row:
    balance, profit = _groups(config, chart, report)
    flows = _split(config, mapping, report)
    bridge = _bridge(report, transfers)
    cash = report["现金流量表"]
    checks: list[Row] = [{"期间": label, **r} for r in report["勾稽"]]

    def check(name: str, total: int, expected: int) -> None:
        if total != expected:
            raise ValueError(f"{label}{name}勾稽失败")
        checks.append(
            {"期间": label, "项目": name, "左值": total, "右值": expected, "差额": 0, "通过": True}
        )

    for side in ("期初", "期末"):
        for kind, field in (
            ("资产", "资产科目合计"),
            ("成本", "未结转成本"),
            ("负债", "负债合计"),
            ("权益", "权益科目合计"),
        ):
            check(
                side + field,
                sum(r[side] for r in balance if r["类别"] == kind),
                report["资产负债表"][side][field],
            )
    for kind in _PL:
        check(kind, sum(r["本期"] for r in profit if r["类别"] == kind), report["利润表"][kind])
    for group in _ACTIVITIES:
        for side in _SIDES:
            check(
                group + side,
                sum(r["本期"] for r in flows if r["活动"] == group and r["方向"] == side),
                cash[group][side],
            )
    check("净利润调节至经营净流量", bridge["净利润"] + bridge["调整合计"], bridge["经营净流量"])
    return {
        "资产负债表": {**report["资产负债表"], "明细": balance},
        "利润表": {**report["利润表"], "明细": profit},
        "现金流量表": {**cash, "明细": flows},
        "补充资料": bridge,
        "勾稽": checks,
    }


def render_layout(statements: Row, config: Row) -> Row:
    """生成内部管理报表。比较列取较早期间期末余额或期间发生额。"""
    try:
        source, transfers = _verified(statements)
        chart = {k: a["类别"] for k, a in _accounts(source).items()}
        cash = source["现金流量表"]["现金科目"]
        mapping = _template(config, chart, set(cash))
        result = _period(source, transfers, config, chart, mapping, "本期")
        info, trace = source["汇总"], source["凭证追溯"]
        result["汇总"] = info
        result["凭证追溯"] = trace
        result["口径"] = (
            "仅供内部管理，未经审定，不得作为法定报表。资产负债表本期列为期末余额，"
            "利润及现金流量为期间发生额，增减为本期减比较期。现金按凭证活动和对方科目列示。"
        )
        if "compare" in config:
            prior, closes = _verified(config["compare"])
            old = prior["汇总"]
            if (
                old["账套"] != info["账套"]
                or old["截止月份"] >= info["起始月份"]
                or cash != prior["现金流量表"]["现金科目"]
            ):
                raise ValueError("比较期须同账套、同现金范围且早于本期")
            prefix = {k: v for k, v in trace.items() if k[:7] <= old["截止月份"]}
            if prefix != prior["凭证追溯"]:
                raise ValueError("比较期与本期凭证历史不一致")
            before = _period(prior, closes, config, chart, mapping, "比较期")
            info["比较期"] = old
            result["勾稽"].extend(before["勾稽"])
            result["补充资料"]["比较期"] = before["补充资料"]
            for table in ("资产负债表", "利润表", "现金流量表"):
                previous = before[table].pop("明细")
                result[table]["比较期"] = before[table]
                for row, other in zip(result[table]["明细"], previous, strict=True):
                    row["比较期"] = other["本期"]
                    row["增减"] = row["本期"] - row["比较期"]
                    row["比较期凭证"] = other["本期凭证"]
                    if "期初凭证" in other:
                        row["比较期初凭证"] = other["期初凭证"]
                    if "拆分" in other:
                        row["比较期拆分"] = other["拆分"]
        return result
    except (KeyError, TypeError, AttributeError, IndexError, RecursionError) as exc:
        raise ValueError("三表或模板字段缺失、类型不正确") from exc
