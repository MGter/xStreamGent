"""会话日志读写锁：POSIX 追加取共享锁，Windows 追加与封存取独占锁。"""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path

from xsgent.winconsole import win_lock_file, win_unlock_file


@contextlib.contextmanager
def hold_io_lock(path: Path, *, exclusive: bool, blocking: bool) -> Iterator[bool]:
    """在 ``path`` 上加锁并 yield 是否拿到锁（非阻塞取不到时为 False）。

    POSIX 用 ``fcntl.flock`` 的共享/独占锁；Windows 用 Win32 ``LockFileEx``，
    支持真正的阻塞等待与共享/独占锁（避免 ``msvcrt.LK_LOCK`` 的 10 秒硬超时）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        locked = acquire_io_lock(fd, exclusive=exclusive, blocking=blocking)
        try:
            yield locked
        finally:
            if locked:
                with contextlib.suppress(OSError):
                    _release(fd)
    finally:
        os.close(fd)


def acquire_io_lock(fd: int, *, exclusive: bool, blocking: bool) -> bool:
    """Acquire an already securely opened descriptor; caller owns its lifetime."""
    try:
        if sys.platform == "win32":
            return win_lock_file(fd, exclusive=exclusive, blocking=blocking)
        import fcntl

        flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if not blocking:
            flags |= fcntl.LOCK_NB
        fcntl.flock(fd, flags)
    except OSError:
        return False
    return True


def _release(fd: int) -> None:
    if sys.platform == "win32":
        win_unlock_file(fd)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)
