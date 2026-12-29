"""工作区单一文件记录表：磁盘版本、已读范围、上下文证据与有界分页缓存。"""

from __future__ import annotations

import contextlib
import hashlib
import os
import stat as stat_module
import time
from collections.abc import Iterable
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path

from xsgent.agent.file_state_view import FileStateEntry
from xsgent.errors import ToolError

IS_WINDOWS = os.name == "nt"


class FileStateTracker:
    """统一工作区文件状态记录表（磁盘版本、已读范围、上下文可见性与分页内容缓存）。

    记录键包含工作区身份（root）、worktree（由 root 区分）与规范路径；版本用
    (mtime_ns, size) + (ctime_ns, inode) 快速检测，避免每轮重复计算 SHA-256 与分页读重复加载，
    同时保留内容 sha256 用于写前/恢复/同戳异内容核验。
    """

    _MAX_CACHED_CONTENT_BYTES = 2 * 1024 * 1024
    _MAX_CACHED_CONTENT_FILES = 16
    _MAX_CACHED_CONTENT_LINES = 20000
    _MAX_CONTEXT_READS_PER_FILE = 128
    # Racy-stat 窗口（20ms，覆盖 Linux 4ms~10ms 粗粒度时钟滴答）：
    # ctime 落在该窗口内的文件可能被同 tick 等长覆写且 stat 完全不变，需核验摘要。
    _RACY_STAT_WINDOW_NS = 20_000_000

    def __init__(self, *, workspace_id: str | None = None, worktree_id: str | None = None) -> None:
        self._records: dict[tuple[str, str], FileRecord] = {}
        self._content_cache_order: list[tuple[str, str]] = []
        self._seq = 0
        self.workspace_id = workspace_id
        self.worktree_id = worktree_id

    @staticmethod
    def _stamp(path: Path) -> tuple[int, int]:
        stat = path.stat()
        return stat.st_mtime_ns, stat.st_size

    @staticmethod
    def _version(path: Path) -> tuple[int, int, int, int]:
        st = path.stat()
        return st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_ino

    @staticmethod
    def _stat_meta(path: Path) -> tuple[int, int]:
        try:
            stat = path.stat()
            return stat.st_ctime_ns, stat.st_ino
        except OSError:
            return 0, 0

    @staticmethod
    def _digest_for(path: Path) -> str | None:
        try:
            hasher = hashlib.sha256()
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                         | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as fh:
                if not stat_module.S_ISREG(os.fstat(fh.fileno()).st_mode):
                    return None
                for chunk in iter(lambda: fh.read(65536), b""):
                    hasher.update(chunk)
            return hasher.hexdigest()
        except OSError:
            return None

    @staticmethod
    def _digest_text(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()

    def _workspace_key(self, root: Path | None) -> str:
        if root is not None:
            with contextlib.suppress(OSError):
                return str(root.resolve())
            return str(root)
        return self.workspace_id or ""

    def _key(self, path: Path, root: Path | None) -> tuple[str, str]:
        return (self._workspace_key(root), str(path.resolve(strict=False)))

    @classmethod
    def _is_racily_clean(cls, rec: FileRecord) -> bool:
        return (
            rec.ctime_ns <= 0
            or rec.recorded_wall_ns <= 0
            or abs(rec.recorded_wall_ns - rec.ctime_ns) < cls._RACY_STAT_WINDOW_NS
        )

    def _touch_content_cache(self, key: tuple[str, str]) -> None:
        if key in self._content_cache_order:
            self._content_cache_order.remove(key)
        self._content_cache_order.append(key)
        while len(self._content_cache_order) > self._MAX_CACHED_CONTENT_FILES:
            oldest = self._content_cache_order.pop(0)
            old_rec = self._records.get(oldest)
            if old_rec is not None:
                old_rec.cached_text = None
                old_rec.cached_lines = None

    def _drop_content_cache(self, key: tuple[str, str]) -> None:
        if key in self._content_cache_order:
            self._content_cache_order.remove(key)
        rec = self._records.get(key)
        if rec is not None:
            rec.cached_text = None
            rec.cached_lines = None

    def get_cached_content(
        self,
        path: Path,
        *,
        root: Path | None = None,
        stamp: tuple[int, int] | None = None,
    ) -> tuple[str, list[str], str | None] | None:
        """若文件磁盘版本未变（mtime/size/ctime/inode 一致），直接复用内存分页快照。"""
        canonical = path.resolve(strict=False)
        key = self._key(canonical, root)
        rec = self._records.get(key)
        if (IS_WINDOWS or rec is None or rec.stale or rec.digest is None
                or rec.cached_text is None or rec.cached_lines is None):
            return None
        current_stamp = stamp
        if current_stamp is None:
            try:
                current_stamp = self._stamp(canonical)
            except OSError:
                return None
        if current_stamp != (rec.mtime_ns, rec.size):
            self._drop_content_cache(key)
            return None
        ctime_ns, inode = self._stat_meta(canonical)
        if (ctime_ns, inode) != (rec.ctime_ns, rec.inode):
            self._drop_content_cache(key)
            return None
        if self._is_racily_clean(rec):
            return None
        self._touch_content_cache(key)
        return rec.cached_text, rec.cached_lines, rec.digest

    def record_context_read(
        self,
        path: Path,
        *,
        offset: int,
        limit: int | None,
        stamp: tuple[int, int, int | None, int | None],
        call_id: str,
        range_end: int,
        total_lines: int,
        root: Path | None = None,
        context_scope: str = "",
    ) -> None:
        """只登记已实际交付的范围；绝不将请求范围本身作为证据。"""
        try:
            if self._version(path) != stamp:
                return
        except OSError:
            return
        existing = self.lookup(path, root=root)
        # 真实工具读取必须先写入同一张记录表；不能凭遥测或请求凭空创建已读权限。
        if (
            existing is None
            or existing.stale
            or existing.digest is None
            or existing.disk_version != stamp
            or existing.source != "read_file"
            or existing.total_lines != total_lines
            or not any(start <= offset <= range_end <= end
                       for start, end in existing.ranges if end is not None)
            or (IS_WINDOWS and (existing.digest is None
                or self._digest_for(path) != existing.digest))
        ):
            return
        key = (context_scope, offset, limit)
        existing.context_reads.pop(key, None)
        existing.context_reads[key] = (call_id, range_end, total_lines)
        while len(existing.context_reads) > self._MAX_CONTEXT_READS_PER_FILE:
            existing.context_reads.pop(next(iter(existing.context_reads)))

    def get_context_reads(
        self,
        path: Path,
        *,
        stamp: tuple[int, int, int | None, int | None],
        root: Path | None = None,
        context_scope: str = "",
    ) -> dict[tuple[int, int | None], tuple[str, int, int]]:
        rec = self.lookup(path, root=root)
        if (rec is None or rec.stale or rec.digest is None
                or not rec.context_reads or rec.disk_version != stamp):
            return {}
        if (IS_WINDOWS or self._is_racily_clean(rec)) and (
            self._digest_for(path) != rec.digest
        ):
            self.invalidate_path(path, root=root)
            return {}
        try:
            if self._version(path) != stamp:
                return {}
        except OSError:
            return {}
        return {
            (offset, limit): value
            for (scope, offset, limit), value in rec.context_reads.items()
            if scope == context_scope
        }

    def invalidate_path(self, path: Path, *, root: Path | None = None) -> None:
        """写入或外部变更后，失效指定路径的上下文可见读取与分页内容缓存。"""
        canonical = path.resolve(strict=False)
        key = self._key(canonical, root)
        rec = self._records.get(key)
        if rec is not None:
            rec.context_reads.clear()
        self._drop_content_cache(key)

    def evict_context_call_ids(
        self, call_ids: Iterable[str], *, context_scope: str | None = None,
        root: Path | None = None,
    ) -> None:
        """淘汰指定会话离开上下文的证据；不影响同工作区兄弟会话。"""
        drop_ids = set(call_ids)
        if not drop_ids:
            return
        workspace = self._workspace_key(root) if root is not None else None
        for rec in self._records.values():
            if workspace is not None and rec.workspace_key != workspace:
                continue
            for key, value in list(rec.context_reads.items()):
                if (context_scope is None or key[0] == context_scope) and value[0] in drop_ids:
                    rec.context_reads.pop(key, None)

    def clear_context_reads(
        self, *, context_scope: str | None = None, root: Path | None = None
    ) -> None:
        """清理指定上下文证据；未指定会话时清除该范围所有会话证据。"""
        workspace = self._workspace_key(root) if root is not None else None
        for rec in self._records.values():
            if workspace is not None and rec.workspace_key != workspace:
                continue
            if context_scope is None:
                rec.context_reads.clear()
            else:
                for key in list(rec.context_reads):
                    if key[0] == context_scope:
                        rec.context_reads.pop(key, None)

    def record(
        self,
        path: Path,
        *,
        root: Path | None = None,
        ranges: list[tuple[int, int | None]] | None = None,
        partial: bool = False,
        text: str | None = None,
        source: str = "read_file",
        total_lines: int | None = None,
        stale: bool = False,
        edited: bool = False,
        merge_ranges: bool = False,
        digest: str | None = None,
        cached_text: str | None = None,
        cached_lines: list[str] | None = None,
        observed_version: tuple[int, int, int | None, int | None] | None = None,
    ) -> FileRecord | None:
        """读或写成功后记下文件当前状态与真实返回/写入范围（按需计算 SHA-256）。"""
        canonical = path.resolve(strict=False)
        key = self._key(canonical, root)
        try:
            mtime_ns, size, ctime_ns, inode = self._version(canonical)
        except OSError:
            return None
        current_version = (mtime_ns, size, ctime_ns, inode)
        stale = stale or (observed_version is not None and observed_version != current_version)
        existing = self._records.get(key)
        same_disk_stat = (
            existing is not None
            and not existing.stale
            and not edited
            and not stale
            and (existing.mtime_ns, existing.size) == (mtime_ns, size)
            and (existing.ctime_ns, existing.inode) == (ctime_ns, inode)
        )
        effective_digest = digest
        if effective_digest is None:
            if (not IS_WINDOWS and same_disk_stat and existing is not None
                    and existing.digest is not None):
                effective_digest = existing.digest
            else:
                effective_digest = self._digest_for(canonical)
                if effective_digest is None and text is not None:
                    effective_digest = self._digest_text(text)

        try:
            stale = stale or self._version(canonical) != current_version
        except OSError:
            stale = True
        self._seq += 1
        version = (existing.version + 1) if existing is not None else 1
        span_end = total_lines if total_lines is not None else None
        effective_ranges = (
            list(ranges) if ranges is not None else [(1, span_end)]
        )
        effective_partial = bool(partial)
        same_content = (
            existing is not None
            and not existing.stale
            and not edited
            and not stale
            and existing.disk_version == current_version
            and effective_digest is not None
            and existing.digest == effective_digest
        )
        if merge_ranges and existing is not None and same_content:
            effective_ranges = sorted(set([*existing.ranges, *effective_ranges]))
            effective_partial = bool(partial or existing.partial)

        preserved_ctx_reads = dict(existing.context_reads) if (same_content and existing) else {}
        next_cached_text: str | None = None
        next_cached_lines: list[str] | None = None
        if (
            not IS_WINDOWS and not edited and not stale and effective_digest is not None
            and size <= self._MAX_CACHED_CONTENT_BYTES
        ):
            if (cached_text is not None and cached_lines is not None
                    and len(cached_lines) <= self._MAX_CACHED_CONTENT_LINES):
                next_cached_text = cached_text
                next_cached_lines = cached_lines
            elif same_content and existing is not None:
                next_cached_text = existing.cached_text
                next_cached_lines = existing.cached_lines

        record = FileRecord(
            key=key,
            path=canonical,
            workspace_key=key[0],
            worktree_id=self.worktree_id,
            mtime_ns=mtime_ns,
            size=size,
            digest=effective_digest,
            ranges=effective_ranges,
            total_lines=total_lines,
            partial=effective_partial,
            source=source,
            version=version,
            edited=bool(edited),
            edited_seq=self._seq if edited else 0,
            stale=bool(stale),
            ctime_ns=ctime_ns,
            inode=inode,
            recorded_wall_ns=time.time_ns(),
            context_reads=preserved_ctx_reads,
            cached_text=next_cached_text,
            cached_lines=next_cached_lines,
        )
        self._records[key] = record
        if next_cached_text is not None and next_cached_lines is not None:
            self._touch_content_cache(key)
        else:
            if key in self._content_cache_order:
                self._content_cache_order.remove(key)
        return record

    def lookup(self, path: Path, *, root: Path | None = None) -> FileRecord | None:
        """按当前工作区身份与规范路径查询已有可信记录（不核验版本）。"""
        return self._records.get(self._key(path.resolve(strict=False), root))

    @staticmethod
    def _preview_snippet_with_status(
        path: Path, *, max_lines: int = 80, max_chars: int = 2400
    ) -> tuple[str, tuple[tuple[int, int, int, int], str, int] | None]:
        """预览与完整性证据来自同一次读取，版本变化或任意截断均不产生证据。"""
        try:
            before = FileStateTracker._version(path)
            if not path.is_file() or before[1] > 512_000:
                return "", None
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                         | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(fd, "rb") as stream:
                if not stat_module.S_ISREG(os.fstat(stream.fileno()).st_mode):
                    return "", None
                raw = stream.read(512_001)
            if len(raw) > 512_000:
                return "", None
            text = raw.decode("utf-8")
            after = FileStateTracker._version(path)
        except (OSError, UnicodeDecodeError):
            return "", None
        lines = text.splitlines()
        shown_lines: list[str] = []
        total_chars = 0
        any_line_truncated = False
        for lineno, line in enumerate(lines[:max_lines], 1):
            if len(line) > 300:
                any_line_truncated = True
                shown_line = f"{line[:300]}…[行尾已截断]"
            else:
                shown_line = line
            entry = f"{lineno:>6}\t{shown_line}"
            if total_chars + len(entry) > max_chars:
                break
            shown_lines.append(entry)
            total_chars += len(entry) + 1
        if not shown_lines:
            return "", None
        lines_omitted = len(lines) > len(shown_lines)
        is_complete = not lines_omitted and not any_line_truncated
        suffix_parts: list[str] = []
        if lines_omitted:
            suffix_parts.append(f"共 {len(lines)} 行，后续省略")
        if any_line_truncated:
            suffix_parts.append("存在超过 300 字符的截断行")
        suffix = f"\n...[{'；'.join(suffix_parts)}]" if suffix_parts else ""
        snippet = (
            "\n最新内容预览（确认前仍须先 read_file 更新状态）：\n"
            + "\n".join(shown_lines)
            + suffix
        )
        evidence = (
            (before, hashlib.sha256(raw).hexdigest(), len(lines))
            if is_complete and before == after else None
        )
        return snippet, evidence

    @classmethod
    def _preview_snippet(cls, path: Path, *, max_lines: int = 80, max_chars: int = 2400) -> str:
        """被先读后写/stale 保护拒绝时附带简短带行号预览，减少额外 read_file 往返。"""
        snippet, _ = cls._preview_snippet_with_status(
            path, max_lines=max_lines, max_chars=max_chars
        )
        return snippet

    def check_writable(self, path: Path, raw_path: str, *, root: Path | None = None) -> None:
        """修改已有文件前检查：读过、未跨树且内容版本一致（越界由写入前 fence 先拦截）。"""
        canonical = path.resolve(strict=False)
        if not path.exists():
            return
        seen = self._records.get(self._key(canonical, root))
        if seen is None:
            snippet, preview_evidence = self._preview_snippet_with_status(
                canonical, max_lines=200, max_chars=8192
            )
            # 审计修复 #3 + P0-2：仅工作区内且无行数/行尾截断的完整预览才允许刷新已读状态。
            in_workspace = root is None or canonical.is_relative_to(root.resolve(strict=False))
            if in_workspace and snippet and preview_evidence is not None:
                version, digest, total_lines = preview_evidence
                refreshed_record = self.record(
                    canonical,
                    root=root,
                    total_lines=total_lines,
                    partial=False,
                    source="preview_refresh",
                    digest=digest,
                    observed_version=version,
                )
                if refreshed_record is not None and not refreshed_record.stale:
                    refreshed = snippet.replace(
                        "最新内容预览（确认前仍须先 read_file 更新状态）：",
                        "最新完整内容预览（已自动刷新已读状态，核对后可直接重试编辑）：",
                    )
                    raise ToolError(
                        f"{raw_path} 已存在，但本会话此前未读过它；"
                        f"已附完整内容并刷新状态，请核对后直接重试编辑。{refreshed}"
                    )
            raise ToolError(
                f"{raw_path} 已存在，但本会话还没有读过它：先用 read_file 读取，再修改。{snippet}"
            )
        if seen.stale:
            snippet = self._preview_snippet(canonical)
            raise ToolError(
                f"{raw_path} 在上次读取后被修改过（可能是用户或命令改的）："
                f"请重新 read_file 后再修改。{snippet}"
            )
        try:
            current = self._stamp(canonical)
        except OSError as exc:
            raise ToolError(f"无法检查文件状态：{exc}") from exc
        if current != (seen.mtime_ns, seen.size):
            snippet = self._preview_snippet(canonical)
            raise ToolError(
                f"{raw_path} 在上次读取后被修改过（可能是用户或命令改的）："
                f"请重新 read_file 后再修改。{snippet}"
            )
        if seen.digest is None:
            seen.context_reads.clear()
            self._drop_content_cache(seen.key)
            snippet = self._preview_snippet(canonical)
            raise ToolError(
                f"{raw_path} 缺少完整内容摘要证据，拒绝乐观写入："
                f"请重新 read_file 后再修改。{snippet}"
            )
        current_digest = self._digest_for(canonical)
        if current_digest is None:
            raise ToolError(
                f"无法计算 {raw_path} 的内容摘要，拒绝乐观写入："
                "请确认文件可读后重新 read_file。"
            )
        if current_digest != seen.digest:
            seen.stale = True
            seen.context_reads.clear()
            self._drop_content_cache(seen.key)
            snippet = self._preview_snippet(canonical)
            raise ToolError(
                f"{raw_path} 在上次读取后被修改过（同一时间戳但内容已变化）："
                f"请重新 read_file 后再修改。{snippet}"
            )

    def forget(self) -> None:
        """清空记录（例如切换会话）。"""
        self._records.clear()
        self._content_cache_order.clear()

    def revalidate(self) -> None:
        """恢复/压缩后重验版本：缺失、戳变化或摘要不一致的记录标记为过期并清缓存。"""
        for key, record in self._records.items():
            if not record.path.is_file():
                record.stale = True
                record.context_reads.clear()
                self._drop_content_cache(key)
                continue
            try:
                current = self._stamp(record.path)
            except OSError:
                record.stale = True
                record.context_reads.clear()
                self._drop_content_cache(key)
                continue
            if current != (record.mtime_ns, record.size):
                record.stale = True
                record.context_reads.clear()
                self._drop_content_cache(key)
                continue
            if record.digest is None:
                record.stale = True
                record.context_reads.clear()
                self._drop_content_cache(key)
            else:
                digest = self._digest_for(record.path)
                if digest is None or digest != record.digest:
                    record.stale = True
                    record.context_reads.clear()
                    self._drop_content_cache(key)

    def snapshot(
        self, root: Path | None = None, *, verify_digest: bool = False
    ) -> list[FileStateEntry]:
        """投影文件状态（默认基于 mtime/size/ctime/inode 零哈希快路径，仅变化时按需核验）。"""
        entries: list[FileStateEntry] = []
        workspace = self._workspace_key(root)
        root_res = root.resolve(strict=False) if root is not None else None
        for key, record in self._records.items():
            if root is not None and record.workspace_key != workspace:
                continue
            display = str(record.path)
            if root_res is not None:
                with contextlib.suppress(ValueError):
                    display = record.path.relative_to(root_res).as_posix()
            state = "clean"
            stale = record.stale
            if not record.path.is_file():
                state, stale = "unknown", True
                record.context_reads.clear()
                self._drop_content_cache(key)
            else:
                try:
                    current = self._stamp(record.path)
                except OSError:
                    current = None
                if current != (record.mtime_ns, record.size):
                    state, stale = "stale", True
                    record.context_reads.clear()
                    self._drop_content_cache(key)
                elif record.digest is None:
                    state, stale = "unknown", True
                    record.context_reads.clear()
                    self._drop_content_cache(key)
                else:
                    ctime_ns, inode = self._stat_meta(record.path)
                    if (verify_digest or IS_WINDOWS or self._is_racily_clean(record)
                            or (ctime_ns, inode) != (record.ctime_ns, record.inode)):
                        digest = self._digest_for(record.path)
                        if digest != record.digest:
                            state, stale = "stale", True
                            record.context_reads.clear()
                            self._drop_content_cache(key)
            if stale:
                record.stale = True
            if stale and state == "clean":
                state = "stale"
            if state == "clean":
                if record.edited:
                    state = "edited"
                elif record.partial:
                    state = "partial"
            entries.append(
                FileStateEntry(
                    path=display,
                    state=state,
                    version=record.version,
                    edited_seq=record.edited_seq,
                    ranges=tuple(record.ranges),
                    partial=record.partial,
                    stale=stale,
                    source=record.source,
                )
            )
        return entries


@dataclass
class FileRecord:
    """单个文件的统一状态记录（磁盘版本、已读范围、上下文可见性与有界分页缓存）。"""

    key: tuple[str, str]
    path: Path
    workspace_key: str
    worktree_id: str | None
    mtime_ns: int
    size: int
    digest: str | None
    ranges: list[tuple[int, int | None]]
    total_lines: int | None
    partial: bool
    source: str
    version: int
    edited: bool
    edited_seq: int
    stale: bool
    ctime_ns: int = 0
    inode: int = 0
    recorded_wall_ns: int = 0
    context_reads: dict[tuple[str, int, int | None], tuple[str, int, int]] = dataclass_field(
        default_factory=dict
    )
    cached_text: str | None = None
    cached_lines: list[str] | None = None

    @property
    def disk_version(self) -> tuple[int, int, int, int]:
        return (self.mtime_ns, self.size, self.ctime_ns, self.inode)
