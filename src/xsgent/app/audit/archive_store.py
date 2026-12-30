"""Private, completed audit archives; process files remain in audit temp leases."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from xsgent.agent.storage.locks import acquire_io_lock
from xsgent.app.audit import temp_lease
from xsgent.app.audit.temp_lease import (
    ensure_private_audit_root,
    is_private_audit_directory,
    open_private_audit_file,
)

_ARCHIVE_ID = re.compile(r"[0-9a-f]{32}\Z")


def audit_archive_root() -> Path:
    return temp_lease.audit_temp_root().parent / "audit-archives-v1"


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    fd = open_private_audit_file(path)
    with os.fdopen(fd, "rb") as handle:
        while block := handle.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


class AuditArchiveStore:
    """Atomic publication, immutable ZIPs and explicit owner deletion.

    Never persist raw source identifiers, paths or selection/rule text. Stage
    inside the existing process lease so crashes before commit are recoverable.
    """

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or audit_archive_root()

    def _path(self, archive_id: str) -> Path:
        if not isinstance(archive_id, str) or not _ARCHIVE_ID.fullmatch(archive_id):
            raise ValueError("invalid archive identifier")
        ensure_private_audit_root(self.root)
        path = self.root / archive_id
        if path.exists() and (
            not is_private_audit_directory(path) or path.resolve() != path.absolute()
        ):
            raise OSError("unsafe archive directory")
        return path

    def publish(
        self,
        archive_id: str,
        zip_path: Path,
        *,
        content_mode: str,
        redact_profile: str,
        session_count: int,
        hits: int,
        rules_revision: str,
    ) -> dict[str, Any]:
        target = self._path(archive_id)
        if target.exists():
            raise FileExistsError("archive already exists")
        # Both roots are under the same protected parent. Publish only by
        # directory rename after the ZIP and metadata are fully written.
        stage = zip_path.parent / "archive-ready"
        stage.mkdir(mode=0o700)
        ready = stage / "audit.zip"
        os.replace(zip_path, ready)
        with ready.open("r+b") as handle:
            os.fsync(handle.fileno())
        meta = {
            "archiveId": archive_id,
            "createdAt": datetime.now(UTC).isoformat(),
            "content_mode": content_mode,
            "redact_profile": redact_profile,
            "session_count": session_count,
            "size_bytes": ready.stat().st_size,
            "redaction_hits": hits,
            "rulesRevision": rules_revision,
            "sha256": _hash_file(ready),
        }
        fd = os.open(stage / "archive.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(meta, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name == "posix":
            fd = os.open(stage, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        os.rename(stage, target)
        if os.name == "posix":
            # Some filesystems do not support directory fsync. Once rename
            # commits, do not report a false failed job for an existing archive.
            with contextlib.suppress(OSError):
                fd = os.open(self.root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        return meta

    def get(self, archive_id: str) -> dict[str, Any] | None:
        path = self._path(archive_id)
        if not path.exists():
            return None
        fd = open_private_audit_file(path / "archive.json")
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(16 * 1024 + 1)
        if len(raw) > 16 * 1024:
            raise OSError("oversized archive metadata")
        meta = json.loads(raw)
        if (
            not isinstance(meta, dict)
            or meta.get("archiveId") != archive_id
            or meta.get("content_mode") not in ("stats_only", "full_text")
            or meta.get("redact_profile") not in ("strict", "standard")
            or any(
                type(meta.get(k)) is not int or meta[k] < 0
                for k in ("session_count", "size_bytes", "redaction_hits")
            )
            or not isinstance(meta.get("createdAt"), str)
            or not isinstance(meta.get("rulesRevision"), str)
            or not isinstance(meta.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", meta["sha256"])
        ):
            raise OSError("invalid archive metadata")
        fd = open_private_audit_file(path / "audit.zip")
        try:
            if os.fstat(fd).st_size != meta["size_bytes"]:
                raise OSError("archive size mismatch")
        finally:
            os.close(fd)
        return meta

    @staticmethod
    def public_meta(meta: dict[str, Any]) -> dict[str, Any]:
        return {
            k: meta[k]
            for k in (
                "archiveId",
                "createdAt",
                "content_mode",
                "redact_profile",
                "session_count",
                "size_bytes",
                "redaction_hits",
            )
        }

    @classmethod
    def receipt(cls, meta: dict[str, Any]) -> dict[str, Any]:
        return {
            **cls.public_meta(meta),
            "estimated_bytes": meta["size_bytes"],
            "redaction": {"hits": meta["redaction_hits"]},
            "warnings": ["analysis_only", "归档保留生成时的脱敏规则；分享前请复核。"],
        }

    def list(self) -> dict[str, Any]:
        ensure_private_audit_root(self.root)
        archives = []
        unavailable: list[dict[str, str]] = []
        for entry in self.root.iterdir():
            if not _ARCHIVE_ID.fullmatch(entry.name):
                continue
            try:
                if (meta := self.get(entry.name)) is not None:
                    archives.append(self.public_meta(meta))
            except (OSError, ValueError, TypeError):
                unavailable.append({"archiveId": entry.name, "status": "unreadable"})
        archives.sort(key=lambda m: m["createdAt"], reverse=True)
        return {
            "archives": archives,
            "unavailable_count": len(unavailable),
            "unavailable": unavailable,
        }

    def acquire_access(self, *, exclusive: bool) -> int:
        """Cross-process archive access lease, held until response completion.

        The lock is outside archive directories so Windows can remove a closed
        archive while the exclusive lease remains held.
        """
        ensure_private_audit_root(self.root)
        lock_path = self.root / ".archive-ops.lock"
        try:
            fd = open_private_audit_file(lock_path, create=True)
        except FileExistsError:
            fd = open_private_audit_file(lock_path)
        try:
            if not acquire_io_lock(fd, exclusive=exclusive, blocking=False):
                raise BlockingIOError("archive access busy")
            return fd
        except BaseException:
            os.close(fd)
            raise

    def verified_path(self, archive_id: str, meta: dict[str, Any]) -> Path:
        path = self._path(archive_id) / "audit.zip"
        if _hash_file(path) != meta["sha256"]:
            raise OSError("archive integrity mismatch")
        return path

    def delete(self, archive_id: str) -> bool:
        lock = self.acquire_access(exclusive=True)
        try:
            path = self._path(archive_id)
            if not path.exists():
                return False
            # Refuse unfamiliar members, links or other filesystem objects.
            if not {entry.name for entry in path.iterdir()} <= {"audit.zip", "archive.json"}:
                raise OSError("unexpected archive contents")
            for child in path.iterdir():
                fd = open_private_audit_file(child)
                os.close(fd)
            # Commit user-authorized deletion by moving it into a process lease.
            # If the process dies while cleaning, orphan recovery knows this
            # exact staging structure; no undeclared completed archives are lost.
            lease = temp_lease.AuditTempLease()
            try:
                os.rename(path, Path(lease.name) / "archive-ready")
            finally:
                lease.cleanup()
            return True
        finally:
            os.close(lock)
