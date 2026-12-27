"""F803。由 verified_history 的单账套快照生成总账，所有金额均为整数分。"""

from collections import defaultdict
from typing import Any

from warden_agent.finance import journal_store as store
from warden_agent.finance.ledger import Totals

type Data = dict[str, Any]

_FIELDS = {"id", "book", "day", "number", "source", "digest", "lines"}
_COLUMNS = ("期初借方", "期初贷方", "借方发生", "贷方发生", "期末借方", "期末贷方")


def _chart(chart: dict[str, str] | None) -> dict[str, str]:
    if chart is None:
        return {}
    if not isinstance(chart, dict):
        raise ValueError("科目表应为科目名到类别的映射")
    for account, kind in chart.items():
        store._text(account, "科目")
        if kind not in store._KINDS:
            raise ValueError(f"科目表中 {account} 的类别无效")
    return chart.copy()


def _validate(voucher: Data, month: str) -> dict[str, str]:
    if not isinstance(voucher, dict) or voucher.keys() != _FIELDS:
        raise ValueError("凭证字段不正确")
    if type(voucher["id"]) is not int or not 0 < voucher["id"] < 2**63:
        raise ValueError("凭证编号无效")
    day, number = voucher["day"], voucher["number"]
    book, source, lines = voucher["book"], voucher["source"], voucher["lines"]
    store._text(book, "账套")
    store._text(number, "凭证号")
    store._text(source, "来源")
    store._date(day)
    if day[:7] != month:
        raise ValueError("凭证日期与所在月份不一致")
    kinds = store._kinds(lines)
    if voucher["digest"] != store._hash([book, day, number, lines, source]):
        raise ValueError("凭证摘要校验失败")
    return kinds


def _source_group(source: str) -> str:
    # 手工凭证、工资按业务归集。ERP 额外区分系统，完整来源保留在逐行明细中。
    prefix, _, suffix = source.partition(":")
    if prefix == "erp":
        return f"erp:{suffix.partition(':')[0]}" if suffix else source
    return prefix or source


def _post(total: Totals, prior: bool, debit: int, credit: int) -> None:
    if prior:
        total.opening += debit - credit
    else:
        total.debit += debit
        total.credit += credit


def _row(account: str, kind: str, total: Totals) -> Data:
    before = total.opening
    after = before + total.change
    return {
        "科目": account,
        "类别": kind,
        "期初余额": before,
        "期初借方": max(before, 0),
        "期初贷方": max(-before, 0),
        "借方发生": total.debit,
        "贷方发生": total.credit,
        "期末余额": after,
        "期末借方": max(after, 0),
        "期末贷方": max(-after, 0),
    }


def _trial(rows: list[Data]) -> Data:
    totals = {key: sum(row[key] for row in rows) for key in _COLUMNS}
    if (
        totals["期初借方"] != totals["期初贷方"]
        or totals["借方发生"] != totals["贷方发生"]
        or totals["期末借方"] != totals["期末贷方"]
    ):
        raise ValueError("期初、发生额或期末试算不平，暂停出表")
    return {**totals, "平衡": True}


def general_ledger(
    history: dict[str, list[Data]], start: str, end: str, *, chart: dict[str, str] | None = None
) -> Data:
    """按自然月闭区间汇总。期初含期前全部已入账凭证，跨年不虚拟生成结转分录。

    调用方须提供同一账套自建账至 end 的完整核验结果。按借正贷负列示余额。
    传入科目表时保留未使用的零余额科目，并拒绝表外科目或类别变更。
    """
    store._date(start, monthly=True)
    store._date(end, monthly=True)
    if start > end:
        raise ValueError("起始月份不能晚于截止月份")
    if not isinstance(history, dict):
        raise ValueError("凭证历史应按月份组织")
    for month, items in history.items():
        store._date(month, monthly=True)
        if not isinstance(items, list):
            raise ValueError("每月凭证必须是列表")

    kinds = _chart(chart)
    accounts: dict[str, Totals] = defaultdict(Totals)
    auxiliary: dict[tuple[str, str], Totals] = defaultdict(Totals)
    details: list[Data] = []
    opening: list[Data] = []
    book: str | None = None
    ids: set[int] = set()
    sources: set[str] = set()
    count = 0
    for month in sorted(m for m in history if m <= end):
        prior = month < start
        numbers: set[str] = set()
        for item in history[month]:
            categories = _validate(item, month)
            if book is None:
                book = item["book"]
            if book != item["book"]:
                raise ValueError("总账不能混用多个账套")
            if item["id"] in ids or item["source"] in sources or item["number"] in numbers:
                raise ValueError("凭证编号、来源或同月凭证号重复")
            ids.add(item["id"])
            sources.add(item["source"])
            numbers.add(item["number"])
            for name, kind in categories.items():
                if chart is not None and name not in kinds:
                    raise ValueError(f"科目表缺少科目 {name}")
                if kinds.setdefault(name, kind) != kind:
                    raise ValueError(f"科目 {name} 的类别不一致")

        ordered = sorted(history[month], key=lambda v: (v["day"], v["id"]))
        if prior and ordered:
            opening.append(
                {
                    "月份": month,
                    "凭证编号": [v["id"] for v in ordered],
                    "凭证集摘要": store._hash(ordered),
                }
            )
        elif not prior:
            count += len(ordered)
        for item in ordered:
            group = _source_group(item["source"])
            for pos, line in enumerate(item["lines"], 1):
                name, debit, credit = line["account"], line["debit"], line["credit"]
                total = accounts[name]
                _post(total, prior, debit, credit)
                _post(auxiliary[group, name], prior, debit, credit)
                if not prior:
                    details.append(
                        {
                            "日期": item["day"],
                            "凭证编号": item["id"],
                            "凭证号": item["number"],
                            "凭证摘要": item["digest"],
                            "来源": item["source"],
                            "来源组": group,
                            "分录序号": pos,
                            "科目": name,
                            "类别": kinds[name],
                            "借方": debit,
                            "贷方": credit,
                            "余额": total.opening + total.change,
                        }
                    )

    rows = [_row(name, kinds[name], accounts[name]) for name in sorted(kinds)]
    return {
        "账套": book,
        "起始月份": start,
        "截止月份": end,
        "金额单位": "分",
        "余额口径": "借正贷负，期初为本账套起始月份前已入账凭证的累计净额",
        "凭证数": count,
        "科目表": dict(sorted(kinds.items())),
        "期初追溯": opening,
        "总账": rows,
        "明细账": details,
        "辅助核算": [
            {"来源组": group, **_row(name, kinds[name], total)}
            for (group, name), total in sorted(auxiliary.items())
        ],
        "试算平衡": _trial(rows),
    }
