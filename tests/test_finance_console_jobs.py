"""模拟本地时钟，调度器无外部网络和持久化配置依赖。"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event

import pytest

from warden_agent.finance.assurance_tools import scheduled_audit
from warden_agent.finance.console_jobs import Data, Scheduler
from warden_agent.finance.workflow import init_book, open_payroll

_START = datetime(2027, 1, 1, 9, 0)
_CONFIG: Data = {"enabled": True, "time": "09:00"}


@pytest.mark.parametrize(
    "role,op", [("maker", "statements"), ("reviewer", "statements"), ("auditor", "schedule-audit")]
)
def test_disabled_by_default_and_previous_full_month(role: str, op: str) -> None:
    calls: list[tuple[str, Data]] = []

    def callback(name: str, body: Data) -> Data:
        calls.append((name, body))
        return {"report": "raw result must stay private"}

    timer = Scheduler(callback)
    assert not timer.status()["enabled"] and timer.status()["state"] == "disabled"
    timer.tick(_START)
    assert not calls
    setup = timer.configure(role, _CONFIG)
    assert setup["op"] == op and setup["state"] == "waiting"
    timer.tick(_START - timedelta(seconds=1))
    assert not calls
    timer.tick(_START)
    timer.tick(_START)
    timer.tick(_START + timedelta(hours=6))
    timer.tick(_START - timedelta(days=1))
    assert calls == [
        (op, {"start": "2026-12", "end": "2026-12", "day": "2027-01-01", "config": {}})
    ]
    status = timer.status()
    assert status["state"] == "succeeded" and status["attempts"] == 1
    assert "raw result" not in json.dumps(status)
    status["history"][0]["state"] = "modified"
    assert timer.status()["history"][0]["state"] == "succeeded"
    timer.configure(role, {"enabled": False})
    timer.configure(role, {"enabled": True, "time": "08:00"})
    timer.tick(_START)
    assert len(calls) == 1
    timer.tick(datetime(2028, 3, 1, 9, 30, tzinfo=UTC))
    assert calls[-1][1]["start"] == "2028-02" and len(calls) == 2


def test_bounded_redacted_retries_and_new_day() -> None:
    def callback(op: str, body: Data) -> Data:
        raise RuntimeError("password=fake-secret")

    timer = Scheduler(callback)
    timer.configure("auditor", _CONFIG)
    timer.tick(_START)
    status = timer.status()
    assert status["state"] == "retry" and status["next_retry"] == "2027-01-01T09:05:00"
    timer.tick(_START + timedelta(minutes=4, seconds=59))
    assert timer.status()["attempts"] == 1
    for minute in (5, 10, 15, 20):
        timer.tick(_START + timedelta(minutes=minute))
    status = timer.status()
    assert status["attempts"] == 3 and status["state"] == "failed" and not status["next_retry"]
    assert [e["state"] for e in status["history"]] == ["retry", "retry", "failed"]
    assert "fake-secret" not in json.dumps(status)
    timer.configure("auditor", _CONFIG)
    timer.tick(_START + timedelta(hours=2))
    assert len(timer.status()["history"]) == 3
    timer.tick(_START + timedelta(days=1))
    assert timer.status()["attempts"] == 1


def test_callback_error_response_then_recovery_and_isolated_options() -> None:
    inputs: list[int] = []

    def callback(op: str, body: Data) -> Data:
        inputs.append(body["config"].pop("limit"))
        return {"ok": False, "error": "private database detail"} if len(inputs) == 1 else {}

    timer = Scheduler(callback)
    cfg = {"limit": 3, "due_days": 5, "sample_limit": 1}
    timer.configure("auditor", {**_CONFIG, "config": cfg})
    cfg["limit"] = 77
    for offset in (0, 5, 10):
        timer.tick(_START + timedelta(minutes=offset))
    assert inputs == [3, 3] and timer.status()["state"] == "succeeded"
    assert "private" not in json.dumps(timer.status())


def test_inflight_does_not_block_status_or_launch_second_callback() -> None:
    started = Event()
    release = Event()

    def callback(op: str, body: Data) -> Data:
        started.set()
        release.wait(timeout=5)
        raise ValueError("private")

    timer = Scheduler(callback)
    timer.configure("reviewer", _CONFIG)
    with ThreadPoolExecutor(max_workers=6) as pool:
        running = pool.submit(timer.tick, _START)
        try:
            assert started.wait(timeout=3)
            list(pool.map(timer.tick, [_START] * 16))
            state = timer.status()
            assert state["running"] and state["attempts"] == 1 and not state["history"]
            with pytest.raises(ValueError, match="执行中"):
                timer.configure("reviewer", _CONFIG)
            assert not timer.configure("reviewer", {"enabled": False})["enabled"]
        finally:
            release.set()
        running.result(timeout=3)
    timer.tick(_START + timedelta(minutes=8))
    status = timer.status()
    assert status["state"] == "disabled" and not status["running"] and not status["next_retry"]
    assert len(status["history"]) == 1


def test_day_boundary_and_rolling_history_limit() -> None:
    timer = Scheduler(lambda op, b: {"ok": False})
    timer.configure("maker", {"enabled": True, "time": "23:56"})
    base = _START.replace(hour=23, minute=56)
    for offset in range(24):
        timer.tick(base + timedelta(days=offset))
    result = timer.status()
    assert result["state"] == "failed" and result["next_retry"] is None
    assert len(result["history"]) == 20 and result["history"][0]["day"] == "2027-01-05"
    with pytest.raises(PermissionError):
        timer.configure("auditor", _CONFIG)


@pytest.mark.parametrize(
    "config",
    [
        {},
        {"enabled": 1},
        {"enabled": True},
        {"enabled": True, "time": "9:02"},
        {"enabled": True, "time": "24:00"},
        {"enabled": True, "time": "00:60"},
        {**_CONFIG, "role": "auditor"},
        {**_CONFIG, "op": "schedule-audit"},
        {**_CONFIG, "retries": True},
        {**_CONFIG, "retries": 4},
        {**_CONFIG, "retries": -1},
        {**_CONFIG, "config": {"limit": 3}},
        {**_CONFIG, "config": {"password": "bad"}},
        {"enabled": False, "token": "bad"},
    ],
)
def test_reject_implicit_or_privileged_configuration(config: Data) -> None:
    timer = Scheduler(lambda op, b: {})
    with pytest.raises(ValueError):
        timer.configure("maker", config)
    with pytest.raises(PermissionError):
        timer.configure("anonymous", _CONFIG)
    with pytest.raises(ValueError):
        timer.configure("auditor", {**_CONFIG, "config": {"limit": False}})
    assert timer.status()["state"] == "disabled"


def test_session_restart_uses_book_idempotency(tmp_path: Path) -> None:
    db = tmp_path / "test.db"
    keys = tmp_path / "keys"
    init_book(db, "demo", keys, "甲", "乙", "丙")
    reports: list[Data] = []

    def run(op: str, body: Data) -> Data:
        assert op == "schedule-audit"
        with open_payroll(db, "demo", keys / "auditor.key") as desk:
            report = scheduled_audit(desk, **body)
        reports.append(report)
        return report

    for _ in range(2):
        timer = Scheduler(run)
        timer.configure("auditor", _CONFIG)
        timer.tick(_START)
        assert timer.status()["state"] == "succeeded"
    assert [r["重复"] for r in reports] == [False, True]
    assert reports[0]["档案序号"] == reports[1]["档案序号"]
