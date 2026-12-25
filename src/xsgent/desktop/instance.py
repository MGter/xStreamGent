"""单实例与唤起已有窗口（Windows 命名互斥量 + 命名事件）。

第一次启动拿到互斥量成为主实例；之后再双击图标，新进程设置命名事件后立即退出，主实例的
监听线程收到事件就把隐藏的窗口重新显示出来。非 Windows 平台退化为“永远单实例直通”。
"""

from __future__ import annotations

import contextlib
import ctypes
import sys
import threading
import time
from typing import Any

_MUTEX_NAME = r"Local\xsgent-desktop-mutex"
_EVENT_NAME = r"Local\xsgent-desktop-show"
_ERROR_ALREADY_EXISTS = 183
_EVENT_MODIFY_STATE = 0x0002
_WAIT_OBJECT_0 = 0x0


class SingleInstance:
    """保证同一会话只跑一个桌面壳；``acquire()`` 返回 False 表示已有主实例。"""

    def __init__(self, *, mutex_name: str = _MUTEX_NAME, event_name: str = _EVENT_NAME) -> None:
        self._mutex_name = mutex_name
        self._event_name = event_name
        self._kernel32: Any = None
        self._mutex: Any = None
        self._event: Any = None
        self._lock = threading.Lock()

    def _load(self) -> Any:
        """惰性加载 kernel32 并声明用到的函数签名（只在 Windows 上调用）。"""
        if self._kernel32 is None:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
            kernel32.CreateEventW.restype = ctypes.c_void_p
            kernel32.CreateEventW.argtypes = (
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_wchar_p,
            )
            kernel32.OpenEventW.restype = ctypes.c_void_p
            kernel32.OpenEventW.argtypes = (ctypes.c_uint, ctypes.c_int, ctypes.c_wchar_p)
            kernel32.SetEvent.restype = ctypes.c_int
            kernel32.SetEvent.argtypes = (ctypes.c_void_p,)
            kernel32.WaitForSingleObject.restype = ctypes.c_uint
            kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint)
            kernel32.CloseHandle.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
            self._kernel32 = kernel32
        return self._kernel32

    def acquire(self) -> bool:
        """尝试成为主实例。返回 False 时调用方应 ``signal_show()`` 后退出。"""
        if sys.platform != "win32":
            return True
        with self._lock:
            if self._mutex is not None:
                return True
            kernel32 = self._load()
            ctypes.set_last_error(0)
            handle = kernel32.CreateMutexW(None, False, self._mutex_name)
            if not handle:
                # 拿不到互斥量（极少见）：宁可当前进程直接跑，也别打不开
                return True
            if ctypes.get_last_error() == _ERROR_ALREADY_EXISTS:
                kernel32.CloseHandle(handle)
                return False
            self._mutex = handle
            event = kernel32.CreateEventW(None, False, False, self._event_name)
            if event:
                self._event = event
            return True

    def signal_show(self, *, attempts: int = 15, delay: float = 0.1) -> bool:
        """副实例调用：通知主实例把窗口显示出来。"""
        if sys.platform != "win32":
            return False
        kernel32 = self._load()
        for _ in range(max(1, attempts)):
            handle = kernel32.OpenEventW(_EVENT_MODIFY_STATE, False, self._event_name)
            if handle:
                try:
                    return bool(kernel32.SetEvent(handle))
                finally:
                    kernel32.CloseHandle(handle)
            time.sleep(delay)
        return False

    def wait_for_show(self, timeout_ms: int) -> bool:
        """主实例的监听线程调用：阻塞至多 ``timeout_ms`` 毫秒，看是否有唤起窗口的信号。"""
        with self._lock:
            event = self._event
        if event is None:
            time.sleep(max(0, timeout_ms) / 1000)
            return False
        return bool(self._load().WaitForSingleObject(event, max(0, timeout_ms)) == _WAIT_OBJECT_0)

    def drain_show(self) -> None:
        """首次显示已处理启动期间的唤起请求，消费待处理的自动重置事件。"""
        with self._lock:
            if self._event is not None:
                self._load().WaitForSingleObject(self._event, 0)

    def close(self) -> None:
        """释放命名对象（主实例退出时调用）。"""
        if sys.platform != "win32":
            return
        with self._lock:
            kernel32 = self._load()
            for attr in ("_event", "_mutex"):
                handle = getattr(self, attr)
                if handle is not None:
                    with contextlib.suppress(Exception):
                        kernel32.CloseHandle(handle)
                    setattr(self, attr, None)
