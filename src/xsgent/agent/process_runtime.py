"""跨平台子进程输出解码与进程树终止薄封装（XP-02，仅标准库）。

集中承接前后台命令、工具链 runner 与远端辅助共用的子进程终止与解码逻辑，
避免在各模块重复复制 ``_decode`` / ``_terminate_process_tree``。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections.abc import Callable

from xsgent.agent.text_codec import windows_oem_encoding
from xsgent.winconsole import IS_WINDOWS, hidden_window_kwargs


def decode_process_output(
    data: bytes | None,
    *,
    is_windows: bool | None = None,
    oem_encoding_fn: Callable[[], str] = windows_oem_encoding,
) -> str:
    """将子进程输出解码为文本；Windows 先试整段 UTF-8，失败时按行边界逐行 UTF-8 → OEM 回退。"""
    if not data:
        return ""
    win = IS_WINDOWS if is_windows is None else is_windows
    if win:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            oem_enc = oem_encoding_fn()
            parts: list[str] = []
            for raw_line in data.splitlines(keepends=True):
                try:
                    parts.append(raw_line.decode("utf-8"))
                except UnicodeDecodeError:
                    parts.append(raw_line.decode(oem_enc, errors="replace"))
            return "".join(parts)
    return data.decode("utf-8", errors="replace")


async def terminate_process_tree(
    proc: asyncio.subprocess.Process,
    *,
    is_windows: bool | None = None,
) -> None:
    """终止子进程及其派生进程树；进程已退出时静默忽略。"""
    win = IS_WINDOWS if is_windows is None else is_windows
    if win:
        if proc.returncode is not None:
            return
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/PID",
                str(proc.pid),
                "/T",
                "/F",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                **hidden_window_kwargs(),
            )
            await asyncio.wait_for(killer.wait(), timeout=5)
        except (OSError, TimeoutError):
            pass
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        return
    # POSIX leader 可能已退出，但组内子进程仍持有输出管道。
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)
