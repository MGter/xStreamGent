"""Private, process-leased Web audit files. Never scan the shared OS temp root.

Automatic orphan recovery is deliberately Linux-only: on other platforms,
unknown process identity is not evidence of death. Normal cleanup still works.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import stat
import sys
from pathlib import Path
from typing import Any

from xsgent.agent.storage.locks import acquire_io_lock
from xsgent.paths import xsgent_home

_LOG = logging.getLogger(__name__)
_ROOT_NAME = "audit-export-leases-v1"
_MARKER = ".owner.json"
_LOCK = ".lease"
_ENTRY = re.compile(r"export-[0-9a-f]{32}\Z")
_MAX_ENTRIES = 1024
_MAX_MARKER = 2048


def audit_temp_root() -> Path:
    # Windows custom data roots may be shared; use the current user profile.
    parent = Path.home() / "AppData" / "Local" / "xsgent" if os.name == "nt" else xsgent_home()
    return parent.absolute() / _ROOT_NAME


def is_private_audit_directory(path: Path) -> bool:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        return False
    return os.name != "posix" or (info.st_uid == os.getuid() and not info.st_mode & 0o077)


def ensure_private_audit_root(root: Path) -> None:
    # Reject symlink/reparse roots rather than trusting their targets.
    if root.resolve() != root.absolute():
        raise OSError("unsafe audit temporary root")
    root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    parent_info = root.parent.lstat()
    if (
        not stat.S_ISDIR(parent_info.st_mode)
        or getattr(parent_info, "st_file_attributes", 0) & 0x400
        or (
            os.name == "posix"
            and (parent_info.st_uid != os.getuid() or parent_info.st_mode & 0o022)
        )
    ):
        raise OSError("unsafe audit temporary root")
    root.mkdir(mode=0o700, exist_ok=True)
    if not is_private_audit_directory(root) or root.resolve() != root.absolute():
        raise OSError("unsafe audit temporary root")


def _linux_identity() -> dict[str, str] | None:
    if sys.platform != "linux":
        return None
    try:
        return {
            "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "pidns": os.readlink("/proc/self/ns/pid"),
        }
    except OSError:
        return None


def _dead(pid: int) -> bool:
    # Only ESRCH in the same boot/PID namespace is evidence; PID reuse,
    # permission errors and platforms without a verified probe preserve files.
    if sys.platform != "linux" or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def open_private_audit_file(path: Path, *, create: bool = False) -> int:
    flags = os.O_RDWR if create else os.O_RDONLY
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    before = None
    if not create:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode):
            raise OSError("unsafe lease record")
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & 0x400
            or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))
            or (before is not None and (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino))
        ):
            raise OSError("unsafe lease record")
    except BaseException:
        os.close(fd)
        raise
    return fd


class AuditTempLease:
    """Own the exclusive lease continuously until normal cleanup or process exit."""

    def __init__(self, root: Path | None = None) -> None:
        root = root or audit_temp_root()
        ensure_private_audit_root(root)
        path = root / ("export-" + secrets.token_hex(16))
        path.mkdir(mode=0o700)
        self.name = str(path)
        self._fd: int | None = None
        try:
            self._fd = open_private_audit_file(path / _LOCK, create=True)
            if not acquire_io_lock(self._fd, exclusive=True, blocking=False):
                raise OSError("cannot acquire audit temporary lease")
            identity = _linux_identity()
            payload = json.dumps(
                {"version": 1, "entry": path.name, "pid": os.getpid(), "identity": identity}
            ).encode()
            fd = open_private_audit_file(path / ".owner.new", create=True)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(path / ".owner.new", path / _MARKER)
        except BaseException:
            self.cleanup()
            raise

    async def run_worker(self, fn: Any, *args: Any, on_cancel: Any = None, **kwargs: Any) -> Any:
        """Drain cancelled requests before releasing the write lease and busy flag."""
        worker = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            if on_cancel is not None:
                on_cancel()
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not worker.cancelled():
                worker.exception()
            raise

    def cleanup(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            # On Windows a locked open file cannot be removed. Only this owner
            # cleans on Windows; recovery is disabled there.
            if os.name == "nt":
                os.close(fd)
                fd = -1
            shutil.rmtree(self.name)
        except OSError:
            _LOG.warning("Could not clean owned audit temporary directory")
        finally:
            if fd >= 0:
                os.close(fd)


def cleanup_orphan_audit_temp_dirs(base_dir: Path | None = None) -> int:
    """Recover only positively identified dead leases in the private root."""
    root = base_dir or audit_temp_root()
    identity = _linux_identity()
    if not identity or not shutil.rmtree.avoids_symlink_attacks:
        _LOG.debug("Audit orphan recovery skipped: process identity or safe removal unavailable")
        return 0
    try:
        parent_info = root.parent.lstat()
        if (
            not is_private_audit_directory(root)
            or root.resolve() != root.absolute()
            or parent_info.st_uid != os.getuid()
            or parent_info.st_mode & 0o022
        ):
            return 0
        removed = 0
        with os.scandir(root) as entries:
            for index, entry in enumerate(entries):
                if index >= _MAX_ENTRIES:
                    _LOG.warning("Audit orphan scan capped; remaining directories preserved")
                    break
                if not _ENTRY.fullmatch(entry.name):
                    continue
                path = Path(entry.path)
                try:
                    if not is_private_audit_directory(path):
                        continue
                    fd = open_private_audit_file(path / _LOCK)
                    try:
                        if not acquire_io_lock(fd, exclusive=True, blocking=False):
                            continue
                        marker_fd = open_private_audit_file(path / _MARKER)
                        with os.fdopen(marker_fd, "rb") as handle:
                            raw = handle.read(_MAX_MARKER + 1)
                        if len(raw) > _MAX_MARKER:
                            continue
                        marker = json.loads(raw)
                        if (
                            not isinstance(marker, dict)
                            or marker.get("version") != 1
                            or marker.get("entry") != path.name
                            or marker.get("identity") != identity
                            or type(marker.get("pid")) is not int
                            or not _dead(marker["pid"])
                        ):
                            continue

                        # A staged export may contain one owner-private tree of
                        # numbered redacted members, or the atomic archive-ready
                        # directory. Refuse unknown trees, links and hardlinks.
                        def regular(item: os.DirEntry[str]) -> bool:
                            info = item.stat(follow_symlinks=False)
                            return stat.S_ISREG(info.st_mode) and info.st_nlink == 1

                        def safe_entry(item: os.DirEntry[str]) -> bool:
                            if regular(item):
                                return True
                            transient = item.name == "archive-ready" or re.fullmatch(
                                r"\.audit-redacted-[a-z0-9_]+", item.name
                            )
                            if not transient or not is_private_audit_directory(Path(item.path)):
                                return False
                            with os.scandir(item.path) as members:
                                return all(
                                    regular(member)
                                    and (
                                        member.name in ("audit.zip", "archive.json")
                                        if item.name == "archive-ready"
                                        else member.name.isascii() and member.name.isdigit()
                                    )
                                    for member in members
                                )

                        with os.scandir(path) as contents:
                            safe = all(
                                i < 16 and safe_entry(item) for i, item in enumerate(contents)
                            )
                        if safe:
                            shutil.rmtree(path)
                            removed += 1
                    finally:
                        os.close(fd)
                except (OSError, ValueError, TypeError):
                    _LOG.debug("Preserved unverified audit temporary directory")
        return removed
    except OSError:
        return 0
