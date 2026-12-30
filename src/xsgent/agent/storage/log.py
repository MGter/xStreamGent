"""会话日志适配层：逻辑明文 JSONL 流 + 按块封存的压缩段。

上层（``SessionStore``、审计、用量扫描、Web 指纹）只通过这里访问会话日志，
不直接读写 ``<id>.jsonl``。物理布局：

- ``<id>.jsonl``：活跃段，始终是完整行的明文 JSONL（热写零压缩开销、多进程 O_APPEND）。
- ``<id>/archive/manifest.json``：封存清单（原子替换）。
- ``<id>/archive/seg-NNNNNN.jsonl.{zst,gz}``：不可变封存段。

所有偏移都是**逻辑明文流**的字节偏移：封存段明文 + 活跃段未封存内容。没有封存段时，
逻辑偏移就是 ``<id>.jsonl`` 的物理偏移，行为与旧实现逐字节一致。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import Any, Protocol

from xsgent.agent.storage import codec as codec_mod
from xsgent.agent.storage.config import load_storage_settings
from xsgent.agent.storage.locks import hold_io_lock
from xsgent.agent.storage.manifest import (
    PENDING_HEAD_BYTES,
    LogManifest,
    SegmentEntry,
    archive_dir,
    load_manifest,
    manifest_path,
    now_iso,
    save_manifest,
    segment_cache,
    write_file_durable,
)
from xsgent.agent.storage.types import (
    TAIL_SIG_BYTES,
    AppendResult,
    FileFingerprint,
    IncrementalRead,
    SealResult,
    StorageError,
    StoredSummary,
)

# 会话 id 只允许字母、数字、下划线和连字符，防止被当作路径拼进文件路径
SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


class SessionLog(Protocol):
    """会话日志存储适配层协议：上层只依赖逻辑明文流与指纹。"""

    directory: Path

    def active_path(self, session_id: str) -> Path:
        """活跃明文段文件路径（兼容既有 ``<id>.jsonl`` 形态）。"""
        ...

    def exists(self, session_id: str) -> bool: ...

    def fingerprint(self, session_id: str) -> FileFingerprint | None:
        """当前磁盘指纹；会话不存在返回 None。"""
        ...

    def logical_size(self, session_id: str) -> int:
        """逻辑明文流的总字节数（用于与 ``synced_offset`` 比较）。"""
        ...

    def append(self, session_id: str, event: dict[str, Any]) -> AppendResult: ...

    def read_from(self, session_id: str, offset: int) -> tuple[bytes, int]:
        """从逻辑偏移读到最后一个完整行的字节块；返回 (字节块, 新偏移)。"""
        ...

    def read_all(self, session_id: str) -> tuple[bytes, int]:
        """读取整条逻辑明文流（只含完整行）。"""
        ...

    def read_range(self, session_id: str, start: int, end: int) -> bytes:
        """读取逻辑明文流的任意字节区间（尾签名校验用）。"""
        ...

    def read_incremental(
        self, session_id: str, offset: int, tail_sig: bytes
    ) -> IncrementalRead | None:
        """尝试从逻辑偏移增量续读；偏移失效或尾签名不匹配时返回 None。"""
        ...

    def iter_lines(self, session_id: str) -> Generator[bytes, None, None]:
        """按逻辑明文流逐行产出事件字节（不含换行符，只产出完整行）。"""
        ...

    def iter_lines_from(self, session_id: str, offset: int) -> Iterator[bytes]:
        """从逻辑偏移（行边界）起逐行产出完整事件字节；跳过之前的所有封存段。"""
        ...

    def read_summary(
        self, session_id: str, key: str, *, version: int | None = None
    ) -> StoredSummary | None:
        """读取清单里的摘要快照；不存在/版本不符/非法返回 None。"""
        ...

    def export_plaintext(self, session_id: str) -> str:
        """把整条会话日志导出为明文 JSONL 文本。"""
        ...

    def delete(self, session_id: str) -> None: ...

    def is_deleted(self, session_id: str) -> bool: ...

    def delete_confirmed(self, session_id: str, expected: FileFingerprint | None) -> None: ...

    def list_files(self, *, strict: bool = False) -> list[tuple[str, FileFingerprint]]: ...

    def list_ids(self) -> list[str]: ...

    def seal_if_needed(
        self,
        session_id: str,
        *,
        force: bool = False,
        blocking: bool | None = None,
        summaries: dict[str, dict[str, Any]] | None = None,
    ) -> SealResult: ...

    def seal_if_massive(
        self, session_id: str, *, summaries: dict[str, dict[str, Any]] | None = None
    ) -> SealResult | None: ...

    def decompress(self, session_id: str) -> int: ...

    def verify(self, session_id: str) -> list[str]: ...


class LocalSessionLog:
    """本地会话目录的日志实现：活跃明文段 + 封存压缩段 + 清单映射。"""

    def __init__(
        self,
        directory: Path,
        *,
        compression: str | None = None,
        seal_bytes: int | None = None,
        seal_hard_bytes: int | None = None,
    ) -> None:
        defaults = load_storage_settings()
        self.directory = directory
        self.compression = compression if compression is not None else defaults.compression
        self.seal_bytes = seal_bytes if seal_bytes is not None else defaults.seal_bytes
        self.seal_hard_bytes = (
            seal_hard_bytes if seal_hard_bytes is not None else defaults.seal_hard_bytes
        )
        if self.seal_bytes <= 0:
            self.seal_bytes = defaults.seal_bytes
        if self.seal_hard_bytes < self.seal_bytes:
            self.seal_hard_bytes = self.seal_bytes

    # ---- 路径与清单辅助 -------------------------------------------------------

    def active_path(self, session_id: str) -> Path:
        return self.directory / f"{session_id}.jsonl"

    def _archive_dir(self, session_id: str) -> Path:
        return archive_dir(self.directory, session_id)

    def _io_lock_path(self, session_id: str) -> Path:
        return self.directory / f"{session_id}.io.lock"

    def _deleted_path(self, session_id: str) -> Path:
        return self.directory / f"{session_id}.deleted"

    def is_deleted(self, session_id: str) -> bool:
        # A zero-content marker is permanent; even a dangling symlink fails closed.
        return os.path.lexists(self._deleted_path(session_id))

    def _manifest(self, session_id: str) -> LogManifest | None:
        if self.is_deleted(session_id):
            return None
        return load_manifest(self.directory, session_id)

    def _manifest_stat(self, session_id: str) -> tuple[int, int, int]:
        try:
            st = manifest_path(self.directory, session_id).stat()
        except OSError:
            return (0, 0, 0)
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def exists(self, session_id: str) -> bool:
        if self.is_deleted(session_id):
            return False
        try:
            if self.active_path(session_id).is_file():
                return True
        except OSError:
            return False
        return any(self._manifest_stat(session_id))

    def fingerprint(self, session_id: str) -> FileFingerprint | None:
        if self.is_deleted(session_id):
            return None
        path = self.active_path(session_id)
        manifest_fields = self._manifest_stat(session_id)
        try:
            st = path.stat()
        except OSError:
            if any(manifest_fields):
                # 活跃文件缺失但封存清单还在：仍可按封存段读取
                return FileFingerprint(
                    mtime_ns=0,
                    size=0,
                    ino=0,
                    mtime=0.0,
                    manifest_mtime_ns=manifest_fields[0],
                    manifest_size=manifest_fields[1],
                    manifest_ino=manifest_fields[2],
                )
            return None
        if not path.is_file():
            return None
        return self._fingerprint_from_stat(session_id, st)

    def _fingerprint_from_stat(self, session_id: str, st: os.stat_result) -> FileFingerprint:
        mm, ms, mi = self._manifest_stat(session_id)
        return FileFingerprint(
            mtime_ns=st.st_mtime_ns,
            size=st.st_size,
            ino=st.st_ino,
            mtime=st.st_mtime,
            manifest_mtime_ns=mm,
            manifest_size=ms,
            manifest_ino=mi,
        )

    def _pending_prefix_len(self, manifest: LogManifest | None) -> int:
        if manifest is None or not manifest.has_pending_trim:
            return 0
        return manifest.sealed_bytes - manifest.active_base

    def _pending_skip_from_bytes(self, manifest: LogManifest | None, head: bytes) -> int:
        """活跃文件是否还带着"已封存但未截掉"的前缀；返回需要跳过的前缀字节数。"""
        prefix_len = self._pending_prefix_len(manifest)
        if prefix_len <= 0 or manifest is None:
            return 0
        n = min(PENDING_HEAD_BYTES, prefix_len)
        if len(head) < n:
            return 0
        digest = hashlib.sha256(head[:n]).hexdigest()
        return prefix_len if digest == manifest.pending_head_sha256 else 0

    def _read_active_head(self, session_id: str) -> bytes:
        try:
            with self.active_path(session_id).open("rb") as fh:
                return fh.read(PENDING_HEAD_BYTES)
        except OSError:
            return b""

    # ---- 目录枚举 -------------------------------------------------------------

    def list_files(self, *, strict: bool = False) -> list[tuple[str, FileFingerprint]]:
        if not self.directory.is_dir():
            return []
        found: list[tuple[str, FileFingerprint]] = []
        seen: set[str] = set()
        try:
            with os.scandir(self.directory) as it:
                for dirent in it:
                    name = dirent.name
                    if name.endswith(".jsonl"):
                        sid = name[:-6]
                    elif strict and SESSION_ID_PATTERN.fullmatch(name):
                        # A sealed log can survive without an active JSONL file.
                        # Deletion must still account for its branch metadata.
                        sid = name
                        try:
                            manifest_path(self.directory, sid).lstat()
                        except (FileNotFoundError, NotADirectoryError):
                            continue
                    else:
                        continue
                    if sid in seen or not SESSION_ID_PATTERN.fullmatch(sid):
                        continue
                    seen.add(sid)
                    if strict and self.is_deleted(sid):
                        continue
                    if strict and any(
                        path.is_symlink() or path.is_junction()
                        for path in (
                            self.active_path(sid),
                            self._archive_dir(sid).parent,
                            self._archive_dir(sid),
                            manifest_path(self.directory, sid),
                        )
                    ):
                        raise StorageError("无法核查包含链接的会话日志")
                    fp = self.fingerprint(sid)
                    if fp is not None:
                        found.append((sid, fp))
                    elif strict and not self.is_deleted(sid):
                        raise StorageError("无法核查会话日志")
        except OSError:
            if strict:
                raise
            return []
        return found

    def list_ids(self) -> list[str]:
        entries = [(fp.mtime, sid) for sid, fp in self.list_files()]
        entries.sort(reverse=True)  # 修改时间新的在前，id 作为同时间的稳定次序
        return [sid for _, sid in entries]

    # ---- 写入 -----------------------------------------------------------------

    def append(self, session_id: str, event: dict[str, Any]) -> AppendResult:
        path = self.active_path(session_id)
        data = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        st_after: os.stat_result | None = None
        # Windows CRT O_APPEND may seek then write on separate handles. Serialize
        # Windows appenders so they cannot overwrite one another's events. POSIX
        # keeps the existing O_APPEND shared-lock behavior.
        with hold_io_lock(
            self._io_lock_path(session_id), exclusive=os.name == "nt", blocking=True
        ) as locked:
            if not locked:
                raise StorageError("无法获取会话日志写锁")
            if self.is_deleted(session_id):
                raise StorageError("会话已删除，禁止追加")
            path.parent.mkdir(parents=True, exist_ok=True)  # 目录不存在就创建
            # JSONL fingerprints/offsets use bytes, not platform text mode.
            fd = os.open(
                path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600
            )
            try:
                written = os.write(fd, data)
                while written < len(data):  # 极少见的部分写：补完剩余字节
                    written += os.write(fd, data[written:])
                with contextlib.suppress(OSError):
                    st_after = os.fstat(fd)
            finally:
                os.close(fd)
        fp = None
        if st_after is not None:
            fp = self._fingerprint_from_stat(session_id, st_after)
        return AppendResult(fingerprint=fp, line_bytes=len(data))

    def delete(self, session_id: str) -> None:
        if self.is_deleted(session_id):
            return
        self.active_path(session_id).unlink(missing_ok=True)
        arch = self._archive_dir(session_id)
        if arch.is_dir():
            shutil.rmtree(arch, ignore_errors=True)
        with contextlib.suppress(OSError):
            self._io_lock_path(session_id).unlink(missing_ok=True)

    def delete_confirmed(self, session_id: str, expected: FileFingerprint | None) -> None:
        """Permanently delete one confirmed log while excluding concurrent append/seal.

        The caller holds the cross-process session lease. Never remove the lock
        inode, workspace or arbitrary per-session directories. A durable marker
        blocks stale Session objects and new ID reuse across process restarts.
        """
        if not SESSION_ID_PATTERN.fullmatch(session_id):
            raise StorageError("会话 ID 不合法")
        with hold_io_lock(self._io_lock_path(session_id), exclusive=True, blocking=False) as locked:
            if not locked:
                raise StorageError("会话日志正在写入或封存，请稍后重试")
            deleted = self.is_deleted(session_id)
            if not deleted:
                current = self.fingerprint(session_id)
                if current is None or expected is None or not current.matches(expected):
                    raise StorageError("会话内容已变化或不存在，请重新确认删除")
            active = self.active_path(session_id)
            archive = self._archive_dir(session_id)
            # Reject redirected storage paths even though these are owned by the
            # harness, so a malformed session cannot delete an unrelated tree.
            for path in (active, archive.parent, archive):
                if path.is_symlink() or path.is_junction():
                    raise StorageError("会话存储路径包含链接，拒绝删除")
            if active.exists() and not active.is_file():
                raise StorageError("会话日志不是普通文件，拒绝删除")
            if archive.exists() and not archive.is_dir():
                raise StorageError("会话封存路径不是目录，拒绝删除")
            if not deleted:
                write_file_durable(self._deleted_path(session_id), b"")
            # Marker first: even an interrupted cleanup cannot resurrect the log.
            # On failure the marker remains and the identical ID may be retried.
            active.unlink(missing_ok=True)
            if archive.is_dir():
                shutil.rmtree(archive)

    # ---- 逻辑流读取 -----------------------------------------------------------

    def logical_size(self, session_id: str) -> int:
        if self.is_deleted(session_id):
            return 0
        manifest = self._manifest(session_id)
        try:
            active_size = self.active_path(session_id).stat().st_size
        except OSError:
            active_size = 0
        if manifest is None:
            return active_size
        skip = self._pending_skip_from_bytes(manifest, self._read_active_head(session_id))
        return manifest.sealed_bytes + max(0, active_size - skip)

    def _segment_plain(self, session_id: str, arch: Path, seg: SegmentEntry) -> bytes:
        path = arch / seg.file
        try:
            st = path.stat()
        except OSError as exc:
            raise StorageError(f"会话 {session_id} 的封存段缺失：{path}") from exc
        key = (str(path), st.st_mtime_ns, st.st_size)
        cached = segment_cache.get(key)
        if (
            cached is not None
            and len(cached) == seg.plain_bytes
            and hashlib.sha256(cached).hexdigest() == seg.plain_sha256
        ):
            return cached
        try:
            with path.open("rb") as fh:
                raw = fh.read(seg.plain_bytes + 1024 * 1024 + 1)
            if len(raw) > seg.plain_bytes + 1024 * 1024:
                raise StorageError("封存段压缩体积异常")
        except OSError as exc:
            raise StorageError(f"无法读取封存段 {path}：{exc}") from exc
        plain = codec_mod.decompress_bytes(raw, seg.codec, expected_size=seg.plain_bytes)
        if len(plain) != seg.plain_bytes:
            raise StorageError(
                f"封存段 {path} 解压长度 {len(plain)} 与清单记录 {seg.plain_bytes} 不一致"
            )
        if hashlib.sha256(plain).hexdigest() != seg.plain_sha256:
            raise StorageError("封存段校验失败")
        segment_cache.put(key, plain)
        return plain

    def _read_active_slice(self, session_id: str, start: int, end: int) -> bytes:
        if end <= start:
            return b""
        try:
            with self.active_path(session_id).open("rb") as fh:
                fh.seek(start)
                return fh.read(end - start)
        except FileNotFoundError:
            return b""

    def _read_sealed_range(
        self, session_id: str, manifest: LogManifest, start: int, end: int
    ) -> bytes:
        arch = self._archive_dir(session_id)
        chunks: list[bytes] = []
        pos = 0
        for seg in manifest.segments:
            seg_start = pos
            seg_end = pos + seg.plain_bytes
            pos = seg_end
            if seg_end <= start:
                continue
            if seg_start >= end:
                break
            plain = self._segment_plain(session_id, arch, seg)
            lo = max(start, seg_start) - seg_start
            hi = min(end, seg_end) - seg_start
            chunks.append(plain[lo:hi])
        return b"".join(chunks)

    def _read_logical_range(self, session_id: str, start: int, end: int) -> bytes:
        if self.is_deleted(session_id) or end <= start or start < 0:
            return b""
        manifest = self._manifest(session_id)
        if manifest is None:
            return self._read_active_slice(session_id, start, end)
        sealed = manifest.sealed_bytes
        chunks: list[bytes] = []
        if start < sealed:
            chunks.append(self._read_sealed_range(session_id, manifest, start, min(end, sealed)))
        if end > sealed:
            skip = 0
            if manifest.has_pending_trim:
                skip = self._pending_skip_from_bytes(manifest, self._read_active_head(session_id))
            active_start = max(start, sealed) - sealed + skip
            active_end = end - sealed + skip
            chunks.append(self._read_active_slice(session_id, active_start, active_end))
        return b"".join(chunks)

    def read_from(self, session_id: str, offset: int) -> tuple[bytes, int]:
        """从逻辑偏移读到最后一个完整行的原始字节；返回 (字节块, 读到的字节位置)。"""
        size = self.logical_size(session_id)
        data = self._read_logical_range(session_id, offset, size)
        cut = data.rfind(b"\n") + 1
        return data[:cut], offset + cut

    def read_all(self, session_id: str) -> tuple[bytes, int]:
        return self.read_from(session_id, 0)

    def read_range(self, session_id: str, start: int, end: int) -> bytes:
        return self._read_logical_range(session_id, start, end)

    def read_incremental(
        self, session_id: str, offset: int, tail_sig: bytes
    ) -> IncrementalRead | None:
        if offset <= 0:
            return None
        size = self.logical_size(session_id)
        if size < offset:
            return None
        if tail_sig:
            if offset < len(tail_sig):
                return None
            if self._read_logical_range(session_id, offset - len(tail_sig), offset) != tail_sig:
                return None
        extra = self._read_logical_range(session_id, offset, size)
        cut = extra.rfind(b"\n") + 1
        data = extra[:cut]
        new_offset = offset + cut
        combined = (tail_sig + data)[-TAIL_SIG_BYTES:]
        return IncrementalRead(data=data, offset=new_offset, tail_sig=combined)

    def _iter_plain_lines(self, path: Path, skip: int) -> Iterator[bytes]:
        """逐行产出完整行字节（不带换行）；写到一半的尾行留给下一次读取。"""
        if not path.is_file():
            return
        with path.open("rb") as fh:
            if skip:
                fh.seek(skip)
            for raw in fh:
                if not raw.endswith(b"\n"):
                    continue
                line = raw[:-1]
                if line.endswith(b"\r"):
                    line = line[:-1]
                yield line

    def iter_lines(self, session_id: str) -> Generator[bytes, None, None]:
        yield from self.iter_lines_from(session_id, 0)

    def iter_lines_from(self, session_id: str, offset: int) -> Iterator[bytes]:
        """从逻辑偏移起逐行产出完整行；offset 必须落在行边界（摘要 covered_bytes）。"""
        if self.is_deleted(session_id):
            return
        if offset < 0:
            offset = 0
        manifest = self._manifest(session_id)
        if manifest is None:
            yield from self._iter_plain_lines(self.active_path(session_id), offset)
            return
        sealed = manifest.sealed_bytes
        arch = self._archive_dir(session_id)
        if offset < sealed:
            pos = 0
            for seg in manifest.segments:
                seg_start = pos
                seg_end = pos + seg.plain_bytes
                pos = seg_end
                if seg_end <= offset:
                    continue
                plain = self._segment_plain(session_id, arch, seg)
                lo = offset - seg_start if offset > seg_start else 0
                yield from plain[lo:].splitlines()
            skip = 0
            if manifest.has_pending_trim:
                skip = self._pending_skip_from_bytes(manifest, self._read_active_head(session_id))
            yield from self._iter_plain_lines(self.active_path(session_id), skip)
            return
        skip = 0
        if manifest.has_pending_trim:
            skip = self._pending_skip_from_bytes(manifest, self._read_active_head(session_id))
        physical = offset - sealed + skip
        yield from self._iter_plain_lines(self.active_path(session_id), physical)

    def read_summary(
        self, session_id: str, key: str, *, version: int | None = None
    ) -> StoredSummary | None:
        try:
            manifest = self._manifest(session_id)
        except StorageError:
            return None
        if manifest is None:
            return None
        item = manifest.summaries.get(key)
        if not isinstance(item, dict):
            return None
        item_version = item.get("v")
        covered = item.get("covered_bytes")
        data = item.get("data")
        if isinstance(item_version, bool) or not isinstance(item_version, int):
            return None
        if isinstance(covered, bool) or not isinstance(covered, int):
            return None
        if covered < 0 or covered > manifest.sealed_bytes or not isinstance(data, dict):
            return None
        if version is not None and item_version != version:
            return None
        return StoredSummary(key=key, version=item_version, covered_bytes=covered, data=data)

    def export_plaintext(self, session_id: str) -> str:
        chunk, _ = self.read_all(session_id)
        return chunk.decode("utf-8", errors="replace")

    # ---- 封存 -----------------------------------------------------------------

    def seal_if_needed(
        self,
        session_id: str,
        *,
        force: bool = False,
        blocking: bool | None = None,
        summaries: dict[str, dict[str, Any]] | None = None,
    ) -> SealResult:
        """活跃段完整行达到阈值时封存为压缩段；force 时跳过阈值检查。"""
        effective = codec_mod.select_codec(self.compression)
        if effective == "raw":
            return SealResult("disabled")
        if not self.exists(session_id):
            return SealResult("empty")
        use_blocking = force if blocking is None else blocking
        with hold_io_lock(
            self._io_lock_path(session_id), exclusive=True, blocking=use_blocking
        ) as locked:
            if not locked:
                return SealResult("busy")
            if self.is_deleted(session_id):
                return SealResult("empty")
            return self._seal_locked(session_id, effective, force=force, summaries=summaries)

    def _apply_summaries(
        self,
        manifest: LogManifest,
        updates: dict[str, dict[str, Any]],
        old_sealed: int,
        prefix: bytes,
    ) -> None:
        """把调用方提供的摘要快照写入清单，并把覆盖偏移对齐到行边界。"""
        new_sealed = manifest.sealed_bytes
        for key, item in updates.items():
            if not isinstance(key, str) or not isinstance(item, dict):
                continue
            version = item.get("v")
            covered = item.get("covered_bytes")
            data = item.get("data")
            if isinstance(version, bool) or not isinstance(version, int):
                continue
            if isinstance(covered, bool) or not isinstance(covered, int):
                continue
            if not isinstance(data, dict):
                continue
            if covered < 0:
                covered = 0
            if covered > new_sealed:
                covered = new_sealed
            if old_sealed < covered < new_sealed:
                delta = covered - old_sealed
                if prefix and delta < len(prefix) and prefix[delta - 1] != 0x0A:
                    cut = prefix.rfind(b"\n", 0, delta) + 1
                    covered = old_sealed + cut
            manifest.put_summary(key, version, covered, data)

    def _seal_locked(
        self,
        session_id: str,
        codec: str,
        *,
        force: bool,
        summaries: dict[str, dict[str, Any]] | None = None,
    ) -> SealResult:
        manifest = self._manifest(session_id) or LogManifest(session_id=session_id)
        active_path = self.active_path(session_id)
        try:
            active_raw = active_path.read_bytes()
        except FileNotFoundError:
            active_raw = b""
        except OSError as exc:
            raise StorageError(f"无法读取活跃会话文件 {active_path}：{exc}") from exc

        old_sealed = manifest.sealed_bytes
        prefix_len = self._pending_prefix_len(manifest)
        skip = 0
        if prefix_len > 0:
            n = min(PENDING_HEAD_BYTES, prefix_len)
            digest = hashlib.sha256(active_raw[:n]).hexdigest() if len(active_raw) >= n else ""
            skip = prefix_len if digest and digest == manifest.pending_head_sha256 else 0
        effective_base = old_sealed
        if manifest.has_pending_trim and skip > 0:
            effective_base = manifest.active_base
        unsealed = active_raw[skip:] if skip else active_raw
        cut = unsealed.rfind(b"\n") + 1
        prefix = unsealed[:cut]
        remain = unsealed[cut:]

        meets_threshold = force or len(prefix) >= self.seal_bytes
        if not meets_threshold:
            if manifest.has_pending_trim:
                self._finalize_active(session_id, manifest, unsealed)
                return SealResult("trimmed", active_bytes=len(unsealed))
            return SealResult("skipped", active_bytes=len(unsealed))
        if not prefix:
            if manifest.has_pending_trim:
                self._finalize_active(session_id, manifest, unsealed)
                return SealResult("trimmed", active_bytes=len(unsealed))
            return SealResult("empty", active_bytes=len(unsealed))

        compressed = codec_mod.compress_bytes(prefix, codec)
        arch = self._archive_dir(session_id)
        arch.mkdir(parents=True, exist_ok=True)
        seq = len(manifest.segments) + 1
        seg_name = f"seg-{seq:06d}{codec_mod.segment_suffix(codec)}"
        created_at = now_iso()
        write_file_durable(arch / seg_name, compressed)

        manifest.segments.append(
            SegmentEntry(
                file=seg_name,
                codec=codec,
                plain_bytes=len(prefix),
                compressed_bytes=len(compressed),
                plain_sha256=hashlib.sha256(prefix).hexdigest(),
                events=prefix.count(b"\n"),
                created_at=created_at,
            )
        )
        manifest.sealed_bytes = old_sealed + len(prefix)
        manifest.active_base = effective_base
        pending_len = manifest.sealed_bytes - manifest.active_base
        head_n = min(PENDING_HEAD_BYTES, pending_len)
        manifest.pending_head_sha256 = hashlib.sha256(active_raw[:head_n]).hexdigest()
        if summaries:
            self._apply_summaries(manifest, summaries, old_sealed, prefix)
        manifest.updated_at = created_at
        save_manifest(self.directory, session_id, manifest)

        # 原子截掉活跃文件里的已封存前缀；崩溃在两步之间时由 pending 签名兜底
        self._finalize_active(session_id, manifest, remain)
        return SealResult(
            status="sealed",
            sealed_bytes=len(prefix),
            active_bytes=len(remain),
            segment=seg_name,
        )

    def seal_if_massive(
        self, session_id: str, *, summaries: dict[str, dict[str, Any]] | None = None
    ) -> SealResult | None:
        """活跃文件达到硬阈值时强制封存（尝试独占锁，忙则返回 busy）。"""
        try:
            active_size = self.active_path(session_id).stat().st_size
        except OSError:
            return None
        if active_size < self.seal_hard_bytes:
            return None
        return self.seal_if_needed(session_id, force=True, blocking=False, summaries=summaries)

    def decompress(self, session_id: str) -> int:
        """把整个会话日志回写为单一明文 ``<id>.jsonl`` 并删除封存段（回退旧版用）。"""
        with hold_io_lock(self._io_lock_path(session_id), exclusive=True, blocking=True) as locked:
            if not locked or self.is_deleted(session_id):
                raise StorageError("会话已删除或无法获取日志写锁")
            manifest = self._manifest(session_id)
            if manifest is None:
                try:
                    return self.active_path(session_id).stat().st_size
                except OSError:
                    return 0
            chunk, _ = self.read_from(session_id, 0)
            write_file_durable(self.active_path(session_id), chunk)
            arch = self._archive_dir(session_id)
            if arch.is_dir():
                shutil.rmtree(arch, ignore_errors=True)
            return len(chunk)

    def _finalize_active(self, session_id: str, manifest: LogManifest, content: bytes) -> None:
        """把活跃文件替换为未封存内容，并把清单归一化为无待截前缀。"""
        write_file_durable(self.active_path(session_id), content)
        manifest.active_base = manifest.sealed_bytes
        manifest.pending_head_sha256 = ""
        manifest.updated_at = now_iso()
        save_manifest(self.directory, session_id, manifest)

    def verify(self, session_id: str) -> list[str]:
        """校验封存段完整性与活跃段可读性，返回问题列表（空列表表示通过）。"""
        problems: list[str] = []
        try:
            manifest = self._manifest(session_id)
        except StorageError as exc:
            return [str(exc)]
        if manifest is None:
            if not self.active_path(session_id).is_file():
                problems.append(f"会话日志不存在：{session_id}")
            return problems
        arch = self._archive_dir(session_id)
        for seg in manifest.segments:
            path = arch / seg.file
            try:
                with path.open("rb") as fh:
                    raw = fh.read(seg.plain_bytes + 1024 * 1024 + 1)
                if len(raw) > seg.plain_bytes + 1024 * 1024:
                    problems.append("封存段压缩体积异常")
                    continue
            except OSError as exc:
                problems.append(f"封存段缺失或不可读：{seg.file}（{exc}）")
                continue
            try:
                plain = codec_mod.decompress_bytes(raw, seg.codec, expected_size=seg.plain_bytes)
            except StorageError as exc:
                problems.append(f"封存段解压失败：{seg.file}（{exc}）")
                continue
            if len(plain) != seg.plain_bytes:
                problems.append(
                    f"封存段明文长度不符：{seg.file}（{len(plain)} != {seg.plain_bytes}）"
                )
            digest = hashlib.sha256(plain).hexdigest()
            if digest != seg.plain_sha256:
                problems.append(f"封存段 sha256 不匹配：{seg.file}")
        if manifest.has_pending_trim:
            problems.append("封存清单存在未完成的活跃段截断（读取时会自动跳过重复前缀）")
        if not self.active_path(session_id).is_file():
            problems.append("活跃明文段文件缺失")
        return problems
