"""凭证入账触发本地筛查。扫描与凭证处于同一事务，人工反馈不修改原始分录。"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

from warden_agent.finance.insights import forecast, screen
from warden_agent.finance.journal_controls import authorize_journal
from warden_agent.finance.risk_store import (
    init_risks,
    list_risks,
    review_risk,
    risk_history,
    save_scan,
)
from warden_agent.finance.tables import money
from warden_agent.finance.verified_history import verified_history

if TYPE_CHECKING:
    from warden_agent.finance.journal_service import Journal

type Data = dict[str, Any]
type History = dict[str, list[Data]]
_MODEL = "ledger-screen-v1"


def _hash(data: object) -> str:
    raw = json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def _history_digest(book: str, month: str, history: History) -> str:
    inputs = {
        m: [(row["id"], row["digest"]) for row in rows] for m, rows in history.items() if m <= month
    }
    return _hash([book, month, inputs])


def _fingerprint(book: str, month: str, history: History) -> str:
    # 后续月份和纯查询操作均不影响历史扫描。算法行为变化时须同步更新版本。
    return _hash([_MODEL, _history_digest(book, month, history)])


def _summary(items: list[Data]) -> Data:
    counts = Counter(item["status"] for item in items)
    completed = len(items) - counts["pending"]
    return {
        "发现项": len(items),
        "待复核": counts["pending"],
        "确认异常": counts["confirmed"],
        "正常业务": counts["normal"],
        "误报": counts["false_positive"],
        "已复核": completed,
        "已复核中误报占比": (
            f"{counts['false_positive'] / completed:.1%}" if completed else "暂无反馈"
        ),
    }


class Monitor:
    def __init__(self, journal: Journal):
        self.journal = journal
        self.db = journal.db
        self.book = journal.book
        self.desk = journal.desk
        init_risks(self.db)

    def _scan(self, month: str, history: History) -> tuple[Data, Data]:
        digest = _fingerprint(self.book, month, history)
        result = screen(history, month)
        by_id = {row["id"]: row for row in history[month]}
        for finding in result["待复核"]:
            row = by_id[finding["voucher_id"]]
            finding.update(
                {
                    "凭证号": row["number"],
                    "日期": row["day"],
                    "凭证摘要": row["digest"],
                    "借方合计": money(sum(line["debit"] for line in row["lines"])),
                    "模型版本": _MODEL,
                }
            )
            if "关联凭证" in finding:
                finding["关联凭证号"] = by_id[finding["关联凭证"]]["number"]
        snapshot = save_scan(self.db, self.book, month, digest, result["待复核"])
        return snapshot, result

    def refresh_from(self, start: str) -> list[Data]:
        """补录历史月份也会改变后续月份的参照样本，按时间顺序重新筛查。"""
        authorize_journal(self.desk.role, "post")
        history: History = {}
        results = []
        for month, rows in sorted(verified_history(self.db, self.book).items()):
            history[month] = rows
            if month >= start:
                snapshot, _ = self._scan(month, history)
                counts = _summary(snapshot["items"])
                results.append({"月份": month, "待复核": counts["待复核"]})
        return results

    def _context(self, month: str, action: str) -> tuple[str, History, str]:
        authorize_journal(self.desk.role, action)
        rows, digest, state = self.journal._checked(month)
        if not rows:
            raise ValueError("本月没有已入账凭证")
        return digest, self.journal._history(month, rows), state

    def _current(self, month: str, history: History) -> Data:
        snapshot = list_risks(self.db, self.book, month)
        if snapshot["digest"] != _fingerprint(self.book, month, history):
            raise ValueError("缺少当前版本的筛查结果，请先执行 scan")
        return snapshot

    def inspect(self, month: str, action: str) -> Data:
        if action not in {"scan", "risks", "risk_history"}:
            raise ValueError("未知审计操作")
        digest, history, _ = self._context(month, action)
        details: Data = {"账套": self.book, "月份": month, "模型版本": _MODEL}
        if action == "risk_history":
            events = risk_history(self.db, self.book, month)
            self.journal._record(month, digest, action, evidence=_hash(events))
            return {**details, "审计历史": events}
        if action == "scan":
            snapshot, scan = self._scan(month, history)
            info = scan["汇总"]
            info["命中项数"] = info.pop("待复核项数")
            details.update({"筛查说明": info, "筛查分组": scan["分组"]})
        else:
            snapshot = self._current(month, history)
        details.update(
            {
                "扫描摘要": snapshot["digest"],
                "统计": _summary(snapshot["items"]),
                "发现项": snapshot["items"],
                "提示": "异常分只用于筛选复核线索，不能判定违规。",
            }
        )
        self.journal._record(month, digest, action, evidence=_hash(details))
        return details

    def feedback(self, month: str, expected: str, item: int, decision: str, note: str) -> Data:
        digest, history, _ = self._context(month, "feedback")
        current = self._current(month, history)
        if expected != current["digest"]:
            raise ValueError("扫描摘要已变化，请重新获取当前发现项")
        result = review_risk(
            self.db, self.book, month, item, self.desk.actor, self.desk.role, decision, note
        )
        self.journal._record(month, digest, "feedback", evidence=_hash([expected, result]))
        return {"账套": self.book, "月份": month, "扫描摘要": expected, "复核结果": result}

    def predict(self, month: str, account: str, closing: int, html: Path | None = None) -> Data:
        digest, history, state = self._context(month, "forecast")
        projected = forecast(history, month, account, closing)
        snapshot = list_risks(self.db, self.book, month)
        matched = snapshot["digest"] == _fingerprint(self.book, month, history)
        result = {
            "账套": self.book,
            "月份": month,
            "资金科目": account,
            "指定期末余额": money(closing),
            "凭证集摘要": digest,
            "历史凭证摘要": _history_digest(self.book, month, history),
            "月结状态": state,
            "审计统计": _summary(snapshot["items"]) if matched else None,
            **projected,
        }
        self.journal._record(month, digest, "forecast", evidence=_hash(result))
        if html is not None:
            from warden_agent.finance.cash_dashboard import cash_dashboard

            if html.suffix.lower() != ".html":
                raise ValueError("请使用 .html 文件名")
            self.desk.queue_export(html, cash_dashboard(result))
            result["看板文件"] = str(html)
        return result
