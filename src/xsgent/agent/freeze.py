"""会话级 Freezing（暂停/恢复）控制器。

支持在不终止会话上下文与状态的前提下，协作式暂停一个活跃会话及其所有子代理分支：
1. 在回合循环边界与工具执行边界通过 ``asyncio.Event`` 挂起（主 Agent 与子 Agent 同步生效）。
2. 在 POSIX 平台对已登记的运行中子进程组发送 ``SIGSTOP`` / ``SIGCONT``，在 Windows 平台
   对已登记进程及其子进程树调用 ``NtSuspendProcess`` / ``NtResumeProcess`` 实现进程级冻结与恢复。
3. 累计冻结时长（``total_frozen_seconds``），供请求超时预算扣除冻结期，防止解冻瞬间误判超时。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any

_WIN_PROCESS_SUSPEND_RESUME = 0x0800
_TH32CS_SNAPPROCESS = 0x00000002

# 当前协程所属的会话 ID（主会话或子代理会话）；供 tools/background 自动登记子进程 PID
CURRENT_FREEZE_SESSION_ID: ContextVar[str | None] = ContextVar(
    "xsgent_freeze_session_id", default=None
)


_WIN_FREEZE_APIS: tuple[Any, Any] | None = None


def _win_freeze_apis() -> tuple[Any, Any]:
    """惰性加载带显式 64 位安全签名的 kernel32 与 ntdll（避免全局 windll 污染与 HANDLE 截断）。"""
    global _WIN_FREEZE_APIS
    if _WIN_FREEZE_APIS is None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
        ntdll = ctypes.WinDLL("ntdll", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
        kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
        kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        kernel32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
        kernel32.Process32FirstW.restype = wintypes.BOOL
        kernel32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.c_void_p)
        kernel32.Process32NextW.restype = wintypes.BOOL
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        ntdll.NtSuspendProcess.argtypes = (wintypes.HANDLE,)
        ntdll.NtSuspendProcess.restype = ctypes.c_long
        ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)
        ntdll.NtResumeProcess.restype = ctypes.c_long
        _WIN_FREEZE_APIS = (kernel32, ntdll)
    return _WIN_FREEZE_APIS


def _win_descendant_pids(root_pid: int) -> list[int]:
    """Windows 下遍历指定 PID 的所有后代进程（先子后父或 BFS），失败时退回空列表。"""
    if root_pid <= 0 or os.name != "nt":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        class _ProcessEntry32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        kernel32, _ = _win_freeze_apis()
        invalid_handle = ctypes.c_void_p(-1).value
        snap = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
        if not snap or snap in (-1, invalid_handle):
            return []
        children_by_parent: dict[int, list[int]] = {}
        try:
            entry = _ProcessEntry32W()
            entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                pid = int(entry.th32ProcessID)
                ppid = int(entry.th32ParentProcessID)
                if pid > 0 and ppid > 0 and pid != ppid:
                    children_by_parent.setdefault(ppid, []).append(pid)
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)

        result: list[int] = []
        queue: list[int] = list(children_by_parent.get(root_pid, ()))
        seen: set[int] = {root_pid}
        while queue:
            cur = queue.pop(0)
            if cur in seen:
                continue
            seen.add(cur)
            result.append(cur)
            queue.extend(children_by_parent.get(cur, ()))
        return result
    except (AttributeError, OSError, ValueError):
        return []


def _win_suspend_resume_single(pid: int, *, suspend: bool) -> bool:
    """Windows 下对单个 PID 调用 ntdll NtSuspendProcess / NtResumeProcess。"""
    if pid <= 0 or os.name != "nt":
        return False
    try:
        import ctypes

        kernel32, ntdll = _win_freeze_apis()
        invalid_handle = ctypes.c_void_p(-1).value
        handle = kernel32.OpenProcess(_WIN_PROCESS_SUSPEND_RESUME, False, int(pid))
        if not handle or handle in (-1, invalid_handle):
            return False
        try:
            fn = ntdll.NtSuspendProcess if suspend else ntdll.NtResumeProcess
            return int(fn(handle)) == 0
        finally:
            kernel32.CloseHandle(handle)
    except (AttributeError, OSError):
        return False


def _win_suspend_resume(pid: int, *, suspend: bool) -> bool:
    """Windows 下暂停或恢复子进程及其后代进程树。"""
    if pid <= 0 or os.name != "nt":
        return False
    descendants = _win_descendant_pids(pid)
    # 暂停时先冻父再冻子（防继续派生），恢复时先醒子再醒父
    targets = [pid, *descendants] if suspend else [*reversed(descendants), pid]
    ok = False
    for target in targets:
        if _win_suspend_resume_single(target, suspend=suspend):
            ok = True
    return ok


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


FreezeListener = Callable[[str, dict[str, Any]], None]


class SessionFreezeRegistry:
    """进程内全局会话冻结注册表（支持父子会话级联冻结与状态变更监听）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._controllers: dict[str, SessionFreezeController] = {}
        self._children: dict[str, set[str]] = {}
        self._parents: dict[str, str] = {}
        self._listeners: list[FreezeListener] = []

    def add_listener(self, listener: FreezeListener) -> None:
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def remove_listener(self, listener: FreezeListener) -> None:
        with self._lock:
            self._listeners = [cb for cb in self._listeners if cb is not listener]

    def _notify(self, session_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            with contextlib.suppress(Exception):
                cb(session_id, dict(payload))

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

    def link_child(self, parent_session_id: str, child_session_id: str) -> None:
        """登记子代理会话归属；若父会话已处于冻结态，子会话立即同步冻结。"""
        if not parent_session_id or not child_session_id or parent_session_id == child_session_id:
            return
        parent_reason: str | None = None
        child_ctl: SessionFreezeController | None = None
        with self._lock:
            self._children.setdefault(parent_session_id, set()).add(child_session_id)
            self._parents[child_session_id] = parent_session_id
            parent_ctl = self._controllers.get(parent_session_id)
            if parent_ctl is not None and parent_ctl.is_frozen:
                parent_reason = parent_ctl.reason
                child_ctl = self._controllers.get(child_session_id)
                if child_ctl is None:
                    child_ctl = SessionFreezeController(child_session_id)
                    self._controllers[child_session_id] = child_ctl
        if child_ctl is not None and parent_reason is not None:
            child_ctl.freeze(reason=parent_reason)

    def unlink_child(self, parent_session_id: str, child_session_id: str) -> None:
        """解除子代理会话归属；若子会话仍在等待解冻则先唤醒，避免退出时悬空。"""
        child_ctl: SessionFreezeController | None = None
        with self._lock:
            kids = self._children.get(parent_session_id)
            if kids is not None:
                kids.discard(child_session_id)
                if not kids:
                    self._children.pop(parent_session_id, None)
            if self._parents.get(child_session_id) == parent_session_id:
                self._parents.pop(child_session_id, None)
            child_ctl = self._controllers.get(child_session_id)
        if child_ctl is not None and child_ctl.is_frozen:
            child_ctl.unfreeze()

    def _descendant_ids(self, session_id: str) -> list[str]:
        with self._lock:
            result: list[str] = []
            queue = list(self._children.get(session_id, ()))
            seen = {session_id}
            while queue:
                cur = queue.pop(0)
                if cur in seen:
                    continue
                seen.add(cur)
                result.append(cur)
                queue.extend(self._children.get(cur, ()))
            return result

    def register_pid(self, session_id: str | None, pid: int) -> None:
        """向指定会话（缺省取当前协程上下文会话）登记子进程 PID。"""
        sid = session_id or CURRENT_FREEZE_SESSION_ID.get()
        if not sid or pid <= 0:
            return
        ctl = self.get_or_create(sid)
        ctl.register_pid(pid)

    def unregister_pid(self, session_id: str | None, pid: int) -> None:
        """注销已结束的子进程 PID。"""
        sid = session_id or CURRENT_FREEZE_SESSION_ID.get()
        if not sid or pid <= 0:
            return
        ctl = self.get(sid)
        if ctl is not None:
            ctl.unregister_pid(pid)

    def snapshot(self, session_id: str) -> dict[str, Any]:
        ctl = self.get(session_id)
        descendants = self._descendant_ids(session_id)
        child_pids = 0
        frozen_children = 0
        for cid in descendants:
            cctl = self.get(cid)
            if cctl is None:
                continue
            csnap = cctl.snapshot()
            child_pids += int(csnap.get("tracked_pids") or 0)
            if csnap.get("frozen"):
                frozen_children += 1
        if ctl is None:
            return {
                "session_id": session_id,
                "frozen": False,
                "reason": "",
                "frozen_seconds": 0.0,
                "tracked_pids": child_pids,
                "child_sessions": len(descendants),
                "frozen_children": frozen_children,
            }
        snap = ctl.snapshot()
        snap["tracked_pids"] = int(snap.get("tracked_pids") or 0) + child_pids
        snap["child_sessions"] = len(descendants)
        snap["frozen_children"] = frozen_children
        return snap

    def freeze(self, session_id: str, reason: str = "") -> dict[str, Any]:
        ctl = self.get_or_create(session_id)
        changed = ctl.freeze(reason=reason)
        for cid in self._descendant_ids(session_id):
            cctl = self.get_or_create(cid)
            if cctl.freeze(reason=reason):
                changed = True
        payload = {**self.snapshot(session_id), "changed": changed}
        self._notify(session_id, payload)
        return payload

    def unfreeze(self, session_id: str) -> dict[str, Any]:
        ctl = self.get(session_id)
        descendants = self._descendant_ids(session_id)
        duration = ctl.unfreeze() if ctl is not None else 0.0
        child_changed = False
        for cid in descendants:
            cctl = self.get(cid)
            if cctl is not None and cctl.unfreeze() > 0.0:
                child_changed = True
        changed = duration > 0.0 or child_changed
        payload = {
            **self.snapshot(session_id),
            "changed": changed,
            "resumed_after_seconds": round(duration, 3),
        }
        self._notify(session_id, payload)
        return payload

    def is_frozen(self, session_id: str) -> bool:
        ctl = self.get(session_id)
        return ctl.is_frozen if ctl is not None else False

    def list_frozen(self) -> list[dict[str, Any]]:
        with self._lock:
            ctls = list(self._controllers.values())
        return [c.snapshot() for c in ctls if c.is_frozen]


DEFAULT_FREEZE_REGISTRY = SessionFreezeRegistry()
