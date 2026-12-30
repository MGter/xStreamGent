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
from typing import Any, BinaryIO, Protocol

from xsgent.agent.storage import codec as codec_mod
from xsgent.agent.storage.config import load_storage_settings
from xsgent.agent.storage.locks import hold_io_lock
from xsgent.agent.storage.manifest import (
    PENDING_HEAD_BYTES,
    LogManifest,
    SegmentEntry,
    archive_dir,
    fsync_directory,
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
# Segments preserve complete JSONL records. Ordinary input is capped at 8 MiB
# per segment; a single oversized complete record is kept intact in one segment.
SEAL_SEGMENT_TARGET_BYTES = 8 * 1024 * 1024
SEAL_SCAN_CHUNK_BYTES = 1024 * 1024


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

    @contextlib.contextmanager
    def _decompress_read_guard(self, session_id: str) -> Iterator[None]:
        # Only authority-changing maintenance takes this lock exclusively.
        # Long history readers do not block ordinary appenders (especially on Windows).
        with hold_io_lock(
            self._decompress_lock_path(session_id), exclusive=False, blocking=True
        ) as locked:
            if not locked:
                raise StorageError("无法获取会话解封存读锁")
            yield

    def _decompress_lock_path(self, session_id: str) -> Path:
        return self.directory / f"{session_id}.decompress.lock"

    def _seal_trim_path(self, session_id: str) -> Path:
        return self.directory / f"{session_id}.seal-trim"

    def _decompress_paths(self, session_id: str) -> tuple[Path, Path]:
        return (
            self.directory / f"{session_id}.decompress.json",
            self.directory / f"{session_id}.decompress-stage",
        )

    def _decompress_state(self, session_id: str) -> str:
        """The durable intent precedes the atomic stage→active rename.

        A remaining stage is uncommitted. After the rename, the active file is
        authoritative even if archive cleanup fails or is only partially done.
        Verify the staged file identity rather than treating an arbitrary absent
        stage as proof of a successful commit.
        """
        journal, stage = self._decompress_paths(session_id)
        try:
            record = json.loads(journal.read_bytes())
        except FileNotFoundError:
            return "none"
        except (OSError, ValueError) as exc:
            raise StorageError("无法读取会话解封存事务") from exc
        if (
            not isinstance(record, dict)
            or record.get("v") != 1
            or any(type(record.get(key)) is not int for key in ("device", "inode", "size"))
        ):
            raise StorageError("会话解封存事务损坏")
        try:
            st = stage.stat()
            state = "prepared"
        except FileNotFoundError:
            try:
                st = self.active_path(session_id).stat()
            except OSError as exc:
                raise StorageError("解封存后缺少权威明文文件") from exc
            state = "committed"
        except OSError as exc:
            raise StorageError("无法核查解封存候选文件") from exc
        if (
            st.st_dev != record["device"]
            or st.st_ino != record["inode"]
            or st.st_size < record["size"]
            or (state == "prepared" and st.st_size != record["size"])
        ):
            raise StorageError("解封存事务文件身份或大小不一致")
        return state

    def _manifest(self, session_id: str) -> LogManifest | None:
        if self.is_deleted(session_id) or self._decompress_state(session_id) == "committed":
            return None
        return load_manifest(self.directory, session_id)

    def _finish_decompress(self, session_id: str) -> None:
        """Retry cleanup after the plaintext commit, or abandon an uncommitted stage.

        Caller owns the exclusive log lock. Never remove the transaction marker
        while an old archive could still be interpreted as authoritative.
        """
        journal, stage = self._decompress_paths(session_id)
        state = self._decompress_state(session_id)
        if state == "committed":
            archive = self._archive_dir(session_id)
            try:
                if os.path.lexists(archive):
                    shutil.rmtree(archive)
                if os.path.lexists(archive):
                    raise OSError("archive remains")
                fsync_directory(archive.parent)
            except OSError as exc:
                raise StorageError("明文已提交，但旧封存清理失败；请重试解封存") from exc
        if state != "none":
            try:
                journal.unlink(missing_ok=True)
                fsync_directory(journal.parent)
            except OSError as exc:
                raise StorageError("无法清理解封存事务；请重试") from exc
        try:
            stage.unlink(missing_ok=True)
        except OSError as exc:
            raise StorageError("无法清理解封存候选文件；请重试") from exc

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
        for path in (*self._decompress_paths(session_id), self._seal_trim_path(session_id)):
            path.unlink(missing_ok=True)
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
            for path in (*self._decompress_paths(session_id), self._seal_trim_path(session_id)):
                path.unlink(missing_ok=True)

    # ---- 逻辑流读取 -----------------------------------------------------------

    def logical_size(self, session_id: str) -> int:
        with self._decompress_read_guard(session_id):
            return self._logical_size(session_id)

    def _logical_size(self, session_id: str) -> int:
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
        with self._decompress_read_guard(session_id):
            size = self._logical_size(session_id)
            data = self._read_logical_range(session_id, offset, size)
            cut = data.rfind(b"\n") + 1
            return data[:cut], offset + cut

    def read_all(self, session_id: str) -> tuple[bytes, int]:
        return self.read_from(session_id, 0)

    def read_range(self, session_id: str, start: int, end: int) -> bytes:
        with self._decompress_read_guard(session_id):
            return self._read_logical_range(session_id, start, end)

    def read_incremental(
        self, session_id: str, offset: int, tail_sig: bytes
    ) -> IncrementalRead | None:
        with self._decompress_read_guard(session_id):
            return self._read_incremental(session_id, offset, tail_sig)

    def _read_incremental(
        self, session_id: str, offset: int, tail_sig: bytes
    ) -> IncrementalRead | None:
        if offset <= 0:
            return None
        size = self._logical_size(session_id)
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
        with self._decompress_read_guard(session_id):
            yield from self._iter_lines_from(session_id, offset)

    def _iter_lines_from(self, session_id: str, offset: int) -> Iterator[bytes]:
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
        # Match decompression's lock order. In particular, clearing a prepared
        # journal or committing a new archive must not race an active iterator.
        # Ordinary appenders remain independent while waiting for readers.
        with hold_io_lock(
            self._decompress_lock_path(session_id), exclusive=True, blocking=use_blocking
        ) as readers_locked:
            if not readers_locked:
                return SealResult("busy")
            with hold_io_lock(
                self._io_lock_path(session_id), exclusive=True, blocking=use_blocking
            ) as locked:
                if not locked:
                    return SealResult("busy")
                if self.is_deleted(session_id):
                    return SealResult("empty")
                self._finish_decompress(session_id)
                return self._seal_locked(session_id, effective, force=force, summaries=summaries)

    @staticmethod
    def _last_line_end(source: BinaryIO, start: int, end: int) -> int:
        """Find the last complete-line boundary without loading the entire tail."""
        while end > start:
            lo = max(start, end - SEAL_SCAN_CHUNK_BYTES)
            source.seek(lo)
            chunk = source.read(end - lo)
            index = chunk.rfind(b"\n")
            if index >= 0:
                return lo + index + 1
            end = lo
        return start

    def _apply_summaries(
        self,
        manifest: LogManifest,
        updates: dict[str, dict[str, Any]],
        old_sealed: int,
        source: BinaryIO,
        skip: int,
    ) -> None:
        """Align summary coverage against the source without a whole-prefix allocation."""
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
            covered = max(0, min(new_sealed, covered))
            if old_sealed < covered < new_sealed:
                covered = (
                    old_sealed
                    + self._last_line_end(source, skip, skip + covered - old_sealed)
                    - skip
                )
            manifest.put_summary(key, version, covered, data)

    def _write_seal_segment(
        self, manifest: LogManifest, archive: Path, codec: str, prefix: bytes, created_at: str
    ) -> str:
        compressed = codec_mod.compress_bytes(prefix, codec)
        seq = len(manifest.segments) + 1
        seg_name = f"seg-{seq:06d}{codec_mod.segment_suffix(codec)}"
        write_file_durable(archive / seg_name, compressed)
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
        manifest.sealed_bytes += len(prefix)
        return seg_name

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
        # Cleanup abandoned, uncommitted segment files from a prior failed batch.
        # Only generated names not referenced by the durable manifest are eligible.
        archive = self._archive_dir(session_id)
        referenced = {seg.file for seg in manifest.segments}
        if archive.is_dir():
            for orphan in archive.glob("seg-*"):
                if orphan.name not in referenced and re.fullmatch(
                    r"seg-[0-9]{6,}\.jsonl(?:\.(?:gz|zst))?", orphan.name
                ):
                    orphan.unlink(missing_ok=True)
        self._seal_trim_path(session_id).unlink(missing_ok=True)
        old_sealed = manifest.sealed_bytes
        try:
            source = active_path.open("rb")
        except FileNotFoundError:
            if manifest.has_pending_trim:
                self._finalize_active(session_id, manifest, 0)
                return SealResult("trimmed")
            return SealResult("empty" if force else "skipped")
        except OSError as exc:
            raise StorageError(f"无法读取活跃会话文件 {active_path}：{exc}") from exc
        # Keep the source handle open only until before active replacement (Windows).
        with source:
            size = os.fstat(source.fileno()).st_size
            head = source.read(PENDING_HEAD_BYTES)
            skip = self._pending_skip_from_bytes(manifest, head)
            cut = self._last_line_end(source, skip, size)
            prefix_size = cut - skip
            if not prefix_size or (not force and prefix_size < self.seal_bytes):
                trim_pending = manifest.has_pending_trim
                result = SealResult(
                    "trimmed" if trim_pending else ("empty" if force else "skipped"),
                    active_bytes=size - skip,
                )
                trim_offset = skip
            else:
                arch = self._archive_dir(session_id)
                arch.mkdir(parents=True, exist_ok=True)
                created_at = now_iso()
                source.seek(skip)
                remaining = prefix_size
                chunk = bytearray()
                first_segment: str | None = None

                def flush(prefix: bytes) -> None:
                    nonlocal first_segment
                    name = self._write_seal_segment(manifest, arch, codec, prefix, created_at)
                    if first_segment is None:
                        first_segment = name

                while remaining:
                    line = source.readline(remaining)
                    if not line or not line.endswith(b"\n"):
                        raise StorageError("封存前缀发生变化或缺少完整行")
                    remaining -= len(line)
                    if chunk and len(chunk) + len(line) > SEAL_SEGMENT_TARGET_BYTES:
                        flush(bytes(chunk))
                        chunk.clear()
                    if len(line) > SEAL_SEGMENT_TARGET_BYTES:
                        flush(line)
                    else:
                        chunk.extend(line)
                if chunk:
                    flush(bytes(chunk))
                manifest.active_base = manifest.active_base if skip else old_sealed
                pending_len = manifest.sealed_bytes - manifest.active_base
                head_n = min(PENDING_HEAD_BYTES, pending_len)
                manifest.pending_head_sha256 = hashlib.sha256(head[:head_n]).hexdigest()
                if summaries:
                    self._apply_summaries(manifest, summaries, old_sealed, source, skip)
                manifest.updated_at = created_at
                # Commit all new segments at once. Until then the original active
                # bytes remain authoritative, and a retry reuses the segment names.
                save_manifest(self.directory, session_id, manifest)
                trim_pending = True
                trim_offset = cut
                result = SealResult(
                    status="sealed",
                    sealed_bytes=prefix_size,
                    active_bytes=size - cut,
                    segment=first_segment,
                )
        if trim_pending:
            self._finalize_active(session_id, manifest, trim_offset)
        return result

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
        # Acquire reader exclusion before writer exclusion: existing iterators
        # can complete while ordinary appenders are still able to run.
        with (
            hold_io_lock(
                self._decompress_lock_path(session_id), exclusive=True, blocking=True
            ) as readers_locked,
            hold_io_lock(self._io_lock_path(session_id), exclusive=True, blocking=True) as locked,
        ):
            if not readers_locked or not locked or self.is_deleted(session_id):
                raise StorageError("会话已删除或无法获取日志写锁")
            self._finish_decompress(session_id)
            self._seal_trim_path(session_id).unlink(missing_ok=True)
            manifest = self._manifest(session_id)
            active = self.active_path(session_id)
            if manifest is None:
                try:
                    return active.stat().st_size
                except FileNotFoundError:
                    return 0
                except OSError as exc:
                    raise StorageError("无法检查权威明文文件") from exc
            journal, stage = self._decompress_paths(session_id)
            arch = self._archive_dir(session_id)
            try:
                # Write raw logical bytes one segment at a time (including any
                # unfinished active tail). Avoid a full history join in memory.
                fd = os.open(
                    stage,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                    0o600,
                )
                with os.fdopen(fd, "wb") as output:
                    for seg in manifest.segments:
                        output.write(self._segment_plain(session_id, arch, seg))
                    try:
                        source = active.open("rb")
                    except FileNotFoundError:
                        source = None
                    if source is not None:
                        with source:
                            head = source.read(PENDING_HEAD_BYTES)
                            source.seek(self._pending_skip_from_bytes(manifest, head))
                            shutil.copyfileobj(source, output, length=1024 * 1024)
                    output.flush()
                    os.fsync(output.fileno())
                # Use path stat on both sides of the rename: Windows fstat may
                # report a different or zero file index from path stat.
                st = stage.stat()
                write_file_durable(
                    journal,
                    json.dumps(
                        {"v": 1, "device": st.st_dev, "inode": st.st_ino, "size": st.st_size}
                    ).encode(),
                )
                # Commit point: the atomic rename consumes the candidate inode.
                # If interrupted before it, restart still reads the old archive.
                # If interrupted after it, restart reads only the new plaintext.
                os.replace(stage, active)
                fsync_directory(active.parent)
                self._finish_decompress(session_id)
                return st.st_size
            except OSError as exc:
                raise StorageError(f"解封存处理失败：{exc}") from exc

    def _finalize_active(self, session_id: str, manifest: LogManifest, offset: int) -> None:
        """Atomically copy the unsealed tail in bounded chunks, then normalize the manifest."""
        active = self.active_path(session_id)
        temporary = self._seal_trim_path(session_id)
        temporary.unlink(missing_ok=True)
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            with os.fdopen(fd, "wb") as output:
                try:
                    source = active.open("rb")
                except FileNotFoundError:
                    source = None
                if source is not None:
                    with source:
                        source.seek(offset)
                        shutil.copyfileobj(source, output, length=SEAL_SCAN_CHUNK_BYTES)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, active)
            fsync_directory(active.parent)
        finally:
            temporary.unlink(missing_ok=True)
        manifest.active_base = manifest.sealed_bytes
        manifest.pending_head_sha256 = ""
        manifest.updated_at = now_iso()
        save_manifest(self.directory, session_id, manifest)

    def verify(self, session_id: str) -> list[str]:
        """校验封存段完整性与活跃段可读性，返回问题列表（空列表表示通过）。"""
        with self._decompress_read_guard(session_id):
            return self._verify(session_id)

    def _verify(self, session_id: str) -> list[str]:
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
