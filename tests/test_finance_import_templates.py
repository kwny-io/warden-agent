"""导入预检只生成完整、可回放的标准 CSV。"""

from __future__ import annotations

import csv
import hashlib
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from openpyxl import Workbook

from warden_agent.finance.import_templates import inspect_import
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.tables import SCHEMAS, CsvUpload, table_rows
from warden_agent.finance.workflow import init_book, open_payroll


def _template() -> dict[str, Any]:
    return {
        "name": "银行流水模板",
        "version": "v1",
        "kind": "bank",
        "mapping": {"交易日": "日期", "发生额": "金额", "业务编号": "流水号"},
    }


def _workbook(path: Path, **updates: Any) -> dict[str, Any]:
    wb = Workbook()
    ws = wb.active
    ws.title = "九月"
    ws.append(["月度数据"])
    ws.append(["业务编号", "交易日", "发生额"])
    ws.append([8, date(2026, 9, 1), -6.28])
    ws["A3"].number_format = "0000"
    ws.append([])
    ws.append(["0009", date(2026, 9, 7), 1])
    for address, value in updates.items():
        ws[address] = value
    wb.create_sheet("未启用").sheet_state = "hidden"
    wb.save(path)
    wb.close()
    return {**_template(), "sheet": "九月", "header_row": 2}


def test_excel_maps_with_leading_zero_date_and_digest(tmp_path: Path) -> None:
    path = tmp_path / "bank.xlsx"
    cfg = _workbook(path)
    result = inspect_import(path, cfg)
    assert result["ok"] and result["row_count"] == 2 and result["errors"] == []
    assert result["source_sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    raw = result["normalized_csv"].encode()
    assert result["normalized_sha256"] == hashlib.sha256(raw).hexdigest()
    assert list(table_rows(CsvUpload(raw), "bank")) == [
        (2, ["流水号", "日期", "金额"], ["0008", "2026-09-01", "-6.28"]),
        (3, ["流水号", "日期", "金额"], ["0009", "2026-09-07", "1"]),
    ]
    assert result == inspect_import(path, dict(reversed(list(cfg.items()))))
    newer = inspect_import(path, {**cfg, "version": 2})
    for field in ("digest", "template_sha256"):
        assert newer[field] != result[field]
    for field in ("source_sha256", "normalized_sha256"):
        assert newer[field] == result[field]


def test_excel_preserves_original_line_numbers_and_refuses_partial_output(tmp_path: Path) -> None:
    path = tmp_path / "bank.xlsx"
    cfg = _workbook(path, C3="=2+2", B5="2026-02-31")
    result = inspect_import(path, cfg)
    assert result["row_count"] == 2 and result["error_count"] == 2
    assert [(e["row"], e["field"]) for e in result["errors"]] == [(3, "金额"), (5, "日期")]
    assert not result["ok"] and not result["normalized_csv"] and result["normalized_sha256"] is None
    for sheet in ("未启用", "失效"):
        with pytest.raises(ValueError, match="工作表"):
            inspect_import(path, {**cfg, "sheet": sheet})
    with pytest.raises(ValueError, match="工作表"):
        inspect_import(path, _template())


def test_csv_preserves_raw_digest_and_reports_errors(tmp_path: Path) -> None:
    path = tmp_path / "bank.csv"
    header = "交易日,发生额,业务编号\n"
    path.write_text(header + "2026-09-02,-2,T1\n", encoding="utf-8-sig")
    good = inspect_import(path, _template())
    assert good["ok"] and good["normalized_csv"] == "日期,金额,流水号\n2026-09-02,-2,T1\n"
    with path.open("a", encoding="utf-8") as f:
        f.write("\n2026-09-03,2,T1\n2026-09-03,1.234,T2\n2026-09-04,2,@CODE\n2026-09-05,5\n")
    bad = inspect_import(path, _template())
    assert not bad["ok"] and not bad["normalized_csv"]
    assert [e["row"] for e in bad["errors"]] == [4, 5, 6, 7]
    assert "第2行" in bad["errors"][0]["message"]
    assert good["template_sha256"] == bad["template_sha256"]
    assert good["source_sha256"] != bad["source_sha256"] and good["digest"] != bad["digest"]


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "unsupported"},
        {"version": False},
        {"header_row": 0},
        {"sheet": "额外"},
        {"mapping": {"a": "金额", "b": "金额"}},
        {"mapping": {"a": "日期"}},
        {"mapping": {"a": "日期", "b": "金额", "c": "未知"}},
        {"unknown": 1},
    ],
)
def test_reject_bad_template(tmp_path: Path, change: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        inspect_import(tmp_path / "none.csv", {**_template(), **change})


@pytest.mark.parametrize(
    "header", ["交易日,发生额,业务编号,额外", "交易日,发生额", "交易日,交易日,业务编号"]
)
def test_exact_source_header(tmp_path: Path, header: str) -> None:
    path = tmp_path / "bank.csv"
    path.write_text(header + "\n2026-09-01,1,S1\n", encoding="utf-8")
    result = inspect_import(path, _template())
    assert not result["ok"] and result["errors"][0]["field"] == "表头"


def _journal_template() -> dict[str, Any]:
    return {
        "kind": "journal",
        "version": "v2",
        "name": "日记账",
        "mapping": {
            "日期": "日期",
            "编号": "凭证号",
            "科目": "科目",
            "类别": "类别",
            "借方": "借方",
            "贷方": "贷方",
        },
    }


def test_unbalanced_journal_and_reserved_payroll(tmp_path: Path) -> None:
    path = tmp_path / "journal.csv"
    path.write_text(
        "日期,编号,科目,类别,借方,贷方\n"
        "2026-09-01,V1,银行存款,资产,1,\n"
        "2026-09-01,V1,服务收入,收入,,1.01\n"
        "2026-09-01,PAY-01,工资费用,费用,3,\n",
        encoding="utf-8",
    )
    result = inspect_import(path, _journal_template())
    assert not result["ok"] and not result["normalized_csv"]
    assert sorted(e["row"] for e in result["errors"]) == [2, 4]


def test_excel_to_journal_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "凭证.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "收款日记账"
    ws.append(["模拟数据"])
    ws.append([None, "日期", "编号", "科目", "类别", "借方", "贷方"])
    ws.append([None, date(2026, 9, 1), "V1", "银行存款", "资产", 100.01, None])
    ws.append([None, date(2026, 9, 1), "V1", "服务收入", "收入", None, 100.01])
    wb.save(path)
    cfg = {**_journal_template(), "header_row": 2, "sheet": "收款日记账"}
    result = inspect_import(path, cfg)
    assert result["ok"] and result["row_count"] == 2
    db = tmp_path / "book.db"
    init_book(db, "甲", tmp_path / "甲", "制单", "复核", "审计")
    for added in (1, 0):
        with open_payroll(db, "甲", tmp_path / "甲" / "maker.key") as desk:
            status = Journal(desk).import_journal(CsvUpload(result["normalized_csv"].encode()))
            assert status["新增凭证数"] == added
    ws["A3"] = "未映射的附加内容"
    wb.save(path)
    wb.close()
    rejected = inspect_import(path, cfg)
    assert not rejected["ok"] and rejected["errors"][0]["row"] == 3


def test_bounded_errors_and_invalid_file(tmp_path: Path) -> None:
    csv_path = tmp_path / "bank.csv"
    csv_path.write_text("交易日,发生额,业务编号\n" + "2026-01-01,0,T\n" * 220, encoding="utf-8")
    report = inspect_import(csv_path, _template())
    assert not report["ok"] and report["error_count"] == 220 and len(report["errors"]) == 200
    csv_path.write_bytes(b"\xff")
    with pytest.raises(ValueError, match="UTF-8"):
        inspect_import(csv_path, _template())
    xlsx_path = tmp_path / "bank.xlsx"
    xlsx_path.write_bytes(b"broken")
    with pytest.raises(ValueError, match="工作簿"):
        inspect_import(xlsx_path, {**_template(), "sheet": "A"})


def test_cashbook_checks_account_kind_on_both_sides(tmp_path: Path) -> None:
    path = tmp_path / "cashbook.csv"
    header = "日期,凭证号,对方科目,类别,金额"
    path.write_text(
        header + "\n2026-07-01,T1,甲,收入,1\n2026-07-02,T2,甲,费用,-2\n", encoding="utf-8"
    )
    cfg = {
        "name": "日记账",
        "kind": "cashbook",
        "version": 1,
        "mapping": {k: k for k in header.split(",")},
    }
    result = inspect_import(path, cfg)
    assert not result["ok"] and result["errors"][0]["row"] == 3


@pytest.mark.parametrize("kind", list(SCHEMAS))
def test_example_files(kind: str) -> None:
    name = {"journal": "journal_month", "payroll": "payroll_ready"}.get(kind, kind)
    path = (
        Path(__file__).parents[1]
        / "src"
        / "warden_agent"
        / "finance"
        / "examples"
        / (name + ".csv")
    )
    with path.open(encoding="utf-8-sig", newline="") as handle:
        header = next(csv.reader(handle))
    cfg = {"name": "标准", "kind": kind, "version": 1, "mapping": {k: k for k in header}}
    result = inspect_import(path, cfg)
    assert result["ok"], result["errors"]
    assert result["row_count"] == len(
        list(table_rows(CsvUpload(result["normalized_csv"].encode()), kind))
    )
