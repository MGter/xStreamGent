"""封存清单（manifest）数据结构、原子读写与段明文缓存。"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from xsgent.agent.storage.types import StorageError

MANIFEST_VERSION = 1
MANIFEST_NAME = "manifest.json"
ARCHIVE_SUBDIR = "archive"
PENDING_HEAD_BYTES = 64  # 待截前缀签名取前多少字节
SEGMENT_CACHE_MAX_BYTES = 16 * 1024 * 1024


class ManifestError(StorageError):
    """封存清单缺失字段、格式非法或内容不一致。"""


def now_iso() -> str:
    """当前本地时间的 ISO 字符串，带时区偏移与毫秒精度。"""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


@dataclass(slots=True)
class SegmentEntry:
    """一个不可变封存段的元数据。"""

    file: str  # 相对 archive 目录的文件名
    codec: str
    plain_bytes: int
    compressed_bytes: int
    plain_sha256: str
    events: int
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "codec": self.codec,
            "plain_bytes": self.plain_bytes,
            "compressed_bytes": self.compressed_bytes,
            "plain_sha256": self.plain_sha256,
            "events": self.events,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> SegmentEntry:
        if not isinstance(data, dict):
            raise ManifestError("封存段条目必须是对象")
        try:
            file = data["file"]
            codec = data["codec"]
            plain_bytes = int(data["plain_bytes"])
            compressed_bytes = int(data["compressed_bytes"])
            plain_sha256 = data["plain_sha256"]
            events = int(data.get("events", 0))
            created_at = str(data.get("created_at", ""))
        except (KeyError, TypeError, ValueError) as exc:
            raise ManifestError(f"封存段条目字段非法：{exc}") from exc
        if (
            not isinstance(file, str)
            or not file
            or "/" in file
            or "\\" in file
            or file.endswith(".")
        ):
            raise ManifestError(f"封存段文件名不合法：{file!r}")
        if codec not in ("raw", "gzip", "zstd"):
            raise ManifestError(f"封存段 codec 不合法：{codec!r}")
        if plain_bytes < 0 or compressed_bytes < 0:
            raise ManifestError("封存段字节数不能为负")
        if not isinstance(plain_sha256, str) or not plain_sha256:
            raise ManifestError("封存段缺少 plain_sha256")
        return cls(
            file=file,
            codec=codec,
            plain_bytes=plain_bytes,
            compressed_bytes=compressed_bytes,
            plain_sha256=plain_sha256,
            events=events,
            created_at=created_at,
        )


@dataclass(slots=True)
class LogManifest:
    """单个会话的逻辑流封存清单。"""

    session_id: str
    sealed_bytes: int = 0
    active_base: int = 0
    pending_head_sha256: str = ""
    segments: list[SegmentEntry] = field(default_factory=list)
    summaries: dict[str, dict[str, Any]] = field(default_factory=dict)
    updated_at: str = ""

    def put_summary(self, key: str, version: int, covered_bytes: int, data: dict[str, Any]) -> None:
        """写入一个摘要快照；同版本旧快照覆盖更多时保留旧快照。"""
        existing = self.summaries.get(key)
        if isinstance(existing, dict):
            old_version = existing.get("v")
            old_covered = existing.get("covered_bytes")
            if (
                old_version == version
                and isinstance(old_covered, int)
                and not isinstance(old_covered, bool)
                and old_covered > covered_bytes
            ):
                return
        self.summaries[key] = {
            "v": version,
            "covered_bytes": covered_bytes,
            "data": data,
        }

    @property
    def has_pending_trim(self) -> bool:
        """清单已提交封存、但活跃文件前缀可能尚未截掉。"""
        return self.active_base < self.sealed_bytes

    def to_dict(self) -> dict[str, Any]:
        return {
            "v": MANIFEST_VERSION,
            "session_id": self.session_id,
            "sealed_bytes": self.sealed_bytes,
            "active_base": self.active_base,
            "pending_head_sha256": self.pending_head_sha256,
            "segments": [seg.to_dict() for seg in self.segments],
            "summaries": self.summaries,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, session_id: str, data: Any) -> LogManifest:
        if not isinstance(data, dict):
            raise ManifestError("封存清单必须是对象")
        if data.get("v") != MANIFEST_VERSION:
            raise ManifestError(f"不支持的封存清单版本：{data.get('v')!r}")
        if data.get("session_id") != session_id:
            raise ManifestError("封存清单的 session_id 与文件名不一致")
        try:
            sealed_bytes = int(data.get("sealed_bytes", 0))
            active_base = int(data.get("active_base", 0))
        except (TypeError, ValueError) as exc:
            raise ManifestError(f"封存清单偏移字段非法：{exc}") from exc
        raw_segments = data.get("segments", [])
        if not isinstance(raw_segments, list):
            raise ManifestError("封存清单 segments 必须是数组")
        segments = [SegmentEntry.from_dict(item) for item in raw_segments]
        total = sum(seg.plain_bytes for seg in segments)
        if total != sealed_bytes:
            raise ManifestError(f"封存段明文总字节 {total} 与 sealed_bytes {sealed_bytes} 不一致")
        if sealed_bytes < 0 or active_base < 0 or active_base > sealed_bytes:
            raise ManifestError("封存清单偏移越界")
        pending = data.get("pending_head_sha256", "")
        if not isinstance(pending, str):
            raise ManifestError("pending_head_sha256 必须是字符串")
        if active_base < sealed_bytes and not pending:
            raise ManifestError("存在待截前缀但缺少 pending_head_sha256")
        summaries: dict[str, dict[str, Any]] = {}
        raw_summaries = data.get("summaries", {})
        if isinstance(raw_summaries, dict):
            for key, item in raw_summaries.items():
                if not isinstance(key, str) or not isinstance(item, dict):
                    continue
                version = item.get("v")
                covered = item.get("covered_bytes")
                payload = item.get("data")
                if isinstance(version, bool) or not isinstance(version, int):
                    continue
                if isinstance(covered, bool) or not isinstance(covered, int):
                    continue
                if covered < 0 or covered > sealed_bytes or not isinstance(payload, dict):
                    continue
                summaries[key] = {"v": version, "covered_bytes": covered, "data": payload}
        return cls(
            session_id=session_id,
            sealed_bytes=sealed_bytes,
            active_base=active_base,
            pending_head_sha256=pending,
            segments=segments,
            summaries=summaries,
            updated_at=str(data.get("updated_at", "")),
        )


def archive_dir(directory: Path, session_id: str) -> Path:
    return directory / session_id / ARCHIVE_SUBDIR


def manifest_path(directory: Path, session_id: str) -> Path:
    return archive_dir(directory, session_id) / MANIFEST_NAME


def load_manifest(directory: Path, session_id: str) -> LogManifest | None:
    """读取封存清单；不存在返回 None，损坏抛 ManifestError。"""
    path = manifest_path(directory, session_id)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ManifestError(f"无法读取封存清单 {path}：{exc}") from exc
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise ManifestError(f"封存清单损坏（非法 JSON）：{path}") from exc
    return LogManifest.from_dict(session_id, payload)


def fsync_directory(path: Path) -> None:
    """尽力 fsync 目录项（Windows 不支持打开目录，忽略失败）。"""
    if os.name == "nt":
        return
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_file_durable(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    """把 bytes 原子写入 ``path``：同目录临时文件 + fsync + os.replace。"""
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        # Windows CRT text mode translates LF bytes to CRLF even in compressed
        # segments written with os.write. These are byte-exact, hashed data.
        fd = os.open(
            tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), mode
        )
        try:
            written = 0
            while written < len(data):
                written += os.write(fd, data[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_path, path)
        fsync_directory(path.parent)
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()


def save_manifest(directory: Path, session_id: str, manifest: LogManifest) -> None:
    """原子提交封存清单。"""
    path = manifest_path(directory, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(manifest.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    write_file_durable(path, data)


class SegmentPlainCache:
    """进程内已解压段明文 LRU 缓存（按段文件路径 + mtime + size 校验）。"""

    def __init__(self, max_bytes: int = SEGMENT_CACHE_MAX_BYTES) -> None:
        self._max_bytes = max_bytes
        self._lock = threading.Lock()
        self._items: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
        self._total = 0

    def get(self, key: tuple[str, int, int]) -> bytes | None:
        with self._lock:
            value = self._items.get(key)
            if value is not None:
                self._items.move_to_end(key)
            return value

    def put(self, key: tuple[str, int, int], value: bytes) -> None:
        if len(value) > self._max_bytes:
            return
        with self._lock:
            old = self._items.pop(key, None)
            if old is not None:
                self._total -= len(old)
            self._items[key] = value
            self._total += len(value)
            while self._total > self._max_bytes and self._items:
                _, evicted = self._items.popitem(last=False)
                self._total -= len(evicted)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._total = 0


segment_cache = SegmentPlainCache()
