"""临时合成账套。直接调用业务服务和在线快照，测试期间无需网络和还原操作。"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from warden_agent.finance import health, replica
from warden_agent.finance.audit_cases import Assurance
from warden_agent.finance.books_service import BooksService
from warden_agent.finance.books_tools import _model
from warden_agent.finance.console_monitor import monitor, operations
from warden_agent.finance.delivery import enqueue
from warden_agent.finance.ha_node import Node
from warden_agent.finance.journal_controls import record_journal
from warden_agent.finance.journal_store import _hash
from warden_agent.finance.rule_engine import example_policy
from warden_agent.finance.tables import SCHEMAS, CsvUpload
from warden_agent.finance.workflow import Payroll, init_book, open_payroll

type Row = dict[str, Any]
MONTH = "2026-09"
DAY = "2026-09-29"
SECRET = "模拟私有材料标识"


@pytest.fixture
def root(tmp_path: Path) -> Path:
    for book in ("甲", "乙"):
        init_book(
            tmp_path / "live.db", book, tmp_path / book, book + "制单", book + "复核", book + "审计"
        )
    return tmp_path


@contextmanager
def _desk(root: Path, role: str = "reviewer", book: str = "甲") -> Iterator[Payroll]:
    with open_payroll(root / "live.db", book, root / book / f"{role}.key") as desk:
        yield desk


def _scan(desk: Payroll) -> Row:
    return Assurance(desk).scan(
        MONTH,
        MONTH,
        {
            "parties": [
                {"id": "S1", "name": "采购方", "kind": "customer", "owner": SECRET},
                {"id": "S2", "name": "供货方", "kind": "supplier", "owner": SECRET},
            ],
            "transfers": [{"id": SECRET, "from": "S1", "to": "S2", "amount_fen": 500, "day": DAY}],
        },
    )


def _model_v(desk: Payroll, version: int) -> Row:
    params: Row = {
        "version": version,
        "features": [SECRET],
        "train": [{"id": f"T{i}", "values": [i * 100]} for i in range(24)],
        "calibration": [
            {"id": "C1", "values": [100], "label": False},
            {"id": "C2", "values": [90000], "label": True},
        ],
        "validation": [
            {"id": "V1", "values": [300], "label": False},
            {"id": "V2", "values": [70000], "label": True},
        ],
    }
    trained = _model(desk, "model-train", DAY, params)
    activate = {"version": version, "digest": trained["模型摘要"]}
    _model(desk, "model-activate", DAY, activate)
    return activate


def test_authenticated_monitor_checks_and_redacts(root: Path) -> None:
    with _desk(root) as desk:
        desk.set_limit(MONTH, 100000)
        snap = _scan(desk)
        policy = example_policy()
        policy["versions"][0]["effective"] = "2026-09-01"
        service = BooksService(desk)
        service.publish(policy, DAY)
        newer = deepcopy(policy)
        newer["versions"].append({**policy["versions"][0], "version": 2, "effective": DAY})
        service.publish(newer, DAY)
        first = _model_v(desk, 1)
        _model_v(desk, 2)
        _model(desk, "model-activate", "2026-10-05", first)
    with _desk(root, "auditor") as reader:
        reader.db.execute("PRAGMA query_only=ON")
        before = reader.db.total_changes
        result = monitor(reader, MONTH, MONTH)
        assert result["counts"] == {"events": 8, "risks": 2, "models": 2, "policies": 2}
        assert all(e["month"] == MONTH for e in result["events"])
        assert {e["source"] for e in result["events"]} == {"journal", "payroll"}
        assert {e["actor"] for e in result["events"]} == {"甲复核"}
        assert all(len(e["digest"]) == 64 for e in result["events"])
        assert result["events"][0]["action"] == "启用审计模型"
        assert {r["code"] for r in result["risks"]} == {"SHARED_OWNER", "RELATED_TRANSFER"}
        assert {r["id"] for r in result["risks"]} == {row["id"] for row in snap["结果"]["findings"]}
        assert all(r["seq"] == snap["档案序号"] for r in result["risks"])
        assert [r["version"] for r in result["policies"]] == [2, 1]
        assert [r["version"] for r in result["models"] if r["active"]] == [2]
        later = monitor(reader, MONTH, "2026-10")
        assert [r["version"] for r in later["models"] if r["active"]] == [1]
        quiet = monitor(reader, "2026-11", "2026-11")
        assert quiet["counts"] == {"events": 0, "risks": 0, "models": 1, "policies": 1}
        assert quiet["policies"][0]["version"] == 2
        assert quiet["models"][0]["version"] == 1 and quiet["models"][0]["active"]
        assert not monitor(reader, "2026-08", "2026-08")["events"]
        assert reader.db.in_transaction and reader.db.total_changes == before
        text = json.dumps(result, ensure_ascii=False, allow_nan=False)
        for private in (
            SECRET,
            "train",
            "calibration",
            "evidence",
            "config",
            "工资试算",
            "单人净薪上限",
        ):
            assert private not in text
    with _desk(root, book="乙") as other:
        assert not any(monitor(other, MONTH, MONTH)["counts"].values())


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE finance_batches SET month='2026-10'",
        "UPDATE finance_pay_rules SET effective='2026-10'",
    ],
)
def test_payroll_month_is_bound_to_audit(root: Path, change: str) -> None:
    with _desk(root) as reviewer:
        reviewer.set_limit(MONTH, 100000)
    with _desk(root, "maker") as maker:
        header = ",".join(SCHEMAS["payroll"][1].split())
        data = f"{header}\n{MONTH},PrivateEmployee,123.45,20,20,0,0,0,0,1,2,1,0\n"
        with CsvUpload(data.encode()) as upload:
            maker.submit(MONTH, upload)
    with _desk(root, "auditor") as desk:
        result = monitor(desk, MONTH, MONTH)
        assert {e["action"] for e in result["events"]} == {"提交工资", "修改工资规则"}
        assert "PrivateEmployee" not in json.dumps(result)
        desk.db.execute(change)
        with pytest.raises(ValueError, match="工资"):
            monitor(desk, MONTH, MONTH)


def test_denied_and_invalid_dates(root: Path) -> None:
    with _desk(root, "maker") as maker:
        for desk in (maker, Payroll(maker.db, "乙", "甲复核", "reviewer")):
            with pytest.raises(PermissionError):
                monitor(desk, MONTH, MONTH)
            with pytest.raises(PermissionError):
                operations(desk, root)
    with _desk(root) as reader:
        for start, end in (("2026-9", MONTH), ("2026-10", MONTH), (MONTH, "2026-13")):
            with pytest.raises(ValueError):
                monitor(reader, start, end)


def test_event_limit_and_standalone_read(root: Path) -> None:
    with _desk(root) as desk:
        for _ in range(102):
            record_journal(desk.db, "甲", MONTH, _hash([]), "甲复核", "reviewer", "audit")
    with closing(sqlite3.connect((root / "live.db").as_uri() + "?mode=ro", uri=True)) as db:
        desk = Payroll(db, "甲", "甲审计", "auditor")
        result = monitor(desk, MONTH, MONTH)
        assert len(result["events"]) == result["limit"] == 100
        assert result["counts"]["events"] == 102
        assert result["events"][0]["seq"] == 102
        assert operations(desk)["database"]["integrity"] == "通过"
        assert not db.in_transaction and db.total_changes == 0


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE finance_journal_audit_log SET actor='丙'",
        "UPDATE finance_book_archives SET payload='{}'",
        "DELETE FROM finance_journal_evidence",
        "DELETE FROM finance_audit_log",
    ],
)
def test_detect_tampering_outside_interval(root: Path, sql: str) -> None:
    with _desk(root) as desk:
        _scan(desk)
        desk.set_limit(MONTH, 1000)
        desk.db.execute(sql)
        with pytest.raises(ValueError):
            monitor(desk, "2024-01", "2024-02")
        assert operations(desk)["database"]["integrity"] == "核验失败"


def test_queue_is_scoped_and_read_only(root: Path) -> None:
    for book in ("甲", "乙"):
        with _desk(root, book=book) as writer:
            enqueue(writer.db, book, writer.actor, writer.role, root / (SECRET + book), b"private")
    with _desk(root, "auditor") as reader:
        reader.db.execute("PRAGMA query_only=ON")
        result = operations(reader)
        assert result["queue"] == {"pending": 1, "completed": 0}
        assert result["backup"]["status"] == result["node_status"] == "未接入"
        assert result["nodes"] == [] and result["captured_utc"] is None
        assert result["database"]["integrity"] == "通过"
        assert result["database"]["bytes"] > 0
        assert result["database"]["total_bytes"] >= result["database"]["free_bytes"] > 0
        assert any("导出任务" in m for m in result["alerts"])
        assert SECRET not in json.dumps(result, ensure_ascii=False)
        assert not (root / (SECRET + "甲")).exists()
    with _desk(root) as writer:
        writer.db.execute("UPDATE finance_delivery SET data=NULL WHERE book='甲'")
        invalid = operations(writer)
        assert invalid["queue"]["pending"] is None
        assert invalid["database"]["integrity"] == "核验失败"


def _snapshot(root: Path, source: Path | None = None) -> Row:
    result = replica.snapshot(
        source or root / "live.db", root / "backup.db", validate=health.validate
    )
    # 旧机文件名与目标均不能被当作新的文件访问指令。
    result.update(source=SECRET, destination="https://invalid.example/unused")
    _write(root / "backup.json", result)
    return result


def _write(path: Path, doc: Row) -> None:
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8-sig")


def test_valid_backup_and_old_time(root: Path) -> None:
    manifest = _snapshot(root)
    with _desk(root) as desk:
        before = set(root.iterdir())
        result = operations(desk, root)
        assert result["backup"]["status"] == "核验通过"
        for field in ("started_utc", "completed_utc", "sha256", "bytes"):
            assert result["backup"][field] == manifest[field]
        text = json.dumps(result, ensure_ascii=False)
        assert SECRET not in text and "invalid.example" not in text and "live.db" not in text
        assert set(root.iterdir()) == before
        manifest["started_utc"] = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        _write(root / "backup.json", manifest)
        expired = operations(desk, root)
        assert expired["backup"]["status"] == "已过期"
        assert any("24 小时" in s for s in expired["alerts"])


@pytest.mark.parametrize(
    "problem", ["digest", "size", "count", "journal", "other", "missing", "future"]
)
def test_bad_backups_not_reported_as_verified(root: Path, problem: str) -> None:
    source = root / "live.db"
    if problem == "other":
        source = root / "other.db"
        init_book(source, "甲", root / "other", "甲制单", "甲复核", "甲审计")
    manifest = _snapshot(root, source)
    if problem == "digest":
        manifest["sha256"] = "0" * 64
    elif problem == "size":
        manifest["bytes"] += 512
    elif problem == "count":
        manifest["checks"]["账套数"] += 1
    elif problem == "journal":
        (root / "backup.db-wal").write_bytes(b"partial")
    elif problem == "future":
        manifest["completed_utc"] = "2999-01-01T00:00:00Z"
    _write(root / "backup.json", manifest)
    if problem == "missing":
        (root / "backup.json").unlink()
    with _desk(root) as desk:
        result = operations(desk, root)
        assert result["backup"]["status"] == "核验失败"
        assert result["backup"]["completed_utc"] is None
        assert result["node_status"] == "未接入"


def _samples() -> Row:
    node = {
        "cluster": "c" * 32,
        "term": 7,
        "image_bytes": 512,
        "max_image_bytes": 1024,
        "storage_encrypted": True,
        "reason": SECRET,
        "queue": {"queued": 3},
    }
    return {
        "captured_utc": datetime.now(UTC).isoformat(),
        "nodes": [
            {**node, "node": "B", "role": "standby", "revision": 3, "digest": "b" * 64},
            {**node, "node": "A", "role": "primary", "revision": 5, "digest": "a" * 64},
        ],
    }


def test_node_counters_and_staleness(root: Path) -> None:
    data = _samples()
    _write(root / "nodes.json", data)
    with _desk(root) as desk:
        result = operations(desk, root)
        assert result["node_status"] == "已接入"
        assert [row["lag"] for row in result["nodes"]] == [0, 2]
        assert result["nodes"][0]["queued"] == 3
        assert any("落后 2" in msg for msg in result["alerts"])
        assert SECRET not in json.dumps(result, ensure_ascii=False)
        data["captured_utc"] = (datetime.now(UTC) - timedelta(minutes=8)).isoformat()
        data["nodes"][0].update(revision=5, image_bytes=1000, role="primary")
        _write(root / "nodes.json", data)
        result = operations(desk, root)
        assert result["node_status"] == "已过期"
        for warning in ("摘要不一致", "90%", "唯一主节点", "5 分钟"):
            assert any(warning in msg for msg in result["alerts"])


def test_isolated_real_node_status_without_network(root: Path) -> None:
    def offline(*args: Any, **kwargs: Any) -> Row:
        raise AssertionError("测试不应建立连接")

    folder = root / "standby"
    folder.mkdir()
    node = Node(folder, "c" * 32, "B", offline)
    _write(
        root / "nodes.json",
        {"captured_utc": datetime.now(UTC).isoformat(), "nodes": [node.status()]},
    )
    with _desk(root) as desk:
        result = operations(desk, root)
        assert result["nodes"][0]["lag"] is None
        assert result["nodes"][0]["queued"] is None
        assert any("隔离" in msg for msg in result["alerts"])


@pytest.mark.parametrize(
    "field,value",
    [
        ("cluster", "b" * 32),
        ("node", "A"),
        ("revision", True),
        ("max_image_bytes", 1),
        ("term", -2),
        ("role", SECRET),
    ],
)
def test_reject_bad_node_metadata(root: Path, field: str, value: Any) -> None:
    data = _samples()
    data["nodes"][0][field] = value
    _write(root / "nodes.json", data)
    with _desk(root) as desk:
        result = operations(desk, root)
        assert result["node_status"] == "核验失败" and not result["nodes"]
        assert SECRET not in json.dumps(result, ensure_ascii=False)


def test_refuse_links_duplicate_fields_and_huge_material(root: Path) -> None:
    material = root / "nodes.json"
    with _desk(root) as desk:
        for data in (b'{"nodes":[],"nodes":[]}', b"x" * 65537):
            material.write_bytes(data)
            assert operations(desk, root)["node_status"] == "核验失败"
        _write(material, _samples())
        (root / "hardlink").hardlink_to(material)
        assert operations(desk, root)["node_status"] == "核验失败"
