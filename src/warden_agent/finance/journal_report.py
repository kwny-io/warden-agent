"""已存凭证的月度发生额。累计只覆盖本账库中的凭证，不假设真实期初余额。"""

from __future__ import annotations

from collections import defaultdict
from html import escape
from typing import Any

from warden_agent.finance.tables import money

type Data = dict[str, Any]


def monthly_report(period: Data, history: dict[str, list[Data]]) -> Data:
    month = period["月份"]
    kinds: dict[str, str] = {}
    opening: dict[str, int] = defaultdict(int)
    debit: dict[str, int] = defaultdict(int)
    credit: dict[str, int] = defaultdict(int)
    trends: list[Data] = []
    for key in sorted(set(history) | {month}):
        if key > month:
            continue
        income = expense = 0
        for voucher in history.get(key, []):
            for line in voucher["lines"]:
                name, kind = line["account"], line["kind"]
                if kinds.setdefault(name, kind) != kind:
                    raise ValueError("跨期科目类别不一致")
                dr, cr = line["debit"], line["credit"]
                if key < month:
                    opening[name] += dr - cr
                else:
                    debit[name] += dr
                    credit[name] += cr
                if kind == "收入":
                    income += cr - dr
                elif kind == "费用":
                    expense += dr - cr
        trends.append(
            {
                "月份": key,
                "收入": money(income),
                "费用": money(expense),
                "收支差额": money(income - expense),
                "凭证数": len(history.get(key, [])),
            }
        )
    if sum(debit.values()) != sum(credit.values()) or sum(opening.values()) != 0:
        raise ValueError("凭证试算不平，暂停出表")
    rows = []
    for account in sorted(kinds, key=lambda a: (kinds[a], a)):
        before = opening[account]
        end = before + debit[account] - credit[account]
        rows.append(
            {
                "科目": account,
                "类别": kinds[account],
                "以前累计": money(before),
                "借方发生": money(debit[account]),
                "贷方发生": money(credit[account]),
                "截至本期累计": money(end),
            }
        )
    return {
        **period,
        **trends[-1],
        "借方合计": money(sum(debit.values())),
        "贷方合计": money(sum(credit.values())),
        "科目发生额": rows,
        "近期活动月份": trends[-6:],
        "口径": "人民币元，仅汇总本库凭证。累计按借正贷负，不含外部期初。"
        "收支差额按收入减费用试算，未做损益结转。",
    }


def _amount(value: str) -> str:
    whole, frac = value.split(".")
    sign = "−" if whole.startswith("-") else ""
    return f"{sign}{int(whole.lstrip('-')):,}.{frac}"


def _chart(trend: list[Data]) -> str:
    # 负值显示为反向条纹。金额计算与图形比例均不经过浮点数。
    series = ("收入", "费用")
    amounts = [[int(item[k].replace(".", "")) for k in series] for item in trend]
    peak = max(1, *(abs(n) for pair in amounts for n in pair))
    groups = []
    for item, pair in zip(trend, amounts, strict=True):
        bars = []
        for i, value in enumerate(pair):
            span = abs(value) * 100 // peak
            css = "neg" if value < 0 else ""
            bars.append(
                f'<div class="bar b{i} {css}"><i><b style="width:{span}%"></b></i>'
                f"<span>{series[i]} {_amount(money(value))}</span></div>"
            )
        groups.append(
            f'<div class="group"><time>{escape(item["月份"])}</time>'
            f"<div>{''.join(bars)}</div></div>"
        )
    return "".join(groups)


def dashboard(report: Data) -> bytes:
    """静态、自包含的浏览器报表。只写汇总字段，文本逐处转义。"""
    state = {"closed": "已结账", "open": "未结账", "requested": "待复核", "locked": "已锁定"}
    cards = "".join(
        f"<article><span>{key}</span><strong>{_amount(report[key])}</strong></article>"
        for key in ("收入", "费用", "收支差额")
    )
    fields = ("科目", "类别", "以前累计", "借方发生", "贷方发生", "截至本期累计")
    head = "".join(f"<th>{k}</th>" for k in fields)
    body = []
    for row in report["科目发生额"]:
        cells = "".join(
            f"<td>{escape(row[k]) if i < 2 else _amount(row[k])}</td>" for i, k in enumerate(fields)
        )
        body.append(f"<tr>{cells}</tr>")
    if not body:
        body.append('<tr><td colspan="6">本库截至该月尚无凭证</td></tr>')
    chart = _chart(report["近期活动月份"])
    cutoff = escape(report["锁定至"] or "暂无")
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
<title>{escape(report["账套"])} · {escape(report["月份"])} 月度经营概览</title>
<style>{_STYLE}</style>
<main>
<header><b>WARDEN　/　财务月报</b><span>{escape(report["月份"])}　·　人民币元</span></header>
<div class="top"><div><h1>月度经营概览</h1>
<div class="book">{escape(report["账套"])}　·　{report["凭证数"]} 张凭证</div></div>
<aside>{state[report["月结状态"]]}</aside></div>
<section>{cards}</section>
<div class="panel"><h2>收入与费用</h2>
<p>所选月及最近有凭证的月份，最多六期。条长按绝对值比较，条纹表示负数。</p>
{chart}</div>
<div class="panel"><h2>科目发生额</h2><p>{escape(report["口径"])}</p>
<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{"".join(body)}</tbody>
<tfoot><tr><th colspan="2">本月合计</th><td></td><td>{_amount(report["借方合计"])}</td>
<td>{_amount(report["贷方合计"])}</td><td>借贷平衡</td></tr></tfoot></table></div></div>
<footer>账套锁定至 {cutoff}　·　仅供内部试算　·　静态快照
<details><summary>查看本月凭证集摘要</summary>{escape(report["凭证集摘要"])}</details>
</footer></main></html>""".encode()


_STYLE = """
*{box-sizing:border-box}
body{margin:0;background:#f3f6f5;color:#172e38;
font:15px/1.6 "Segoe UI","Microsoft YaHei",sans-serif;
font-variant-numeric:tabular-nums}
main{max-width:1120px;margin:auto;padding:30px 4vw 46px}
header,.top{display:flex;justify-content:space-between;align-items:center;gap:16px}
header{color:#41616d;border-bottom:1px solid #cfdcd9;padding-bottom:16px;font-size:13px}
header b{color:#096652;letter-spacing:1px}
.top{margin:30px 0}.book,footer,p{color:#526873;overflow-wrap:anywhere}
h1,h2,p{margin:0}h1{font-size:clamp(25px,4vw,34px);letter-spacing:.03em}h2{font-size:19px}
aside{background:#d6eee6;color:#075946;padding:7px 14px;border-radius:8px;white-space:nowrap}
section{display:grid;grid-template-columns:repeat(3,1fr);gap:15px}
article,.panel{background:white;border:1px solid #dbe4e4;border-radius:14px;padding:22px}
article{min-width:0}article span{opacity:.85}
strong{display:block;font-size:clamp(21px,2.8vw,32px);overflow-wrap:anywhere;margin-top:4px}
article:nth-child(3){background:#0b4d46;color:white;border-color:#0b4d46}
.panel{margin:18px 0}p{margin:5px 0 16px;font-size:13px}
.group{display:grid;grid-template-columns:86px auto;align-items:center;padding:9px 0}
.group+.group{border-top:1px solid #edf1f1}time{font-weight:600}
.bar{display:grid;grid-template-columns:minmax(0,1fr) 162px;gap:14px;align-items:center;
font-size:13px;text-align:right;overflow-wrap:anywhere}.b0{color:#087361}.b1{color:#9b5028}
i,b{display:block}i{height:10px;background:#f0f4f3;border-radius:2px}
i b{height:100%;background:currentColor;border-radius:2px}
.neg b{background:repeating-linear-gradient(120deg,currentColor 0 3px,transparent 3px 5px)}
.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse;white-space:nowrap}
td,th{border-bottom:1px solid #e3ebea;padding:12px;text-align:right;font-size:14px}
th, tfoot{background:#f1f6f5;font-weight:600}tbody tr:hover{background:#effaf6}
td:first-child,th:first-child,tbody td:nth-child(2),thead th:nth-child(2){text-align:left}
footer{font-size:13px}details{margin-top:6px}summary{cursor:pointer}
@media(max-width:700px){
section{grid-template-columns:1fr;gap:9px}article{display:flex;align-items:center;
justify-content:space-between;gap:10px;padding:12px 16px}article span{flex-shrink:0}
strong{margin:0}.panel{padding:15px}header{flex-wrap:wrap;gap:5px}
.group{display:block}.bar{grid-template-columns:minmax(0,1fr) 136px;gap:6px}}
@media print{body{background:white}main{padding:0}.scroll{overflow:visible}
article:nth-child(3){background:white;color:#172e38}td,th{padding:5px;font-size:11px}}
"""
