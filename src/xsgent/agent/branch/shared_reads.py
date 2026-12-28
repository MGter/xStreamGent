"""子代理共享已读文件摘要表与软超时自动收口交接（降低兄弟重叠读、父重读与超时白烧 token）。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from xsgent.agent.session import Session
    from xsgent.agent.tools import FileStateTracker


@dataclass(frozen=True)
class SharedReadEntry:
    """单条跨分支共享的已读文件摘要记录。"""

    rel_path: str
    reader_branch: str
    ranges: tuple[tuple[int, int | None], ...]
    total_lines: int | None
    digest: str | None
    edited: bool
    summary: str
    recorded_at: float


class SharedReadRegistry:
    """父会话与所有子代理/分支共享的已读文件摘要表（线程安全，不存源码全文）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, SharedReadEntry] = {}

    def record(
        self,
        rel_path: str,
        *,
        reader_branch: str,
        ranges: tuple[tuple[int, int | None], ...] = (),
        total_lines: int | None = None,
        digest: str | None = None,
        edited: bool = False,
        summary: str = "",
    ) -> None:
        norm = rel_path.replace("\\", "/").lstrip("./")
        if not norm:
            return
        with self._lock:
            prev = self._entries.get(norm)
            merged_edited = edited or (prev.edited if prev is not None else False)
            merged_summary = summary.strip() or (prev.summary if prev is not None else "")
            self._entries[norm] = SharedReadEntry(
                rel_path=norm,
                reader_branch=reader_branch,
                ranges=ranges or (prev.ranges if prev is not None else ()),
                total_lines=total_lines if total_lines is not None else (
                    prev.total_lines if prev is not None else None
                ),
                digest=digest or (prev.digest if prev is not None else None),
                edited=merged_edited,
                summary=merged_summary[:160],
                recorded_at=time.time(),
            )

    def ingest_tracker(
        self,
        tracker: FileStateTracker | None,
        *,
        root: Path,
        reader_branch: str,
    ) -> int:
        """从 FileStateTracker 导入已读/已改文件摘要，返回导入条数。"""
        if tracker is None:
            return 0
        resolved_root = root.resolve(strict=False)
        records = getattr(tracker, "_records", None)
        if not isinstance(records, dict):
            return 0
        count = 0
        for rec in list(records.values()):
            path = getattr(rec, "path", None)
            if not isinstance(path, Path):
                continue
            try:
                rel = path.resolve(strict=False).relative_to(resolved_root).as_posix()
            except ValueError:
                continue
            ranges = tuple(
                (int(s), int(e) if e is not None else None)
                for s, e in (getattr(rec, "ranges", None) or ())
            )
            self.record(
                rel,
                reader_branch=reader_branch,
                ranges=ranges,
                total_lines=getattr(rec, "total_lines", None),
                digest=getattr(rec, "digest", None),
                edited=bool(getattr(rec, "edited", False)),
                summary=_compact_file_outline(path),
            )
            count += 1
        return count

    def entries(self, *, exclude_branch: str | None = None) -> list[SharedReadEntry]:
        with self._lock:
            items = list(self._entries.values())
        if exclude_branch:
            items = [e for e in items if e.reader_branch != exclude_branch]
        items.sort(key=lambda e: (-e.recorded_at, e.rel_path))
        return items

    def format_brief(
        self,
        *,
        exclude_branch: str | None = None,
        max_entries: int = 24,
    ) -> str:
        """渲染紧凑的共享已读文件摘要表，注入子代理提示词以避免兄弟重叠读。"""
        items = self.entries(exclude_branch=exclude_branch)[: max(1, max_entries)]
        if not items:
            return ""
        lines = [
            "<shared_read_files>",
            "以下文件已由父会话或其他分支读取"
            "（如无必要请避免重复整文件 read_file，按需定向读取即可）：",
        ]
        for e in items:
            tag = "已修改" if e.edited else "已读"
            loc = f"{e.total_lines}行" if e.total_lines else ""
            meta = " · ".join(x for x in (tag, loc, f"by {e.reader_branch}") if x)
            sum_part = f" — {e.summary}" if e.summary else ""
            lines.append(f"- `{e.rel_path}` ({meta}){sum_part}")
        lines.append("</shared_read_files>")
        return "\n".join(lines)


def _compact_file_outline(path: Path) -> str:
    """轻量提取文件大纲（最多 120 字符），失败时静默返回空串。"""
    try:
        if not path.is_file() or path.stat().st_size > 256_000:
            return ""
        from xsgent.agent.read_budget import outline_for

        text = path.read_text(encoding="utf-8", errors="replace")
        outline = outline_for(path, text, max_chars=120)
        return outline.strip()
    except Exception:
        return ""


def synthesize_timeout_handoff(
    child_session: Session,
    child_tracker: FileStateTracker | None,
    *,
    root: Path,
    branch_id: str,
    timeout_seconds: float,
) -> str:
    """子代理超时时提取已产出的部分结论、已读/已改文件与最近工具调用，避免白烧 token。"""
    resolved_root = root.resolve(strict=False)
    read_files: list[str] = []
    edited_files: list[str] = []
    records = getattr(child_tracker, "_records", None) if child_tracker is not None else None
    if isinstance(records, dict):
        for rec in records.values():
            p = getattr(rec, "path", None)
            if not isinstance(p, Path):
                continue
            try:
                rel = p.resolve(strict=False).relative_to(resolved_root).as_posix()
            except ValueError:
                rel = str(p)
            if getattr(rec, "edited", False):
                edited_files.append(rel)
            else:
                read_files.append(rel)

    last_assistant_text = ""
    recent_tools: list[str] = []
    messages: list[Any] = getattr(child_session, "messages", None) or []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "assistant":
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                last_assistant_text = content.strip()
            for tc in msg.get("tool_calls") or []:
                if isinstance(tc, dict):
                    raw_fn = tc.get("function")
                    fn: dict[str, Any] = raw_fn if isinstance(raw_fn, dict) else {}
                    tname = str(tc.get("name") or fn.get("name") or "").strip()
                    if tname:
                        recent_tools.append(tname)

    lines = [
        f"[软超时自动收口交接 · 分支 {branch_id} · 超时 {timeout_seconds:g}s]",
        "子代理在预算到期前未能完成最终汇总，以下为已自动保留的阶段性成果：",
    ]
    if edited_files:
        edited_preview = ", ".join(sorted(edited_files)[:12])
        lines.append(f"- 已修改文件（{len(edited_files)}）：{edited_preview}")
    if read_files:
        lines.append(f"- 已读取文件（{len(read_files)}）：" + ", ".join(sorted(read_files)[:15]))
    if recent_tools:
        lines.append("- 最近工具调用：" + " → ".join(recent_tools[-8:]))
    if last_assistant_text:
        excerpt = last_assistant_text[-1200:]
        lines.append(f"- 最近阶段性结论：\n{excerpt}")
    else:
        lines.append("- 最近阶段性结论：（子代理尚在工具探索阶段，未输出正文总结）")
    return "\n".join(lines)
