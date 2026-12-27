"""离线模拟一个跨期账套。只在临时目录使用虚构人员、模拟回单和示例税率。"""

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from warden_agent import cli
from warden_agent.finance.health import check

EX = Path(__file__).resolve().parents[1] / "src/warden_agent/finance/examples"
type Data = dict[str, Any]


def call(*args: str) -> Data:
    with redirect_stdout(io.StringIO()) as stream:
        cli.main(list(args))
    result = json.loads(stream.getvalue())
    if not isinstance(result, dict):
        raise ValueError("未返回预期的账套结果")
    return result


def demo(root: Path) -> Data:
    db = root / "demo.db"
    keys = root / "keys"
    base = ("--db", str(db), "--book", "模拟账")
    maker = ("--key", str(keys / "maker.key"))
    reviewer = ("--key", str(keys / "reviewer.key"))
    books = ("finance-books", *base, *maker)
    journal = ("ledger", *base, *maker)
    call(
        "payroll",
        *base,
        "init",
        "--keys",
        str(keys),
        "--maker",
        "模拟制单",
        "--reviewer",
        "模拟审批",
        "--auditor",
        "模拟审计",
    )
    policy = root / "demo-rules.json"
    policy.write_text(json.dumps(call("finance-books", "rules-example")), encoding="utf-8")
    call(
        "finance-books",
        *base,
        *reviewer,
        "publish",
        "--as-of",
        "2025-12-31",
        "--config",
        str(policy),
    )
    plans: Data = {}
    replayed = 0
    duplicate = 0
    for kind, day in (
        ("opening", "2025-12-31"),
        ("trade", "2026-09-30"),
        ("asset", "2026-10-31"),
        ("salary", "2026-09-30"),
    ):
        args = (kind, "--as-of", day, "--config", str(EX / f"books_{kind}.json"))
        preview = call(*books, "preview", *args)
        plans[kind] = preview["计划"]
        submit = (*books, "confirm", *args, "--digest", preview["摘要"])
        result = call(*submit)
        duplicate += call(*submit)["新增凭证数"]
        prior = call(*books, "replay", "--seq", str(result["档案序号"]))
        if prior["结果"] == plans[kind]:
            replayed += 1
        if kind == "salary":
            batch = ("--batch", str(result["批次"]))
            call("payroll", *base, "approve", *reviewer, *batch)
            call(
                "payroll",
                *base,
                "reconcile",
                *reviewer,
                *batch,
                "--receipts",
                str(EX / "books_receipts.csv"),
            )
            payment = (*journal, "post-payroll", *batch, "--date", "2026-10-08")
            call(*payment)
            duplicate += call(*payment)["新增凭证数"]
    for month in ("2025-12", "2026-09", "2026-10"):
        period = ("--month", month)
        requested = call(*journal, "request-close", *period)
        call("ledger", *base, *reviewer, "close", *period, "--digest", requested["凭证集摘要"])
    section = ("--start", "2026-09", "--end", "2026-10")
    ledger = call(*books, "ledger", *section)["结果"]
    reports = call(*books, "statements", *section)["结果"]
    wages = plans["salary"]["totals"]
    items = plans["trade"]["summary"]
    return {
        "说明": "模拟数据，所有金额均为分，未执行付款或申报",
        "回放一致数": replayed,
        "重试新增凭证数": duplicate,
        "应发": wages["gross"],
        "实发": wages["net"],
        "单位总成本": wages["employer_cost"],
        "应收": items["AR"]["outstanding"],
        "应付": items["AP"]["outstanding"],
        "固定资产净值": plans["asset"]["summary"]["net"],
        "总账": ledger["总账"],
        "试算平衡": ledger["试算平衡"],
        "台账核对": ledger["台账核对"]["科目核对"],
        "期末": reports["资产负债表"]["期末"],
        "净利润": reports["利润表"]["净利润"],
        "现金流量表": reports["现金流量表"],
        "勾稽项数": len(reports["勾稽"]),
        "三表勾稽": reports["汇总"]["全部通过"],
        "账库校验": check(db),
    }


if __name__ == "__main__":
    with TemporaryDirectory(prefix="warden-books-demo-") as directory:
        print(json.dumps(demo(Path(directory)), ensure_ascii=False, indent=2))
