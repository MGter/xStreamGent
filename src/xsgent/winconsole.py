"""Windows 子进程控制台窗口与基础 Win32 进程/文件锁封装（L0，仅标准库）。

桌面端 ``xSgent.exe`` 是 GUI 子系统、没有控制台；直接派生控制台程序（git、rg、cmd、
python 等）时，Windows 会为每个子进程新建一个可见控制台，界面上表现为黑框反复闪现。

处理分两层：
- ``ensure_hidden_console()``：给后台服务进程分配一个隐藏控制台，之后派生的控制台
  子进程默认继承它，不再各自弹窗；
- ``hidden_window_kwargs()``：给子进程调用显式传 ``CREATE_NO_WINDOW``，即使父进程
  没有可用控制台也不会弹窗（非 Windows 返回空字典，调用方直接 ``**`` 展开）。

同时集中提供带显式 ``argtypes`` / ``restype`` 与 ``use_last_error=True`` 的 Win32
进程查询（``win_pid_alive`` / ``win_process_create_time``）与真阻塞文件锁
（``win_lock_file`` / ``win_unlock_file``，基于 ``LockFileEx`` / ``UnlockFileEx``），
避免各模块重复定义不一致的 ctypes 封装或触发 ``msvcrt.LK_LOCK`` 的 10 秒硬超时。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from ctypes import wintypes
from typing import Any

IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0
CREATE_NEW_PROCESS_GROUP = (
    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if IS_WINDOWS else 0
)

_STD_HANDLES = (-10, -11, -12)  # STD_INPUT_HANDLE / STD_OUTPUT_HANDLE / STD_ERROR_HANDLE
_ATTACH_PARENT_PROCESS = 0xFFFFFFFF
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_ERROR_ACCESS_DENIED = 5
_LOCKFILE_FAIL_IMMEDIATELY = 0x00000001
_LOCKFILE_EXCLUSIVE_LOCK = 0x00000002
_INVALID_HANDLE = ctypes.c_void_p(-1).value


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", wintypes.HANDLE),
    ]


_KERNEL32_CACHE: Any = None


def _win_kernel32() -> Any:
    """返回配置好签名的独立 kernel32 WinDLL 实例（仅 Windows 调用）。"""
    global _KERNEL32_CACHE
    if _KERNEL32_CACHE is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.GetProcessTimes.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
            ctypes.POINTER(ctypes.c_uint64),
        )
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.LockFileEx.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_OVERLAPPED),
        )
        kernel32.LockFileEx.restype = wintypes.BOOL
        kernel32.UnlockFileEx.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(_OVERLAPPED),
        )
        kernel32.UnlockFileEx.restype = wintypes.BOOL
        _KERNEL32_CACHE = kernel32
    return _KERNEL32_CACHE


def win_pid_alive(pid: int) -> bool:
    """Windows 下查询 PID 是否存活；``ERROR_ACCESS_DENIED`` 视作存在且存活。"""
    if pid <= 0 or os.name != "nt":
        return False
    if pid == os.getpid():
        return True
    kernel32 = _win_kernel32()
    ctypes.set_last_error(0)  # pyright: ignore[reportAttributeAccessIssue]
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle or handle == _INVALID_HANDLE:
        return int(ctypes.get_last_error()) == _ERROR_ACCESS_DENIED  # pyright: ignore[reportAttributeAccessIssue]
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return int(code.value) == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def win_process_create_time(pid: int) -> int | None:
    """Windows 下读取进程创建时间（FILETIME 64 位整数），用于防 PID 复用误杀。"""
    if pid <= 0 or os.name != "nt":
        return None
    kernel32 = _win_kernel32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle or handle == _INVALID_HANDLE:
        return None
    try:
        times = [ctypes.c_uint64() for _ in range(4)]
        if kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return int(times[0].value)
    finally:
        kernel32.CloseHandle(handle)
    return None


def win_lock_file(fd: int, *, exclusive: bool, blocking: bool) -> bool:
    """Windows 下通过 ``LockFileEx`` 对文件首字节加共享/独占锁（无 10 秒硬超时）。"""
    if os.name != "nt":
        return False
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)  # pyright: ignore[reportAttributeAccessIssue]
    flags = 0
    if exclusive:
        flags |= _LOCKFILE_EXCLUSIVE_LOCK
    if not blocking:
        flags |= _LOCKFILE_FAIL_IMMEDIATELY
    overlapped = _OVERLAPPED()
    kernel32 = _win_kernel32()
    ctypes.set_last_error(0)  # pyright: ignore[reportAttributeAccessIssue]
    return bool(kernel32.LockFileEx(handle, flags, 0, 1, 0, ctypes.byref(overlapped)))


def win_unlock_file(fd: int) -> None:
    """Windows 下通过 ``UnlockFileEx`` 释放文件首字节锁。"""
    if os.name != "nt":
        return
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)  # pyright: ignore[reportAttributeAccessIssue]
    overlapped = _OVERLAPPED()
    _win_kernel32().UnlockFileEx(handle, 0, 1, 0, ctypes.byref(overlapped))


def hidden_window_kwargs(*, new_process_group: bool = False) -> dict[str, Any]:
    """``subprocess``/``asyncio.create_subprocess_*`` 隐藏控制台窗口的参数。

    ``new_process_group=True`` 同时启用 ``CREATE_NEW_PROCESS_GROUP``（Windows 上用于
    隔离 Ctrl+C 与整棵进程树终止）；POSIX 返回空字典，由调用方自行处理进程组。
    """
    if not IS_WINDOWS or not CREATE_NO_WINDOW:
        return {}
    flags = CREATE_NO_WINDOW
    if new_process_group:
        flags |= CREATE_NEW_PROCESS_GROUP
    return {"creationflags": flags}


def ensure_hidden_console() -> None:
    """Windows 无控制台进程分配一个隐藏控制台；已有控制台时不做任何事。

    先尝试附加父进程控制台（避免在终端里重复建控制台），失败再 ``AllocConsole`` 并
    立即隐藏窗口。附加/分配可能替换标准句柄，期间保存并恢复原有重定向句柄。
    """
    if sys.platform != "win32":
        return

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
    user32 = ctypes.WinDLL("user32", use_last_error=True)  # pyright: ignore[reportAttributeAccessIssue]
    kernel32.GetConsoleWindow.restype = wintypes.HWND
    kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
    kernel32.GetStdHandle.restype = wintypes.HANDLE
    kernel32.SetStdHandle.argtypes = [wintypes.DWORD, wintypes.HANDLE]
    kernel32.SetStdHandle.restype = wintypes.BOOL
    kernel32.AttachConsole.argtypes = [wintypes.DWORD]
    kernel32.AttachConsole.restype = wintypes.BOOL
    kernel32.AllocConsole.argtypes = []
    kernel32.AllocConsole.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL

    if kernel32.GetConsoleWindow():
        return

    def valid(handle: int | None) -> bool:
        return handle not in (None, 0, -1, _INVALID_HANDLE)

    saved = [
        (ident, kernel32.GetStdHandle(wintypes.DWORD(ident & 0xFFFFFFFF)))
        for ident in _STD_HANDLES
    ]
    attached = bool(kernel32.AttachConsole(_ATTACH_PARENT_PROCESS))
    if not attached and not kernel32.AllocConsole():
        return
    for ident, handle in saved:
        if valid(handle):
            kernel32.SetStdHandle(wintypes.DWORD(ident & 0xFFFFFFFF), handle)
    if attached:
        return
    window = kernel32.GetConsoleWindow()
    if window:
        user32.ShowWindow(window, 0)  # SW_HIDE


def probe_platform_capabilities() -> dict[str, object]:
    """返回当前运行环境的结构化平台能力诊断（仅标准库，不触发副作用）。"""
    import importlib.util
    import platform
    import shutil

    return {
        "os_name": os.name,
        "sys_platform": sys.platform,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python_version": platform.python_version(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "is_windows": IS_WINDOWS,
        "conpty_available": importlib.util.find_spec("winpty") is not None if IS_WINDOWS else None,
        "powershell": shutil.which("pwsh") or shutil.which("powershell") if IS_WINDOWS else None,
    }
