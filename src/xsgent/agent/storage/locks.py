"""会话日志读写锁：追加取共享锁，封存取独占锁；跨进程、跨平台。"""

from __future__ import annotations

import contextlib
import os
import sys
from collections.abc import Iterator
from pathlib import Path


@contextlib.contextmanager
def hold_io_lock(path: Path, *, exclusive: bool, blocking: bool) -> Iterator[bool]:
    """在 ``path`` 上加锁并 yield 是否拿到锁（非阻塞取不到时为 False）。

    POSIX 用 ``fcntl.flock`` 的共享/独占锁；Windows 的 msvcrt 只提供独占字节锁，
    退化为独占锁以保证正确性（追加会被串行化，但不会丢数据）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    locked = False
    try:
        locked = _acquire(fd, exclusive=exclusive, blocking=blocking)
        try:
            yield locked
        finally:
            if locked:
                with contextlib.suppress(OSError):
                    _release(fd)
    finally:
        os.close(fd)


def _acquire(fd: int, *, exclusive: bool, blocking: bool) -> bool:
    try:
        if sys.platform == "win32":
            import msvcrt

            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, mode, 1)
        else:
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
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)
