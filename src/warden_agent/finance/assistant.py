"""限定范围的本地问答。只把查询月份交给工具，账表路径由调用方绑定。"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from warden_agent.agent import Agent, build_agent
from warden_agent.finance.analysis import (
    aging_report,
    cost_report,
    depreciation_report,
    forecast_report,
)
from warden_agent.finance.anomaly import anomaly_report
from warden_agent.finance.audit import reconcile, review_claims
from warden_agent.finance.data import Books, load_books
from warden_agent.finance.ledger import ledger
from warden_agent.finance.payroll import payroll_report
from warden_agent.model.model import ChatRequest, ChatResponse, ToolCall
from warden_agent.tool.catalog import ToolSpec, function_tool

_REPORTS = {
    "finance.ledger": ("凭证核算", ledger),
    "finance.bank": ("银行对账", reconcile),
    "finance.claims": ("报销预审", review_claims),
    "finance.payroll": ("工资试算", payroll_report),
    "finance.aging": ("应收应付账龄", aging_report),
    "finance.depreciation": ("固定资产折旧", depreciation_report),
    "finance.costs": ("成本核算", cost_report),
    "finance.forecast": ("现金流预测", forecast_report),
    "finance.anomalies": ("本地异常检测", anomaly_report),
}
_HINT = (
    "可问“完整报告”、" + "、".join(title for title, _ in _REPORTS.values()) + "，可加 2026年9月。"
)


def _route(question: str, available: set[str]) -> tuple[str, list[str]]:
    # 只接受可解释的查询范围，不能把“上月”或“某人”的筛选静默丢掉。
    text = re.sub(r"[\s，,、。？?！!]", "", question)
    month = ""
    if match := re.search(r"([0-9]{4})(?:年([0-9]{1,2})月|-([0-9]{2}))", text):
        number = int(match[2] or match[3])
        if not 1 <= number <= 12 or match[1] == "0000":
            raise ValueError("查询月份无效")
        month = f"{match[1]}-{number:02}"
        text = text[: match.start()] + text[match.end() :]

    requested: set[str] = set()
    for name, pattern in (
        ("finance.aging", "应收账款|应付账款|应收|应付|往来余额|往来|账龄|逾期"),
        ("finance.depreciation", "固定资产|资产折旧|折旧核算|折旧|计提"),
        ("finance.costs", "(?:核算)?(?:生产|产品|单位|批次)?成本(?:核算)?|制造费用|分摊"),
        ("finance.forecast", "(?:预测)?(?:未来[三3]个月)?(?:现金流|资金缺口)(?:预测)?"),
        ("finance.anomalies", "本地异常检测|机器学习|孤立森林|异常检测|异常筛查"),
        (
            "finance.payroll",
            "(?:核算|试算)?(?:工资|薪资|薪酬)(?:核算|试算)?|加班费|实发|应发|多发|少发",
        ),
        ("finance.bank", "银行对账|银行流水|未匹配|未配对|未达账项|对账|银行"),
        ("finance.claims", "费用报销|报销费用|报销|发票|超标|附件|超限|限额|差旅|票面"),
        ("finance.ledger", "凭证|借贷|账本|利润|收入|费用|损益|科目|余额|收支|试算|核算|分录"),
    ):
        text, count = re.subn(pattern, "", text)
        if count:
            requested.add(name)
    text, general = re.subn("报告|汇总|审计|异常|问题|查账|复核|查重|重复|总览", "", text)
    text = re.sub(
        "请|帮我|查一下|看看|看一下|查询|列出|检查|核对|给我|生成|分析|计?算(?:一下)?|"
        "本地|所有|完整|全部|哪些|是否|有没有|多少|平衡|差额|明细|预审|情况|合计|"
        "财务|草稿|高额|大额|金额|偏高|一共|总共|的|和|有|是|吗|或|与|不|了|表|都|钱|平|查|看",
        "",
        text,
    )
    if text or not (requested or general):
        raise ValueError("无法识别该查询或筛选条件。" + _HINT)
    if requested - available:
        missing = "、".join(_REPORTS[k][0] for k in sorted(requested - available))
        raise ValueError(f"未提供{missing}所需的账表")
    return month, [k for k in _REPORTS if k in (requested or available)]


def _tool(
    books: Books,
    name: str,
    title: str,
    calculate: Callable[[Books, str], dict[str, Any]],
) -> ToolSpec:
    @function_tool(
        name,
        f"离线{title}，按月或全部数据列出结果和待复核行",
        {
            "type": "object",
            "properties": {"month": {"type": "string"}},
            "required": ["month"],
            "additionalProperties": False,
        },
        pure=True,
    )
    def report(month: str) -> str:
        return json.dumps(calculate(books, month), ensure_ascii=False)

    return report


def _fields(row: dict[str, Any]) -> str:
    def show(value: Any) -> str:
        if isinstance(value, list):
            return "、".join(map(str, value)) or "无"
        return str(value)

    return "  ".join(f"{key} {show(value)}" for key, value in row.items())


def _render(result: dict[str, Any]) -> str:
    lines = [f"Warden 离线财务  ·  {result['数据']}  ·  {result['期间']}  ·  人民币元"]
    if result.get("工作表"):
        lines.append("已识别工作表\n  " + "\n  ".join(result["工作表"]))
    for title, report in result["报告"].items():
        lines.append(f"\n【{title}】")
        lines.extend(f"  {k}  {v}" for k, v in report["汇总"].items())
        for key, rows in report.items():
            if key == "汇总" or key == "配对明细":
                continue
            lines.append(f"  {key}（{len(rows)}）")
            lines.extend(f"    {_fields(row)}" for row in rows)
    lines.append("\n仅供人工复核。未改账、未审批、未付款。")
    return "\n".join(lines)


class _FinanceRouter:
    """Warden 会话先按意图调只读工具，再原样汇总工具计算值。"""

    def __init__(self, demo: bool, as_json: bool, imported: tuple[str, ...]) -> None:
        self.imported = imported
        self.demo = demo
        self.as_json = as_json

    def chat(self, request: ChatRequest) -> ChatResponse:
        results: dict[str, Any] = {}
        for msg in reversed(request.messages):
            if msg.role == "user":
                question = msg.content
                break
            if msg.role == "tool" and msg.tool_call:
                try:
                    results[msg.tool_call.name] = json.loads(msg.content)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"{msg.tool_call.name} 执行失败，未生成报告") from exc
        else:
            raise ValueError(_HINT)
        month, names = _route(question, {t["function"]["name"] for t in request.tools})
        if not results:
            calls = [
                ToolCall(f"finance_{len(request.messages)}_{i}", name, {"month": month})
                for i, name in enumerate(names)
            ]
            return ChatResponse(content=None, tool_calls=calls, finish_reason="tool_calls")
        if set(results) != set(names):
            raise ValueError("工具结果不完整，未生成报告")
        result: dict[str, Any] = {
            "数据": "模拟样例" if self.demo else "本地文件",
            "期间": month or "全部数据",
            "单位": "人民币元",
            "报告": {_REPORTS[k][0]: results[k] for k in names},
        }
        if self.imported:
            result["工作表"] = self.imported
        answer = (
            json.dumps(result, ensure_ascii=False, indent=2) if self.as_json else _render(result)
        )
        return ChatResponse(content=answer, deltas=[answer] if request.stream else [])


def build_finance_agent(
    *,
    journal: Path | None = None,
    cashbook: Path | None = None,
    opening: Path | None = None,
    bank: Path | None = None,
    bank_account: str = "银行存款",
    claims: Path | None = None,
    rules: Path | None = None,
    payroll: Path | None = None,
    excel: Path | None = None,
    aging: Path | None = None,
    assets: Path | None = None,
    costs: Path | None = None,
    cashflow: Path | None = None,
    demo: bool = False,
    as_json: bool = False,
) -> Agent:
    """在内存中装配独立的财务 Agent。不会从环境变量选择模型或打开服务端数据库。"""
    if demo:
        if any(
            (
                journal,
                cashbook,
                opening,
                bank,
                claims,
                rules,
                payroll,
                excel,
                aging,
                assets,
                costs,
                cashflow,
            )
        ):
            raise ValueError("--demo 不可混用本地账表")
        folder = Path(__file__).with_name("examples")
        journal, opening = folder / "journal.csv", folder / "opening.csv"
        bank, claims, rules = folder / "bank.csv", folder / "claims.csv", folder / "rules.csv"
        payroll = folder / "payroll.csv"
        aging, assets = folder / "aging.csv", folder / "assets.csv"
        costs, cashflow = folder / "costs.csv", folder / "cashflow.csv"
    books = load_books(
        excel=excel,
        aging=aging,
        assets=assets,
        costs=costs,
        cashflow=cashflow,
        journal=journal,
        cashbook=cashbook,
        opening=opening,
        bank=bank,
        bank_account=bank_account,
        claims=claims,
        rules=rules,
        payroll=payroll,
    )
    enabled = {
        "finance.ledger": books.entries,
        "finance.bank": books.bank and books.entries,
        "finance.claims": books.claims,
        "finance.payroll": books.payroll,
        "finance.aging": books.aging,
        "finance.depreciation": books.assets,
        "finance.costs": books.costs,
        "finance.forecast": books.cashflow,
        "finance.anomalies": books.entries or books.bank or books.claims or books.payroll,
    }
    tools = [_tool(books, k, *_REPORTS[k]) for k, items in enabled.items() if items]
    return build_agent(
        provider=_FinanceRouter(demo, as_json, books.imported), tools=tools, max_iterations=2
    )
