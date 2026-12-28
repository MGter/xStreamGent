"""工作区文件状态与读缓存管理器（WorkspaceState）。

统一管理工作区文件读取缓存，并显式区分两个正交状态：
1. ``disk_valid``：磁盘快照未变（mtime_ns + size 与上次读取一致）；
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

from xsgent.agent.kernel.contracts import CacheHit, FileStamp, ReadRequest, ReadVisibility


class WorkspaceState:
    """工作区文件状态与读缓存统一管理器（普通类，不造通用 VFS 抽象）。"""

    def __init__(self, *, root: Path, remote: Any = None, tracker: Any = None) -> None:
        self._root = root
        self._remote = remote
        self._tracker = tracker
        # (resolved_path, offset, limit) -> (mtime_ns, size, call_id)
        self._read_cache: dict[tuple[str, int, int | None], tuple[int, int, str]] = {}

    @property
    def tracker(self) -> Any:
        """底层 FileStateTracker（用于写前一致性检查与快照自愈）。"""
        return self._tracker

    def resolve_read_call(
        self, tool_name: str, raw_arguments: str | None
    ) -> tuple[ReadRequest, FileStamp] | None:
        """从 ``read_file`` 调用参数解析读取请求与文件当前磁盘戳记。"""
        if tool_name != "read_file":
            return None
        try:
            args = json.loads(raw_arguments or "{}")
            path = (self._root / str(args["path"])).resolve()
            if self._remote is not None:
                stamp = self._remote.call_sync("stat", {"path": str(path)})
                if not isinstance(stamp, list):
                    return None
                mtime_ns, size = int(stamp[0]), int(stamp[1])
            else:
                st = path.stat()
                mtime_ns, size = st.st_mtime_ns, st.st_size
        except Exception:
            return None
        column = args.get("column") or 1
        if not isinstance(column, int) or column > 1:
            return None
        offset = args.get("offset") or 1
        limit = args.get("limit")
        if not isinstance(offset, int) or not (limit is None or isinstance(limit, int)):
            return None
        return (
            ReadRequest(resolved_path=str(path), offset=offset, limit=limit, column=column),
            FileStamp(mtime_ns=mtime_ns, size=size),
        )

    def inspect_read_visibility(
        self,
        req: ReadRequest,
        stamp: FileStamp,
        *,
        is_in_context: Callable[[str], bool],
    ) -> ReadVisibility:
        """分别判定磁盘快照有效性（disk_valid）与模型上下文可见性（in_context）。"""
        if req.column > 1:
            return ReadVisibility(disk_valid=False, in_context=False)
        pair = stamp.as_pair()
        exact_key = (req.resolved_path, req.offset, req.limit)
        cached = self._read_cache.get(exact_key)
        if cached is not None and cached[:2] == pair:
            live = bool(is_in_context(cached[2]))
            return ReadVisibility(
                disk_valid=True,
                in_context=live,
                call_id=cached[2],
                is_subrange=False,
            )

        req_end = None if req.limit is None else (req.offset + req.limit - 1)
        disk_matched_stale_ctx: tuple[str, bool] | None = None
        for (c_path, c_offset, c_limit), (c_mtime, c_size, c_call_id) in self._read_cache.items():
            if c_path != req.resolved_path or (c_mtime, c_size) != pair:
                continue
            if c_offset > req.offset:
                continue
            if c_limit is not None and (req_end is None or req_end > (c_offset + c_limit - 1)):
                continue
            if is_in_context(c_call_id):
                return ReadVisibility(
                    disk_valid=True,
                    in_context=True,
                    call_id=c_call_id,
                    is_subrange=True,
                )
            if disk_matched_stale_ctx is None:
                disk_matched_stale_ctx = (c_call_id, True)

        if disk_matched_stale_ctx is not None:
            return ReadVisibility(
                disk_valid=True,
                in_context=False,
                call_id=disk_matched_stale_ctx[0],
                is_subrange=disk_matched_stale_ctx[1],
            )
        return ReadVisibility(disk_valid=False, in_context=False)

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

    def record_read_cache(self, req: ReadRequest, stamp: FileStamp, call_id: str) -> None:
        if req.column > 1:
            return
        self._read_cache[(req.resolved_path, req.offset, req.limit)] = (
            stamp.mtime_ns,
            stamp.size,
            call_id,
        )

    def invalidate_paths(self, paths: Iterable[Path | str]) -> None:
        if not self._read_cache:
            return
        targets: set[str] = set()
        for raw in paths:
            with contextlib.suppress(Exception):
                p = Path(raw)
                resolved = p.resolve() if p.is_absolute() else (self._root / p).resolve()
                targets.add(str(resolved))
        if not targets:
            return
        for key in [k for k in self._read_cache if k[0] in targets]:
            self._read_cache.pop(key, None)

    def invalidate_for_write_args(self, raw_arguments: str | None) -> None:
        """解析 ``write_file`` / ``edit_file`` / ``multi_edit`` 参数并仅失效目标路径。"""
        if not self._read_cache:
            return
        try:
            args = json.loads(raw_arguments or "{}")
        except Exception:
            self._read_cache.clear()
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
            self._read_cache.clear()
            return
        self.invalidate_paths(raw_paths)

    def evict_call_ids(self, call_ids: Iterable[str]) -> None:
        """上下文滚动压缩后仅驱逐已离开上下文的 call_id。"""
        drop_ids = set(call_ids)
        if not drop_ids or not self._read_cache:
            return
        for key in [k for k, v in self._read_cache.items() if v[2] in drop_ids]:
            self._read_cache.pop(key, None)

    def clear_read_cache(self) -> None:
        self._read_cache.clear()
