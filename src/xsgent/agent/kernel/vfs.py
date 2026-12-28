"""子系统 3：工作区文件状态与页缓存（WorkspaceVFS）。

作为工作区读取去重与失效的单一真相源（Single Source of Truth）：
- 支持完全匹配与同版本子范围覆盖命中（Page Cache）；
- 写文件后仅失效对应路径的脏页，不再清空无关文件；
- 支持按滚动压缩后的 ``call_id`` 精准驱逐缓存。
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from xsgent.agent.kernel.contracts import CacheHit, FileStamp, ReadRequest


class WorkspaceVFS:
    """工作区页缓存与路径级失效管理器（满足 WorkspaceVFSProtocol）。"""

    def __init__(self, *, root: Path, remote: Any = None) -> None:
        self._root = root
        self._remote = remote
        # (resolved_path, offset, limit) -> (mtime_ns, size, call_id)
        self._read_cache: dict[tuple[str, int, int | None], tuple[int, int, str]] = {}

    def resolve_read_call(
        self, tool_name: str, raw_arguments: str | None
    ) -> tuple[ReadRequest, FileStamp] | None:
        """从 ``read_file`` 调用参数解析可缓存的读取请求与文件当前戳记。"""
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

    def lookup_read_cache(
        self,
        req: ReadRequest,
        stamp: FileStamp,
        *,
        is_result_live: Callable[[str], bool],
    ) -> CacheHit | None:
        """命中完全相同范围或已被同版本更大范围覆盖的缓存。"""
        if req.column > 1:
            return None
        pair = stamp.as_pair()
        exact_key = (req.resolved_path, req.offset, req.limit)
        cached = self._read_cache.get(exact_key)
        if cached is not None and cached[:2] == pair and is_result_live(cached[2]):
            return CacheHit(call_id=cached[2], is_subrange=False)

        req_end = None if req.limit is None else (req.offset + req.limit - 1)
        for (c_path, c_offset, c_limit), (c_mtime, c_size, c_call_id) in self._read_cache.items():
            if c_path != req.resolved_path or (c_mtime, c_size) != pair:
                continue
            if c_offset > req.offset:
                continue
            if c_limit is not None and (req_end is None or req_end > (c_offset + c_limit - 1)):
                continue
            if is_result_live(c_call_id):
                return CacheHit(call_id=c_call_id, is_subrange=True)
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
        drop_ids = set(call_ids)
        if not drop_ids or not self._read_cache:
            return
        for key in [k for k, v in self._read_cache.items() if v[2] in drop_ids]:
            self._read_cache.pop(key, None)

    def clear_read_cache(self) -> None:
        self._read_cache.clear()
