"""统一工作区文件状态与上下文读取证据（WorkspaceState）。

统一管理工作区文件读取缓存，并显式区分两个正交状态：
1. ``disk_valid``：磁盘快照未变（完整磁盘版本与上次读取一致）；
2. ``in_context``：对应读取结果的 ``call_id`` 仍在模型当前上下文中
   （未被滚动压缩或 compaction 淘汰）。

只有 ``disk_valid and in_context`` 同时成立时，才允许重复读短路。
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from xsgent.agent.file_state import FileStateTracker
from xsgent.agent.kernel.contracts import CacheHit, FileStamp, ReadRequest, ReadVisibility
from xsgent.agent.tools import ReadFileArgs


class WorkspaceState:
    """工作区文件状态与读缓存统一管理器（普通类，不造通用 VFS 抽象）。"""

    def __init__(
        self, *, root: Path, remote: Any = None, tracker: FileStateTracker | None = None
    ) -> None:
        self._root = root
        self._remote = remote
        self._tracker = tracker if tracker is not None else FileStateTracker()

    @property
    def tracker(self) -> FileStateTracker:
        """底层 FileStateTracker（用于写前一致性检查与快照自愈）。"""
        return self._tracker

    def resolve_read_call(
        self, tool_name: str, raw_arguments: str | None
    ) -> tuple[ReadRequest, FileStamp] | None:
        """从 ``read_file`` 调用参数解析读取请求与文件当前磁盘戳记。"""
        # 远端尚未回传实际交付范围，且本地 Path 不能解释远端平台路径；保守禁用去重。
        if tool_name != "read_file" or self._remote is not None:
            return None
        try:
            args = ReadFileArgs.model_validate_json(raw_arguments or "{}")
            if args.column != 1:
                return None
            path = (self._root / args.path).resolve()
            st = path.stat()
            if not path.is_file():
                return None
        except Exception:
            return None
        return (
            ReadRequest(str(path), args.offset, args.limit, args.column),
            FileStamp(
                st.st_mtime_ns, st.st_size,
                ctime_ns=st.st_ctime_ns, inode=st.st_ino,
            ),
        )

    def inspect_read_visibility(
        self,
        req: ReadRequest,
        stamp: FileStamp,
        *,
        is_in_context: Callable[[str], bool],
    ) -> ReadVisibility:
        """分别判定磁盘快照有效性（disk_valid）与模型上下文可见性（in_context）。"""
        if req.column != 1 or req.offset < 1 or (req.limit is not None and req.limit < 1):
            return ReadVisibility(disk_valid=False, in_context=False)
        stale_context: ReadVisibility | None = None
        reads = self._tracker.get_context_reads(
            Path(req.resolved_path), stamp=stamp.as_version(), root=self._root
        )
        for (offset, limit), (call_id, end, total) in reads.items():
            if offset > req.offset:
                continue
            # 不能把输出截断、请求越过 EOF 或未实际交付的行当成已读。
            if req.offset > total:
                continue
            requested_end = total if req.limit is None else min(total, req.offset + req.limit - 1)
            if requested_end > end:
                continue
            vis = ReadVisibility(
                disk_valid=True,
                in_context=bool(is_in_context(call_id)),
                call_id=call_id,
                is_subrange=(offset, limit) != (req.offset, req.limit),
            )
            if vis.in_context:
                return vis
            stale_context = vis
        return stale_context or ReadVisibility(disk_valid=False, in_context=False)

    def lookup_read_cache(
        self,
        req: ReadRequest,
        stamp: FileStamp,
        *,
        is_in_context: Callable[[str], bool],
    ) -> CacheHit | None:
        """仅当磁盘快照有效且内容仍在模型上下文中时返回命中结果。"""
        vis = self.inspect_read_visibility(req, stamp, is_in_context=is_in_context)
        if vis.can_short_circuit and vis.call_id is not None:
            return CacheHit(call_id=vis.call_id, is_subrange=vis.is_subrange)
        return None

    def record_read_cache(
        self, req: ReadRequest, stamp: FileStamp, call_id: str, *,
        range_end: int, total_lines: int,
    ) -> None:
        if req.column != 1 or not (req.offset <= range_end <= total_lines):
            return
        self._tracker.record_context_read(
            Path(req.resolved_path), offset=req.offset, limit=req.limit,
            stamp=stamp.as_version(), call_id=call_id,
            range_end=range_end, total_lines=total_lines, root=self._root,
        )

    def invalidate_paths(self, paths: Iterable[Path | str]) -> None:
        for raw in paths:
            with contextlib.suppress(Exception):
                p = Path(raw)
                resolved = p.resolve() if p.is_absolute() else (self._root / p).resolve()
                self._tracker.invalidate_path(resolved, root=self._root)

    def invalidate_for_write_args(self, raw_arguments: str | None) -> None:
        """解析 ``write_file`` / ``edit_file`` / ``multi_edit`` 参数并仅失效目标路径。"""
        try:
            args = json.loads(raw_arguments or "{}")
        except Exception:
            self._tracker.clear_context_reads()
            return
        if not isinstance(args, dict):
            self._tracker.clear_context_reads()
            return
        raw_paths: list[str] = []
        if isinstance(args.get("path"), str) and args["path"].strip():
            raw_paths.append(args["path"])
        edits = args.get("edits")
        if isinstance(edits, list):
            for item in edits:
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    raw_paths.append(item["path"])
        if not raw_paths:
            self._tracker.clear_context_reads()
            return
        self.invalidate_paths(raw_paths)

    def evict_call_ids(self, call_ids: Iterable[str]) -> None:
        """只驱逐上下文证据，保留已读文件版本与分页缓存。"""
        self._tracker.evict_context_call_ids(call_ids)

    def clear_read_cache(self) -> None:
        self._tracker.clear_context_reads()
