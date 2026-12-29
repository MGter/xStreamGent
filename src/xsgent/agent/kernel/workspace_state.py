"""统一工作区文件状态与上下文读取证据（WorkspaceState）。

统一管理工作区文件读取缓存，并显式区分两个正交状态：
1. ``disk_valid``：磁盘快照未变（完整磁盘版本与上次读取一致）；
2. ``in_context``：对应读取结果的 ``call_id`` 仍在模型当前上下文中
   （未被滚动压缩或 compaction 淘汰）。

只有 ``disk_valid and in_context`` 同时成立时，才允许重复读短路。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from xsgent.agent.file_state import FileStateTracker
from xsgent.agent.file_state_view import FileHintProjector
from xsgent.agent.kernel.contracts import AssembledContext, FileStamp, ReadRequest, ReadVisibility
from xsgent.agent.tools import ReadFileArgs, ToolContext


class WorkspaceState:
    """工作区文件状态与读缓存统一管理器（普通类，不造通用 VFS 抽象）。"""

    def __init__(
        self, *, root: Path, remote: Any = None, tracker: FileStateTracker | None = None
    ) -> None:
        self._root = root
        self._remote = remote
        self._tracker = tracker if tracker is not None else FileStateTracker()
        self._file_hints = FileHintProjector()
        self._hint_scope: str | None = None

    @property
    def tracker(self) -> FileStateTracker:
        """底层 FileStateTracker（用于写前一致性检查与快照自愈）。"""
        return self._tracker

    def resolve_read_call(
        self, tool_name: str, raw_arguments: str | None, *, context: ToolContext | None = None
    ) -> tuple[ReadRequest, FileStamp] | None:
        """从 ``read_file`` 调用参数解析读取请求与文件当前磁盘戳记。"""
        # 远端尚未回传实际交付范围，且本地 Path 不能解释远端平台路径；保守禁用去重。
        if tool_name != "read_file" or self._remote is not None:
            return None
        try:
            args = ReadFileArgs.model_validate_json(raw_arguments or "{}")
            if args.column != 1:
                return None
            path = (context.resolve_path(args.path) if context is not None
                    else (self._root / args.path).resolve())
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
        context_scope: str = "",
    ) -> ReadVisibility:
        """分别判定磁盘快照有效性（disk_valid）与模型上下文可见性（in_context）。"""
        if req.column != 1 or req.offset < 1 or (req.limit is not None and req.limit < 1):
            return ReadVisibility(disk_valid=False, in_context=False)
        stale_context: ReadVisibility | None = None
        reads = self._tracker.get_context_reads(
            Path(req.resolved_path), stamp=stamp.as_version(), root=self._root,
            context_scope=context_scope,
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

    def record_read_cache(
        self, req: ReadRequest, stamp: FileStamp, call_id: str, *,
        range_end: int, total_lines: int, context_scope: str = "",
    ) -> None:
        if req.column != 1 or not (req.offset <= range_end <= total_lines):
            return
        self._tracker.record_context_read(
            Path(req.resolved_path), offset=req.offset, limit=req.limit,
            stamp=stamp.as_version(), call_id=call_id,
            range_end=range_end, total_lines=total_lines, root=self._root,
            context_scope=context_scope,
        )

    def invalidate_paths(self, paths: Iterable[Path | str]) -> None:
        if self._remote is not None:
            self.clear_read_cache()
            return
        for raw in paths:
            try:
                p = Path(raw)
                resolved = p.resolve() if p.is_absolute() else (self._root / p).resolve()
                self._tracker.invalidate_path(resolved, root=self._root)
            except (OSError, RuntimeError, TypeError, ValueError):
                # An unresolvable target cannot justify retaining read evidence.
                self._tracker.clear_context_reads(root=self._root)

    def invalidate_for_write_args(self, raw_arguments: str | None) -> None:
        """解析 ``write_file`` / ``edit_file`` / ``multi_edit`` 参数并仅失效目标路径。"""
        try:
            args = json.loads(raw_arguments or "{}")
        except Exception:
            self._tracker.clear_context_reads(root=self._root)
            return
        if not isinstance(args, dict):
            self._tracker.clear_context_reads(root=self._root)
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
            self._tracker.clear_context_reads(root=self._root)
            return
        self.invalidate_paths(raw_paths)

    def evict_call_ids(self, call_ids: Iterable[str], *, context_scope: str | None = None) -> None:
        """只驱逐上下文证据，保留已读文件版本与分页缓存。"""
        self._tracker.evict_context_call_ids(
            call_ids, context_scope=context_scope, root=self._root
        )

    def clear_read_cache(self, *, context_scope: str | None = None) -> None:
        self._tracker.clear_context_reads(context_scope=context_scope, root=self._root)

    def _select_hint_scope(self, context_scope: str) -> None:
        if context_scope != self._hint_scope:
            self._hint_scope = context_scope
            self._file_hints.reset()

    def context_rebuilt(self, context_scope: str) -> None:
        """完整压缩后，失效本会话证据和提示投影，不影响同根的其他会话。"""
        self.clear_read_cache(context_scope=context_scope)
        self._select_hint_scope(context_scope)
        self._file_hints.reset()

    def apply_context_trim(
        self, context_scope: str, assembled: AssembledContext, *, enforce_hints: bool
    ) -> None:
        """统一接收上下文裁剪事实；不同作用域的磁盘记录仍共享。"""
        if assembled.hard_trimmed:
            self.clear_read_cache(context_scope=context_scope)
            self._select_hint_scope(context_scope)
            if enforce_hints:
                self._file_hints.retain_visible_hint(assembled.messages)
        elif assembled.compacted_tool_call_ids:
            self.evict_call_ids(assembled.compacted_tool_call_ids, context_scope=context_scope)

    def render_file_hint(
        self, context_scope: str, messages: Sequence[Any], *,
        edit_intent: bool, enforce: bool,
    ) -> tuple[str, dict[str, Any]]:
        self._select_hint_scope(context_scope)
        if enforce:
            self._file_hints.retain_visible_hint(messages)
        entries = self._tracker.snapshot(root=self._root)
        text = self._file_hints.render(entries, edit_intent=edit_intent)
        return text, self._file_hints.hint_payload(entries) if text else {}
