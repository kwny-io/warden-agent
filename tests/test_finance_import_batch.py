import json
from pathlib import Path

import pytest

from warden_agent.cli import main
from warden_agent.finance.journal_service import Journal
from warden_agent.finance.workflow import init_book, open_payroll


def _file(root: Path, name: str, number: str, month: str = "09", amount: int = 10) -> Path:
    path = root / (name + ".csv")
    path.write_text(
        "日期,凭证号,科目,类别,借方,贷方\n"
        f"2026-{month}-15,{number},银行存款,资产,{amount},\n"
        f"2026-{month}-15,{number},营业收入,收入,,{amount}\n",
        encoding="utf-8",
    )
    return path


def test_batch_import(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db, keys = tmp_path / "live.db", tmp_path / "keys"
    init_book(db, "Demo", keys, "甲", "乙", "丙")
    a, b = _file(tmp_path, "first", "A"), _file(tmp_path, "second", "B")
    maker = keys / "maker.key"
    args = [
        "ledger",
        "--db",
        str(db),
        "--book",
        "Demo",
        "--key",
        str(maker),
        "import-batch",
        "--journal",
        str(a),
        str(b),
    ]
    for added in (2, 0):
        main(args)
        result = json.loads(capsys.readouterr().out)
        assert result["新增凭证数"] == added
        assert result["凭证编号"] == [1, 2]
    with open_payroll(db, "Demo", maker) as desk:
        assert desk.db.execute("SELECT count(*) FROM finance_journal_audit_log").fetchone() == (1,)


def test_batch_atomic_and_authorized(tmp_path: Path) -> None:
    db, keys = tmp_path / "live.db", tmp_path / "keys"
    init_book(db, "Demo", keys, "甲", "乙", "丙")
    a, b = _file(tmp_path, "first", "A"), _file(tmp_path, "conflict", "A", amount=11)
    c = _file(tmp_path, "later", "C", "10")
    with pytest.raises(PermissionError), open_payroll(db, "Demo", keys / "auditor.key") as desk:
        Journal(desk).import_many([a, b])
    for paths in ([a, b], [a, c], [], [a] * 129):
        with pytest.raises(ValueError), open_payroll(db, "Demo", keys / "maker.key") as desk:
            Journal(desk).import_many(paths)
        with open_payroll(db, "Demo", keys / "maker.key") as desk:
            assert desk.db.execute("SELECT count(*) FROM finance_vouchers").fetchone() == (0,)
