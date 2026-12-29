"""单个登录会话的本地日程。外层提供时钟和鉴权回调，本模块不启动线程、不保存凭据。"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable
from datetime import datetime, timedelta
from threading import Lock
from typing import Any

type Data = dict[str, Any]
_OPS = {"auditor": "schedule-audit", "maker": "statements", "reviewer": "statements"}
_AUDIT_LIMITS = {"limit": 100, "due_days": 365, "sample_limit": 100}
_RETRY_MINUTES = 5


def _options(config: Data, op: str) -> tuple[str, int, Data]:
    if set(config) - {"enabled", "time", "retries", "config"}:
        raise ValueError("调度字段无效")
    when = config.get("time", "")
    if not isinstance(when, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", when):
        raise ValueError("请指定每日执行的本地时间 HH:MM")
    retries = config.get("retries", 2)
    if type(retries) is not int or not 0 <= retries <= 3:
        raise ValueError("重试次数应为 0 至 3 的整数")
    params = config.get("config", {})
    allowed = _AUDIT_LIMITS if op == "schedule-audit" else {}
    if not isinstance(params, dict) or params.keys() - allowed.keys():
        raise ValueError("不支持的调度参数")
    for name, value in params.items():
        if type(value) is not int or not 0 <= value <= allowed[name]:
            raise ValueError("调度参数超出范围")
    return when, retries, dict(params)


class Scheduler:
    """每个会话最多绑定一个角色。只执行到点的当天任务，补跑不追溯以前的日期。"""

    def __init__(self, callback: Callable[[str, Data], Data]):
        self._callback = callback
        self._lock = Lock()
        self._enabled = False
        self._role = ""
        self._time = ""
        self._params: Data = {}
        self._retries = 2
        self._state = "waiting"
        self._day = ""
        self._attempts = 0
        self._next: datetime | None = None
        self._history: deque[Data] = deque(maxlen=20)

    def configure(self, role: str, config: Data) -> Data:
        """role 必须由会话提供。关闭不取消已开始的回调，重配不重置当日已执行标记。"""
        if not isinstance(role, str) or role not in _OPS:
            raise PermissionError("该角色不能使用调度")
        if not isinstance(config, dict) or type(config.get("enabled")) is not bool:
            raise ValueError("请显式指定 enabled 布尔开关")
        enabled = config["enabled"]
        if not enabled and config.keys() != {"enabled"}:
            raise ValueError("关闭调度只需 enabled")
        with self._lock:
            if self._role and self._role != role:
                raise PermissionError("调度不能切换会话身份")
            if enabled:
                if self._state == "running":
                    raise ValueError("任务执行中，暂不能重配")
                self._time, self._retries, self._params = _options(config, _OPS[role])
                if self._state == "retry" and self._attempts > self._retries:
                    self._state = "failed"
                    self._next = None
            self._role = role
            self._enabled = enabled
            return self._status()

    def _status(self) -> Data:
        return {
            "enabled": self._enabled,
            "time": self._time,
            "op": _OPS.get(self._role, ""),
            "retries": self._retries,
            "retry_minutes": _RETRY_MINUTES,
            "running": self._state == "running",
            "day": self._day,
            "attempts": self._attempts,
            "state": self._state if self._enabled else "disabled",
            "next_retry": self._next.isoformat() if self._enabled and self._next else None,
            "history": [dict(entry) for entry in self._history],
        }

    def status(self) -> Data:
        with self._lock:
            return self._status()

    def tick(self, now: datetime) -> None:
        """传入本地时钟。锁内认领任务，锁外执行；同日时钟回拨不重复执行。"""
        clock = now.replace(tzinfo=None)
        today = clock.date().isoformat()
        hhmm = f"{clock.hour:02d}:{clock.minute:02d}"
        with self._lock:
            if not self._enabled or self._state == "running" or today < self._day:
                return
            if today != self._day:
                self._day = today
                self._attempts = 0
                self._state = "waiting"
                self._next = None
            if self._state in ("succeeded", "failed") or hhmm < self._time:
                return
            if self._next and clock < self._next:
                return
            previous = clock.date().replace(day=1) - timedelta(days=1)
            month = previous.isoformat()[:7]
            op = _OPS[self._role]
            payload = {"day": today, "start": month, "end": month, "config": dict(self._params)}
            self._state = "running"
            self._next = None
            self._attempts += 1
        success = False
        try:
            result = self._callback(op, payload)
            success = (
                isinstance(result, dict)
                and result.get("ok", True) is True
                and not result.get("error")
            )
        except Exception:
            # 不记录异常文本、回调结果或请求负载，避免凭据和业务内容进入调度状态。
            success = False
        finally:
            with self._lock:
                self._state = "succeeded" if success else "failed"
                # 重试不能挤占次日的排期。
                if (
                    not success
                    and self._enabled
                    and self._attempts <= self._retries
                    and clock.hour * 60 + clock.minute + _RETRY_MINUTES < 24 * 60
                ):
                    self._next = clock + timedelta(minutes=_RETRY_MINUTES)
                    self._state = "retry"
                self._history.append(
                    {
                        "day": today,
                        "time": hhmm,
                        "op": op,
                        "start": month,
                        "end": month,
                        "attempt": self._attempts,
                        "state": self._state,
                        "message": "执行成功"
                        if success
                        else "执行失败，请检查会话权限与业务配置。",
                    }
                )
