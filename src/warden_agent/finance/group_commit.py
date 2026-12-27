"""进程内有界单写者。回调负责事务和提交，队列不重放已交付的请求。"""

from collections import deque
from collections.abc import Callable
from concurrent.futures import Future
from copy import copy
from threading import TIMEOUT_MAX, Condition, Thread, current_thread
from time import monotonic
from types import TracebackType
from typing import Self


class OverloadedError(RuntimeError):
    """等待队列已满，本次请求尚未入队。"""


type _Request[I, O] = tuple[float, I, Future[O]]


def _error(exc: BaseException) -> BaseException:
    # 不让多个等待线程反复抛出同一异常对象并相互污染 traceback。
    try:
        other = copy(exc)
        if isinstance(other, BaseException) and other is not exc:
            return other
    except BaseException:
        pass
    return RuntimeError("批量写入回调失败，无法复制原异常")


class GroupCommit[Input, Output]:
    """capacity 只统计排队请求，另有至多一个在途批次。退出服务前必须 close。"""

    def __init__(
        self,
        process: Callable[[list[Input]], list[Output]],
        *,
        capacity: int = 256,
        batch_size: int = 32,
        window_ms: int = 8,
    ) -> None:
        if not callable(process):
            raise ValueError("批处理函数必须可调用")
        if any(type(n) is not int or n <= 0 for n in (capacity, batch_size)):
            raise ValueError("队列容量与批次大小必须为正整数")
        if type(window_ms) is not int or not 0 <= window_ms <= int(TIMEOUT_MAX * 1000):
            raise ValueError("合批窗口须为有效的非负整数毫秒")
        self._process = process
        self._capacity = capacity
        self._size = min(capacity, batch_size)
        self._window = window_ms / 1000
        self._cv = Condition()
        self._pending: deque[_Request[Input, Output]] = deque()
        self._closed = False
        self._counts = {
            "accepted": 0,
            "rejected": 0,
            "batches": 0,
            "largest": 0,
            "succeeded": 0,
            "failed": 0,
            "inflight": 0,
        }
        self._writer = Thread(target=self._run, name="finance-group-commit", daemon=False)
        self._writer.start()

    def __enter__(self) -> Self:
        with self._cv:
            if self._closed:
                raise RuntimeError("批量写入队列已关闭")
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def submit(self, value: Input) -> Output:
        with self._cv:
            if current_thread() is self._writer:
                self._counts["rejected"] += 1
                raise RuntimeError("写入线程不能重入自己的队列")
            if self._closed:
                self._counts["rejected"] += 1
                raise RuntimeError("批量写入队列已关闭")
            if len(self._pending) >= self._capacity:
                self._counts["rejected"] += 1
                raise OverloadedError("批量写入队列已满，请稍后重试")
            future: Future[Output] = Future()
            self._pending.append((monotonic(), value, future))
            self._counts["accepted"] += 1
            self._cv.notify()
        return future.result()

    def close(self) -> None:
        if current_thread() is self._writer:
            raise RuntimeError("写入线程不能关闭自己的队列")
        with self._cv:
            self._closed = True
            self._cv.notify_all()
        # 其他线程也可能正在关闭，每位调用者都要等到排空。
        self._writer.join()

    def stats(self) -> dict[str, int]:
        with self._cv:
            return {**self._counts, "queued": len(self._pending), "closed": int(self._closed)}

    def _take(self) -> list[_Request[Input, Output]]:
        with self._cv:
            self._cv.wait_for(lambda: self._closed or bool(self._pending))
            if not self._pending:
                return []
            # 按最早入队时间计算截止点，持续提交不会无限延长窗口。
            deadline = self._pending[0][0] + self._window
            while not self._closed and len(self._pending) < self._size:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                self._cv.wait(min(remaining, TIMEOUT_MAX))
            size = min(self._size, len(self._pending))
            self._counts["batches"] += 1
            self._counts["largest"] = max(size, self._counts["largest"])
            self._counts["inflight"] = size
            return [self._pending.popleft() for _ in range(size)]

    def _execute(self, group: list[_Request[Input, Output]]) -> None:
        try:
            output = self._process([value for _, value, _ in group])
            if not isinstance(output, list):
                raise RuntimeError("批处理结果必须是列表")
            results = tuple(output)
            if len(results) != len(group):
                raise RuntimeError("批处理结果数与请求数不一致")
        except BaseException as exc:
            with self._cv:
                self._counts["failed"] += len(group)
                self._counts["inflight"] = 0
            for _, _, future in group:
                future.set_exception(_error(exc))
            return
        with self._cv:
            self._counts["succeeded"] += len(group)
            self._counts["inflight"] = 0
        for request, result in zip(group, results, strict=True):
            request[2].set_result(result)

    def _run(self) -> None:
        while group := self._take():
            self._execute(group)
            del group
