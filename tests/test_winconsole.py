"""Windows 子进程控制台窗口隐藏参数测试。"""

from __future__ import annotations

import os

from xsgent import winconsole


def test_hidden_window_kwargs_only_windows() -> None:
    """Windows 返回 CREATE_NO_WINDOW；其他平台返回空字典，可直接展开。"""
    kwargs = winconsole.hidden_window_kwargs()
    if os.name == "nt":
        assert kwargs["creationflags"] & winconsole.CREATE_NO_WINDOW
    else:
        assert kwargs == {}


def test_hidden_window_kwargs_new_process_group() -> None:
    """需要独立进程组时同时带 CREATE_NEW_PROCESS_GROUP，仍保留隐藏窗口。"""
    kwargs = winconsole.hidden_window_kwargs(new_process_group=True)
    if os.name == "nt":
        flags = kwargs["creationflags"]
        assert flags & winconsole.CREATE_NO_WINDOW
        assert flags & winconsole.CREATE_NEW_PROCESS_GROUP
    else:
        assert kwargs == {}
