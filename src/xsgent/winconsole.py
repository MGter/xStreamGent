"""Windows 子进程控制台窗口处理（L0，仅标准库）。

桌面端 ``xSgent.exe`` 是 GUI 子系统、没有控制台；直接派生控制台程序（git、rg、cmd、
python 等）时，Windows 会为每个子进程新建一个可见控制台，界面上表现为黑框反复闪现。

处理分两层：
- ``ensure_hidden_console()``：给后台服务进程分配一个隐藏控制台，之后派生的控制台
  子进程默认继承它，不再各自弹窗；
- ``hidden_window_kwargs()``：给子进程调用显式传 ``CREATE_NO_WINDOW``，即使父进程
  没有可用控制台也不会弹窗（非 Windows 返回空字典，调用方直接 ``**`` 展开）。
"""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0
CREATE_NEW_PROCESS_GROUP = (
    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if IS_WINDOWS else 0
)

_STD_HANDLES = (-10, -11, -12)  # STD_INPUT_HANDLE / STD_OUTPUT_HANDLE / STD_ERROR_HANDLE
_ATTACH_PARENT_PROCESS = 0xFFFFFFFF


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
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)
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

    invalid_handle = ctypes.c_void_p(-1).value

    def valid(handle: int | None) -> bool:
        return handle not in (None, 0, -1, invalid_handle)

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
