"""现金流情景对比。自包含 HTML，不嵌入个人工资、发现项详情或反馈原文。"""

from __future__ import annotations

from html import escape
from typing import Any

from warden_agent.finance.journal_report import _STYLE, _amount
from warden_agent.finance.tables import money

type Data = dict[str, Any]


def _cents(value: str) -> int:
    return int(value.replace(".", ""))


def _chart(data: Data) -> str:
    start = _cents(data["指定期末余额"])
    series = [[start, *(_cents(r["期末"]) for r in data[k])] for k in ("基准", "压力")]
    high = max(0, *series[0], *series[1])
    low = min(0, *series[0], *series[1])

    def y(amount: int) -> int:
        return 35 + (high - amount) * 160 // max(high - low, 1)

    x = [78, 290, 502, 714]
    labels = [data["月份"], *(r["预测月"] for r in data["基准"])]
    parts = [
        '<svg viewBox="0 0 800 262" role="img" aria-label="基准与压力情景的月末余额走势">',
        f'<path d="M 42 {y(0)} H 758" stroke="#afbfbc" stroke-dasharray="5 4"/>',
        f'<text x="20" y="{y(0) + 5}" fill="#526873">0</text>',
    ]
    for pos, label in zip(x, labels, strict=True):
        parts.append(f'<path d="M{pos} 22 V213" stroke="#e5eceb"/>')
        parts.append(f'<text x="{pos}" y="251">{escape(label)}</text>')
    for idx, values in enumerate(series):
        color = ("#096652", "#ab4720")[idx]
        points = " ".join(f"{pos},{y(v)}" for pos, v in zip(x, values, strict=True))
        dash = 'stroke-dasharray="8 5"' if idx else ""
        parts.append(
            f'<polyline points="{points}" stroke="{color}" stroke-width="3" fill="none" {dash}/>'
        )
        for i, value in enumerate(values):
            if idx and i == 0:
                continue
            parts.append(
                f'<circle cx="{x[i]}" cy="{y(value)}" r="5" fill="white" '
                f'stroke="{color}" stroke-width="3"/>'
            )
            label = _amount(money(value))
            if len(label) <= 14:
                offset = 25 if idx else -13
                parts.append(
                    f'<text x="{x[i]}" y="{y(value) + offset}" fill="{color}">{label}</text>'
                )
    return "".join(parts) + "</svg>"


def _table(rows: list[Data]) -> str:
    body = []
    for row in rows:
        numbers = "".join(
            f'<td class="{"red" if str(row[k]).startswith("-") else ""}">{_amount(row[k])}</td>'
            for k in ("流入", "流出", "期末")
        )
        body.append(f"<tr><td>{escape(row['预测月'])}</td>{numbers}</tr>")
    return (
        '<div class="scroll"><table><thead><tr><th>月份</th><th>流入</th>'
        "<th>流出</th><th>期末余额</th></tr></thead><tbody>"
        + "".join(body)
        + "</tbody></table></div>"
    )


def _forecast_panels(data: Data) -> str:
    baseline, stress = data["基准"], data["压力"]
    if not baseline or not stress:
        issues = "".join(
            f"<li>{escape(str(r.get('月份', '')))} {escape(str(r['问题']))}</li>"
            for r in data["待复核"]
        )
        return f'<div class="panel"><h2>暂停预测</h2><ul>{issues}</ul></div>'
    lowest = min(_cents(r["期末"]) for r in stress)
    cards = (
        ("指定期末余额", data["指定期末余额"]),
        ("基准期末余额 · 第三个月", baseline[-1]["期末"]),
        ("压力情景最低余额", money(lowest)),
    )
    tiles = "".join(
        f"<article><span>{k}</span><strong>{_amount(v)}</strong></article>" for k, v in cards
    )
    gaps = [
        f"{label}情景从 {escape(negative[0])} 起出现资金缺口"
        for label, rows in (("基准", baseline), ("压力", stress))
        if (negative := [r["预测月"] for r in rows if _cents(r["期末"]) < 0])
    ]
    info = "。".join(gaps) if gaps else "两种情景的预计月末余额均非负"
    visual = _chart(data)
    return f"""<section>{tiles}</section>
<div class="panel"><h2>月末余额走势</h2>
<p>实线为基准情景，虚线为压力情景。压力情景按流入减少 10%、流出增加 10% 估算。</p>
{visual}<div class="{"alert" if gaps else "ok"}">{info}。</div>
<h3>基准情景</h3>{_table(baseline)}
<h3>压力情景</h3>{_table(stress)}</div>"""


def cash_dashboard(data: Data) -> bytes:
    stats = data["审计统计"]
    if stats is None:
        cards = "<p>尚无匹配的筛查结果，请先执行 scan。</p>"
    else:
        cards = (
            '<div class="stats">'
            + "".join(
                f"<div>{key}<strong>{int(stats[key])}</strong></div>"
                for key in ("发现项", "待复核", "确认异常", "正常业务", "误报")
            )
            + "</div>"
        )
    details = "".join(
        f"<dt>{escape(str(k))}</dt><dd>{escape(str(v))}</dd>" for k, v in data["汇总"].items()
    )
    state = {"open": "未结账", "requested": "待复核", "closed": "已结账"}
    return f"""<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
<title>{escape(data["账套"])} · 资金与审计</title>
<style>{_STYLE}
svg{{display:block;width:100%;font-size:16px;text-anchor:middle;font-weight:600}}
h3{{font-size:16px;margin:24px 0 8px}}.red{{color:#a1370b}}
.alert,.ok{{padding:12px 16px;border-radius:7px;background:#e7f4ef;color:#075946}}
.alert{{background:#fff1e7;color:#903714}}.stats{{display:flex;gap:16px;flex-wrap:wrap}}
.stats div{{flex:auto;border-left:3px solid #bed7d3;padding-left:14px}}
.stats strong{{font-size:22px}}.stats div:nth-child(2){{border-color:#b74e26}}
tbody td:nth-child(2),thead th:nth-child(2){{text-align:right}}
dl{{display:grid;grid-template-columns:1fr 2fr;gap:8px}}dd{{margin:0}}
@media(max-width:600px){{svg{{font-size:23px}}td,th{{padding:8px;font-size:13px}}
.stats{{display:grid;grid-template-columns:repeat(3,1fr);font-size:14px}}
.stats div{{padding-left:9px}}}}
</style>
<main><header><b>WARDEN　/　资金与审计</b>
<span>截至 {escape(data["月份"])}　·　人民币元</span></header>
<div class="top"><div><h1>现金流预测</h1>
<div class="book">{escape(data["账套"])}　·　{escape(data["资金科目"])}</div></div>
<aside>{state[data["月结状态"]]}</aside></div>
{_forecast_panels(data)}
<div class="panel"><h2>本月审计线索</h2>
<p>异常分只用于筛选复核线索。人工反馈不改变原始凭证。</p>{cards}</div>
<footer>本地静态快照　·　情景估算，未接入实际银行余额
<details><summary>查看预测方法、回测与凭证集摘要</summary>
<dl>{details}<dt>本月凭证集摘要</dt><dd>{escape(data["凭证集摘要"])}</dd>
<dt>历史凭证摘要</dt><dd>{escape(data["历史凭证摘要"])}</dd></dl>
</details></footer></main></html>""".encode()
