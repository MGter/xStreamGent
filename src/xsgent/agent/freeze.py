"""会话级 Freezing（暂停/恢复）控制器。

支持在不终止会话上下文与状态的前提下，协作式暂停一个活跃会话：
1. 在回合循环边界与工具执行边界通过 `asyncio.Event` 挂起。
2. 在 POSIX 平台对已登记的运行中子进程组发送 `SIGSTOP` / `SIGCONT` 实现进程级冻结与恢复。
3. 累计冻结时长（`total_frozen_seconds`），供请求超时预算扣除冻结期，防止解冻瞬间误判超时。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import threading
import time
from typing import Any

_WIN_PROCESS_SUSPEND_RESUME = 0x0800


def _win_suspend_resume(pid: int, *, suspend: bool) -> bool:
    """Windows 下通过 ntdll NtSuspendProcess/NtResumeProcess 暂停或恢复子进程。"""
    if pid <= 0 or os.name != "nt":
        return False
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32  # pyright: ignore[reportAttributeAccessIssue]
        ntdll = ctypes.windll.ntdll  # pyright: ignore[reportAttributeAccessIssue]
        handle = kernel32.OpenProcess(_WIN_PROCESS_SUSPEND_RESUME, False, int(pid))
        if not handle:
            return False
        try:
            fn = ntdll.NtSuspendProcess if suspend else ntdll.NtResumeProcess
            return int(fn(handle)) == 0
        finally:
            kernel32.CloseHandle(handle)
    except (AttributeError, OSError):
        return False


def _signal_pid(pid: int, sig: int) -> None:
    """向子进程组（失败时回退单进程）发送暂停/恢复信号，忽略已退出或无权限进程。"""
    if pid <= 0 or os.name != "posix":
        return
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.kill(pid, sig)


def _pause_pid(pid: int) -> None:
    if os.name == "nt":
        _win_suspend_resume(pid, suspend=True)
    elif hasattr(signal, "SIGSTOP"):
        _signal_pid(pid, signal.SIGSTOP)


def _resume_pid(pid: int) -> None:
    if os.name == "nt":
        _win_suspend_resume(pid, suspend=False)
    elif hasattr(signal, "SIGCONT"):
        _signal_pid(pid, signal.SIGCONT)


class SessionFreezeController:
    """单个会话的冻结/恢复状态机。"""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self._lock = threading.Lock()
        self._frozen = False
        self._reason = ""
        self._frozen_since: float | None = None
        self._total_frozen_seconds = 0.0
        self._tracked_pids: set[int] = set()
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    @property
    def is_frozen(self) -> bool:
        with self._lock:
            return self._frozen

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    @property
    def total_frozen_seconds(self) -> float:
        with self._lock:
            extra = (
                max(0.0, time.monotonic() - self._frozen_since)
                if self._frozen and self._frozen_since is not None
                else 0.0
            )
            return self._total_frozen_seconds + extra

    def register_pid(self, pid: int) -> None:
        """登记会话下正在执行的子进程 PID；若会话已处于冻结态则立即暂停该进程。"""
        if pid <= 0:
            return
        should_stop = False
        with self._lock:
            self._tracked_pids.add(pid)
            should_stop = self._frozen
        if should_stop:
            _pause_pid(pid)

    def unregister_pid(self, pid: int) -> None:
        with self._lock:
            self._tracked_pids.discard(pid)

    def freeze(self, reason: str = "") -> bool:
        """冻结会话；若原本未冻结返回 True，已冻结返回 False。"""
        pids: list[int] = []
        with self._lock:
            if self._frozen:
                if reason:
                    self._reason = reason
                return False
            self._frozen = True
            self._reason = reason.strip()
            self._frozen_since = time.monotonic()
            pids = list(self._tracked_pids)
        for pid in pids:
            _pause_pid(pid)
        return True

    def unfreeze(self) -> float:
        """解冻会话并唤醒所有等待协程；返回本次冻结持续秒数。"""
        pids: list[int] = []
        waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
        duration = 0.0
        with self._lock:
            if not self._frozen:
                return 0.0
            self._frozen = False
            if self._frozen_since is not None:
                duration = max(0.0, time.monotonic() - self._frozen_since)
                self._total_frozen_seconds += duration
            self._frozen_since = None
            self._reason = ""
            pids = list(self._tracked_pids)
            waiters = list(self._waiters)
            self._waiters.clear()
        for pid in pids:
            _resume_pid(pid)
        for loop, ev in waiters:
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(ev.set)
        return duration

    async def wait_if_frozen(self) -> float:
        """若当前处于冻结状态，挂起协程直到解冻，并返回等待秒数。"""
        loop = asyncio.get_running_loop()
        event: asyncio.Event | None = None
        with self._lock:
            if not self._frozen:
                return 0.0
            event = asyncio.Event()
            self._waiters.append((loop, event))
        started = time.monotonic()
        try:
            await event.wait()
        finally:
            with self._lock:
                self._waiters = [w for w in self._waiters if w[1] is not event]
        return max(0.0, time.monotonic() - started)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            extra = (
                max(0.0, time.monotonic() - self._frozen_since)
                if self._frozen and self._frozen_since is not None
                else 0.0
            )
            return {
                "session_id": self.session_id,
                "frozen": self._frozen,
                "reason": self._reason,
                "frozen_seconds": round(self._total_frozen_seconds + extra, 3),
                "tracked_pids": len(self._tracked_pids),
            }


class SessionFreezeRegistry:
    """进程内全局会话冻结注册表。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._controllers: dict[str, SessionFreezeController] = {}

    def get_or_create(self, session_id: str) -> SessionFreezeController:
        with self._lock:
            ctl = self._controllers.get(session_id)
            if ctl is None:
                ctl = SessionFreezeController(session_id)
                self._controllers[session_id] = ctl
            return ctl

    def get(self, session_id: str) -> SessionFreezeController | None:
        with self._lock:
            return self._controllers.get(session_id)

    def freeze(self, session_id: str, reason: str = "") -> dict[str, Any]:
        ctl = self.get_or_create(session_id)
        changed = ctl.freeze(reason=reason)
        return {**ctl.snapshot(), "changed": changed}

    def unfreeze(self, session_id: str) -> dict[str, Any]:
        ctl = self.get(session_id)
        if ctl is None:
            return {
                "session_id": session_id,
                "frozen": False,
                "reason": "",
                "frozen_seconds": 0.0,
                "tracked_pids": 0,
                "changed": False,
                "resumed_after_seconds": 0.0,
            }
        duration = ctl.unfreeze()
        return {
            **ctl.snapshot(),
            "changed": duration > 0.0,
            "resumed_after_seconds": round(duration, 3),
        }

    def is_frozen(self, session_id: str) -> bool:
        ctl = self.get(session_id)
        return ctl.is_frozen if ctl is not None else False

    def list_frozen(self) -> list[dict[str, Any]]:
        with self._lock:
            ctls = list(self._controllers.values())
        return [c.snapshot() for c in ctls if c.is_frozen]


DEFAULT_FREEZE_REGISTRY = SessionFreezeRegistry()
