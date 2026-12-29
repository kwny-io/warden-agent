"""F1001、F1002。已认证账套的只读驾驶舱和凭证台账，金额均为整数分。"""

import re
from collections.abc import Iterator
from itertools import islice
from typing import Any

from warden_agent.finance.books_service import _classify
from warden_agent.finance.journal_controls import authorize_journal
from warden_agent.finance.journal_store import _date, closed_through
from warden_agent.finance.records import ordinal
from warden_agent.finance.statements import statements
from warden_agent.finance.subledger import reconcile
from warden_agent.finance.verified_history import History, verified_history
from warden_agent.finance.workflow import Payroll

type Data = dict[str, Any]
_PAGE_SIZE = 25
_CASH = "银行存款"
_SOURCES = {
    "manual": "手工凭证",
    "erp": "业务系统导入",
    "opening": "期初建账",
    "payroll": "工资核算",
    "trade": "往来核算",
    "asset": "固定资产",
    "cost": "成本核算",
    "adjust": "调整凭证",
}
_ADJUSTMENTS = {"period": "损益结转", "year": "年度结转", "reverse": "凭证冲销"}
_PRIVATE = re.compile(r"[0-9a-fA-F]{64}|\d{15,}[Xx]?|1[3-9]\d{9}")


def _display(text: str) -> str:
    # 凭证号及科目名是业务展示字段，避免将误填的常见长标识、手机号和邮箱直接显示。
    return "〔已隐藏〕" if "@" in text else _PRIVATE.sub("〔已隐藏〕", text)


def _snapshot(desk: Payroll, start: str, end: str) -> tuple[History, dict[int, Data], str]:
    authorize_journal(desk.role, "report")
    _date(start, monthly=True)
    _date(end, monthly=True)
    if start > end:
        raise ValueError("起始月份不能晚于截止月份")
    records: dict[int, Data] = {}
    db = desk.db
    # 外层通常已持有事务。独立查询时保证凭证、档案和结账状态来自同一读快照。
    own = not db.in_transaction
    if own:
        db.execute("BEGIN")
    try:
        history = verified_history(db, desk.book, cutoff=end, archives_out=records)
        return history, records, closed_through(db, desk.book) or ""
    finally:
        if own and db.in_transaction:
            db.execute("ROLLBACK")


def _newest(history: History, start: str) -> Iterator[Data]:
    # verified_history 已按月份、日期、凭证编号升序排列，不再复制全部凭证排序。
    for month in reversed(history):
        if month < start:
            break
        yield from reversed(history[month])


def _voucher(row: Data, through: str) -> Data:
    prefix, _, rest = row["source"].partition(":")
    label = _SOURCES.get(prefix, "其他凭证")
    if prefix == "adjust":
        label = _ADJUSTMENTS.get(rest.partition(":")[0], label)
    return {
        "id": row["id"],
        "day": row["day"],
        "number": _display(row["number"]),
        "source": label,
        "amount": sum(line["debit"] for line in row["lines"]),
        "status": "已结账" if row["day"][:7] <= through else "已入账",
    }


def _trend(period: History, start: str, end: str, flows: list[Data]) -> list[Data]:
    points: dict[str, Data] = {}
    for index in range(ordinal(start), ordinal(end) + 1):
        year, zero = divmod(index, 12)
        month = f"{year:04d}-{zero + 1:02d}"
        revenue = expense = 0
        for voucher in period.get(month, []):
            # 与三表一致。结转仅清空科目余额，冲销仍按发生月冲减损益。
            if voucher["source"].startswith("adjust:period:"):
                continue
            for line in voucher["lines"]:
                if line["kind"] == "收入":
                    revenue += line["credit"] - line["debit"]
                elif line["kind"] == "费用":
                    expense += line["debit"] - line["credit"]
        points[month] = {
            "month": month,
            "revenue": revenue,
            "expense": expense,
            "profit": revenue - expense,
            "inflow": 0,
            "outflow": 0,
        }
    for flow in flows:
        point = points[flow["凭证"][:7]]
        point["inflow"] += flow["流入"]
        point["outflow"] += flow["流出"]
    return list(points.values())


def _accounts(report: Data) -> list[Data]:
    # 三表明细按科目正常方向表示，台账余额统一还原为总账的借正贷负。
    rows = report["资产负债表"]["明细"] + report["利润表"]["明细"]
    return [
        {
            "name": _display(r["科目"]),
            "kind": r["类别"],
            "debit": r["借方"],
            "credit": r["贷方"],
            "balance": -r["期末"] if r["类别"] in ("负债", "权益", "收入") else r["期末"],
        }
        for r in sorted(rows, key=lambda r: r["科目"])
    ]


def overview(
    desk: Payroll, start: str, end: str, classifications: dict[str, str] | None = None
) -> Data:
    """按自然月闭区间汇总。资金范围遵循三表默认的银行存款，往来按总账余额列示。"""
    history, records, through = _snapshot(desk, start, end)
    period = {m: rows for m, rows in history.items() if m >= start}
    report = statements(
        history,
        start,
        end,
        cash_accounts=[_CASH],
        classifications=_classify(
            period, {"cash_accounts": [_CASH], "classifications": classifications or {}}
        ),
    )
    profit = report["利润表"]
    flow = report["现金流量表"]
    accounts = _accounts(report)
    balances = {r["name"]: r["balance"] for r in accounts}
    warnings = list(dict.fromkeys(item["问题"] for item in report["待复核"]))
    if history and not period:
        warnings.append("所选期间无凭证，期末余额沿用期初。")
    if any(not check["通过"] for check in report["勾稽"]):
        warnings.append("三表存在未通过的勾稽项目，请复核。")
    if reconcile(history, records, end, detail=False)["核对状态"] == "有差异":
        warnings.append("业务台账与总账存在差额，请核对。")
    return {
        "kpi": {
            "revenue": profit["收入"],
            "expense": profit["费用"],
            "profit": profit["净利润"],
            "cash": flow["期末现金"],
            "receivable": balances.get("应收账款", 0),
            "payable": -balances.get("应付账款", 0),
        },
        "trend": _trend(period, start, end, flow["明细"]),
        "recent": [_voucher(r, through) for r in islice(_newest(period, start), 8)],
        "accounts": accounts,
        "count": report["汇总"]["本期凭证数"],
        "closed_through": through,
        "warnings": warnings,
    }


def ledger_rows(desk: Payroll, start: str, end: str, query: str, page: int) -> Data:
    """按凭证号或任一科目名筛选整张凭证。每页 25 张，从第 1 页开始。"""
    if type(page) is not int or page < 1:
        raise ValueError("页码必须为正整数")
    if not isinstance(query, str) or not query.isprintable():
        raise ValueError("搜索词须为不含控制字符的文本")
    needle = query.strip().casefold()
    history, _, through = _snapshot(desk, start, end)
    offset = (page - 1) * _PAGE_SIZE
    rows: list[Data] = []
    total = 0
    for row in _newest(history, start):
        if (
            needle
            and needle not in _display(row["number"]).casefold()
            and not any(needle in _display(line["account"]).casefold() for line in row["lines"])
        ):
            continue
        if offset <= total < offset + _PAGE_SIZE:
            lines = [
                {
                    "account": _display(line["account"]),
                    "kind": line["kind"],
                    "debit": line["debit"],
                    "credit": line["credit"],
                }
                for line in row["lines"]
            ]
            rows.append({**_voucher(row, through), "lines": lines})
        total += 1
    return {"rows": rows, "page": page, "total": total}
