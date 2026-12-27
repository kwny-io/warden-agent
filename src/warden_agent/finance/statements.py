"""从已核验的单账套全量凭证生成三张内部试算表。金额均为整数分。"""

from collections import Counter, defaultdict
from typing import Any

from warden_agent.finance import journal_store as store
from warden_agent.finance.insights import _months

type Row = dict[str, Any]
type History = dict[str, list[Row]]
_ACTIVITIES = ("经营", "投资", "筹资")
_PENDING = "未分类"
_PL = ("收入", "费用")


def _options(cash_accounts: list[str], classifications: dict[str, str] | None) -> set[str]:
    if not isinstance(cash_accounts, list) or not cash_accounts:
        raise ValueError("至少指定一个现金或银行资产科目")
    for name in cash_accounts:
        store._text(name, "现金科目")
    if len(set(cash_accounts)) != len(cash_accounts):
        raise ValueError("现金科目不能重复")
    if classifications is not None:
        if not isinstance(classifications, dict):
            raise ValueError("现金分类须为月份和凭证号到活动类别的映射")
        for key, kind in classifications.items():
            store._text(key, "分类索引")
            month, _, number = key.partition("/")
            store._date(month, monthly=True)
            store._text(number, "分类凭证号")
            if kind not in _ACTIVITIES:
                raise ValueError("活动类别只能为经营、投资或筹资")
    return set(cash_accounts)


def _position(amounts: Counter[str], prior: int) -> Row:
    # 成本借余在资产侧单列，只有通过分录转入费用后才影响利润。
    profit = amounts["收入"] - amounts["费用"]
    equity = amounts["权益"] + profit
    return {
        "资产科目合计": amounts["资产"],
        "未结转成本": amounts["成本"],
        "资产合计": amounts["资产"] + amounts["成本"],
        "负债合计": amounts["负债"],
        "权益科目合计": amounts["权益"],
        "以前年度损益": prior,
        "本年损益": profit - prior,
        "未结转损益": profit,
        "权益合计": equity,
        "负债和权益合计": amounts["负债"] + equity,
    }


def _flow(
    key: str, lines: list[Row], cash: set[str], labels: dict[str, str], issues: list[Row]
) -> Row | None:
    debit = sum(r["debit"] for r in lines if r["account"] in cash)
    credit = sum(r["credit"] for r in lines if r["account"] in cash)
    if not (debit or credit):
        return None
    # 现金借方只能来自非现金贷方或内部划转。若两侧都有非现金分录，
    # 单凭总额不能知道实际配对，保留双向未决部分并只计可确定的收支。
    outside = sum(r["credit"] for r in lines if r["account"] not in cash)
    lower = max(0, debit - outside)
    upper = min(debit, credit)
    uncertain = upper - lower
    category = labels.get(key, _PENDING) if debit != credit or uncertain else "内部互转"
    if category == _PENDING:
        issues.append({"凭证": key, "问题": "缺少现金活动分类"})
    if uncertain:
        issues.append({"凭证": key, "问题": "现金及非现金双向混合，须拆分凭证确认收付总额"})
    return {
        "凭证": key,
        "分类": category,
        "现金借方": debit,
        "现金贷方": credit,
        "内部互转": lower,
        "待拆分双向金额": uncertain,
        "流入": debit - upper,
        "流出": credit - upper,
        "净额": debit - credit,
    }


def _cash_report(flows: list[Row], opening: int, closing: int, cash: set[str]) -> Row:
    report: Row = {
        "现金科目": sorted(cash),
        "期初现金": opening,
        "期末现金": closing,
        "内部互转": sum(r["内部互转"] for r in flows),
        "现金净增加额": sum(r["净额"] for r in flows),
        "明细": flows,
    }
    for name in (*_ACTIVITIES, _PENDING):
        rows = [r for r in flows if r["分类"] == name]
        report[name] = {
            **{k: sum(r[k] for r in rows) for k in ("流入", "流出", "净额", "待拆分双向金额")},
            "凭证": [r["凭证"] for r in rows],
        }
    for field in ("流入", "流出", "待拆分双向金额"):
        report[field] = sum(report[k][field] for k in (*_ACTIVITIES, _PENDING))
    return report


def statements(
    history: History,
    start: str,
    end: str,
    *,
    cash_accounts: list[str],
    classifications: dict[str, str] | None = None,
) -> Row:
    """以首月之前的全部已入账分录为期初，外部期初须先入账。"""
    store._date(start, monthly=True)
    store._date(end, monthly=True)
    if start > end:
        raise ValueError("起始月份不得晚于截止月份")
    cash = _options(cash_accounts, classifications)
    labels = classifications or {}
    trace: dict[str, Row] = {}
    issues: list[Row] = []
    kinds: dict[str, str] = {}
    books: set[str] = set()
    ids: set[int] = set()
    accounts: dict[str, Row] = {}
    flows: list[Row] = []
    opening: Counter[str] = Counter()
    closing: Counter[str] = Counter()
    annual: dict[str, Counter[str]] = defaultdict(Counter)
    previous = prior = count = 0
    transfers: Counter[str] = Counter()
    transferred_profit = 0
    cash_open = cash_close = 0
    for month in _months(history, end):
        current = month >= start
        for row in sorted(history[month], key=lambda v: (v["day"], v["id"])):
            store._text(row.get("number", ""), "凭证号")
            store._text(row.get("book", ""), "账套")
            books.add(row["book"])
            key = f"{month}/{row['number']}"
            if row["id"] in ids or key in trace:
                raise ValueError("原凭证编号或同月凭证号重复")
            ids.add(row["id"])
            lines = row["lines"]
            if "digest" in row or "source" in row:
                store._text(row.get("source", ""), "凭证来源")
                expected = store._hash(
                    [row["book"], row["day"], row["number"], lines, row["source"]]
                )
                if row.get("digest") != expected:
                    raise ValueError("原凭证摘要与内容不一致")
            trace[key] = {
                "voucher_id": row["id"],
                "日期": row["day"],
                "凭证号": row["number"],
                "凭证摘要": row.get("digest"),
                "分录": [line.copy() for line in lines],
            }
            if current:
                count += 1
                flow = _flow(key, lines, cash, labels, issues)
                if flow:
                    flows.append(flow)
            for line in lines:
                name, kind = line["account"], line["kind"]
                if kinds.setdefault(name, kind) != kind:
                    raise ValueError("跨凭证科目类别不一致")
                if name in cash and kind != "资产":
                    raise ValueError("现金科目须为资产类")
                if name not in accounts:
                    accounts[name] = {
                        "科目": name,
                        "类别": kind,
                        "期初": 0,
                        "借方": 0,
                        "贷方": 0,
                        "期末": 0,
                        "期初凭证": [],
                        "本期凭证": [],
                    }
                account = accounts[name]
                refs = account["本期凭证" if current else "期初凭证"]
                if not refs or refs[-1] != key:
                    refs.append(key)
                net = line["debit"] - line["credit"]
                signed = -net if kind in ("负债", "权益", "收入") else net
                closing[kind] += signed
                account["期末"] += signed
                if name in cash:
                    cash_close += net
                    if not current:
                        cash_open += net
                if current:
                    account["借方"] += line["debit"]
                    account["贷方"] += line["credit"]
                    if kind in _PL and row.get("source", "").startswith("adjust:period:"):
                        transfers[name] += signed
                        transferred_profit += net
                    else:
                        annual[month[:4]][kind] += signed
                else:
                    account["期初"] += signed
                    opening[kind] += signed
                if kind in _PL:
                    if month[:4] < start[:4]:
                        previous -= net
                    if month[:4] < end[:4]:
                        prior -= net
    for key in labels:
        if start <= key[:7] <= end and key not in trace:
            raise ValueError("本期现金分类引用了不存在的凭证")
    if not trace:
        issues.append({"问题": "截止月前及当月无凭证，无法确认余额"})
    for missing in sorted(cash - kinds.keys()):
        issues.append({"科目": missing, "问题": "截至期末无此现金科目，请核对科目范围"})
    before, after = _position(opening, previous), _position(closing, prior)
    checks: list[Row] = []

    def check(name: str, left: int, right: int) -> None:
        checks.append(
            {"项目": name, "左值": left, "右值": right, "差额": left - right, "通过": left == right}
        )

    balance: list[Row] = []
    profits: list[Row] = []
    for name, a in sorted(accounts.items()):
        movement = a["借方"] - a["贷方"]
        if kinds[name] in ("负债", "权益", "收入"):
            movement = -movement
        check(f"科目期初加本期变动等于期末/{name}", a["期初"] + movement, a["期末"])
        if kinds[name] in _PL:
            profits.append(
                {**a, "本期金额": movement - transfers[name], "结转净额": transfers[name]}
            )
        else:
            balance.append(a)
    income = sum(v["收入"] for v in annual.values())
    expense = sum(v["费用"] for v in annual.values())
    profit: Row = {
        "收入": income,
        "费用": expense,
        "净利润": income - expense,
        "明细": profits,
        "分年": [
            {"年度": year, "收入": v["收入"], "费用": v["费用"], "净利润": v["收入"] - v["费用"]}
            for year, v in sorted(annual.items())
        ],
    }
    flow_report = _cash_report(flows, cash_open, cash_close, cash)
    for period, pos in (("期初", before), ("期末", after)):
        check(period + "资产等于负债和权益", pos["资产合计"], pos["负债和权益合计"])
        for kind, field in (
            ("资产", "资产科目合计"),
            ("成本", "未结转成本"),
            ("负债", "负债合计"),
            ("权益", "权益科目合计"),
        ):
            subtotal = sum(a[period] for a in balance if a["类别"] == kind)
            check(period + kind + "与科目明细", pos[field], subtotal)
    check(
        "本期借贷发生额",
        sum(v["借方"] for v in accounts.values()),
        sum(v["贷方"] for v in accounts.values()),
    )
    for kind in _PL:
        check(
            kind + "与科目明细",
            profit[kind],
            sum(a["本期金额"] for a in profits if a["类别"] == kind),
        )
    check(
        "未结转损益变动与本期净利润",
        after["未结转损益"] - before["未结转损益"] + transferred_profit,
        income - expense,
    )
    check("现金净额与资产科目变动", flow_report["现金净增加额"], cash_close - cash_open)
    for name in (*_ACTIVITIES, _PENDING):
        group = flow_report[name]
        check(name + "收支净额", group["流入"] - group["流出"], group["净额"])
    for side, direction in (("借方", "流入"), ("贷方", "流出")):
        gross = sum(accounts[n][side] for n in cash if n in accounts)
        check(
            "现金" + side + "与直接法明细",
            gross,
            flow_report[direction] + flow_report["内部互转"] + flow_report["待拆分双向金额"],
        )
    check(
        "已分类现金净额与现金变动",
        sum(flow_report[k]["净额"] for k in _ACTIVITIES),
        cash_close - cash_open,
    )
    check("未分类收付合计应为零", flow_report[_PENDING]["流入"] + flow_report[_PENDING]["流出"], 0)
    check("待拆分双向金额应为零", flow_report["待拆分双向金额"], 0)
    check("未分类现金凭证数应为零", len(flow_report[_PENDING]["凭证"]), 0)
    return {
        "汇总": {
            "账套": next(iter(books), ""),
            "起始月份": start,
            "截止月份": end,
            "本期凭证数": count,
            "金额单位": "分",
            "待复核数": len(issues),
            "全部通过": not issues and all(c["通过"] for c in checks),
        },
        "资产负债表": {"期初": before, "期末": after, "明细": balance},
        "利润表": profit,
        "现金流量表": flow_report,
        "勾稽": checks,
        "待复核": issues,
        "凭证追溯": trace,
        "口径": "仅含本库已入账凭证，期初为起始月之前累计。成本余额单列于资产侧。"
        "以前年度损益和本年损益均为未结转净额。现金按指定科目直接法列示，"
        "流入流出仅列确定金额，待拆分双向金额为每个方向可能另有的收付上限。",
    }
