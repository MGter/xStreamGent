"""设计 0030 §4 P0-2：文件状态提示投影（L1，仅负责把可信记录投影为模型尾部提示）。

提示只在“状态发生改变且存在编辑意图”时输出，按最近编辑、目标文件与过期状态排序，
最多 8 项、合计估算不超过 256 Token；超额省略低优先级项。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from xsgent.agent.context import estimate_tokens

HINT_MAX_ITEMS = 8
HINT_TOKEN_BUDGET = 256
HINT_HEADER = "文件状态提示（优先最近编辑/目标文件/过期状态；过期请先重新读取）："

_STATE_LABELS: dict[str, str] = {
    "edited": "本回合已修改，版本已同步",
    "stale": "已被外部修改或状态过期，请重新读取后再修改",
    "partial": "仅读取了部分范围，使用前注意未读内容",
    "unknown": "状态未知，请重新读取",
    "clean": "已读取，可直接修改",
}


@dataclass(frozen=True)
class FileStateEntry:
    """供投影使用的单文件状态摘要（不包含源码内容）。"""

    path: str
    state: str = "clean"  # edited / stale / partial / unknown / clean
    version: int = 0
    edited_seq: int = 0
    ranges: tuple[tuple[int, int | None], ...] = ()
    partial: bool = False
    stale: bool = False
    source: str = ""


def _entry_label(entry: FileStateEntry) -> str:
    label = _STATE_LABELS.get(entry.state, entry.state)
    if entry.state == "partial" and entry.ranges:
        parts = []
        for start, end in entry.ranges[:3]:
            end_txt = str(end) if end is not None else "EOF"
            parts.append(f"{start}-{end_txt}")
        label = f"仅读取第 {'、'.join(parts)} 行，使用前注意未读内容"
    return f"- {entry.path}（{label}）"


def _sort_key(
    entry: FileStateEntry, target_order: dict[str, int]
) -> tuple[int, int, str]:
    if entry.state == "edited" or entry.edited_seq:
        return (0, -entry.edited_seq, entry.path)
    if entry.path in target_order:
        return (1, target_order[entry.path], entry.path)
    if entry.state == "stale":
        return (2, -entry.version, entry.path)
    if entry.state in ("partial", "unknown"):
        return (3, -entry.version, entry.path)
    return (4, -entry.version, entry.path)


def _candidate_entries(
    entries: Sequence[FileStateEntry], target_order: dict[str, int]
) -> list[FileStateEntry]:
    by_path: dict[str, FileStateEntry] = {}
    for entry in entries:
        if not entry.path:
            continue
        # 普通干净文件且非目标不入提示
        if entry.state == "clean" and not entry.edited_seq and entry.path not in target_order:
            continue
        existing = by_path.get(entry.path)
        if existing is None or _sort_key(entry, target_order) < _sort_key(
            existing, target_order
        ):
            by_path[entry.path] = entry
    ordered = sorted(by_path.values(), key=lambda e: _sort_key(e, target_order))
    return ordered


def hint_signature(entries: Sequence[FileStateEntry]) -> str:
    """状态签名：路径 + 状态 + 版本；相同状态不重复发送提示。"""
    raw = "\n".join(
        f"{e.path}|{e.state}|{e.version}|{e.edited_seq}|{e.partial}|{e.stale}"
        for e in sorted(entries, key=lambda item: item.path)
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def project_file_hints(
    entries: Sequence[FileStateEntry],
    *,
    target_paths: Sequence[str] = (),
    max_items: int = HINT_MAX_ITEMS,
    token_budget: int = HINT_TOKEN_BUDGET,
) -> str:
    """生成受 8 项 / 256 Token 约束的提示文本；超额省略低优先级项。"""
    target_order = {p: i for i, p in enumerate(target_paths)}
    candidates = _candidate_entries(entries, target_order)
    if not candidates:
        return ""
    lines: list[str] = []
    used_tokens = estimate_tokens(HINT_HEADER)
    for selected, entry in enumerate(candidates):
        if selected >= max_items:
            break
        line = _entry_label(entry)
        line_tokens = estimate_tokens(line)
        if lines and used_tokens + line_tokens > token_budget:
            break
        lines.append(line)
        used_tokens += line_tokens
    while lines:
        omitted_line = (
            f"…另有 {len(candidates) - len(lines)} 项已省略（低优先级）"
            if len(candidates) > len(lines)
            else ""
        )
        full = HINT_HEADER + "\n" + "\n".join([*lines, omitted_line] if omitted_line else lines)
        if estimate_tokens(full) <= token_budget:
            break
        lines.pop()
    final_omitted = len(candidates) - len(lines)
    if final_omitted > 0:
        lines.append(f"…另有 {final_omitted} 项已省略（低优先级）")
    return HINT_HEADER + "\n" + "\n".join(lines)


@dataclass
class FileHintProjector:
    """状态改变 + 编辑意图才发送的投影器（压缩后可 reset 从可信记录重建）。"""

    last_signature: str = field(default="", init=False)

    def reset(self) -> None:
        self.last_signature = ""

    def render(
        self,
        entries: Sequence[FileStateEntry],
        *,
        edit_intent: bool,
        target_paths: Sequence[str] = (),
    ) -> str:
        if not edit_intent:
            return ""
        text = project_file_hints(entries, target_paths=target_paths)
        if not text:
            return ""
        # 同一投影内容没有新的信息；内部记录版本更新不必让模型重读同一文字。
        signature = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if signature == self.last_signature:
            return ""
        self.last_signature = signature
        return text

    def retain_visible_hint(self, messages: Sequence[Any]) -> None:
        """只在当前历史/请求仍含对应提示时保留去重状态。"""
        if not self.last_signature:
            return
        prefix = "[文件状态提示]\n"
        for message in reversed(messages):
            if isinstance(message, dict) and message.get("role") == "user":
                content = message.get("content")
                if isinstance(content, str) and content.startswith(prefix):
                    signature = hashlib.sha256(content[len(prefix):].encode("utf-8")).hexdigest()
                    if signature == self.last_signature:
                        return
                    break
        self.reset()

    def hint_payload(self, entries: Sequence[FileStateEntry]) -> dict[str, Any]:
        """观测/遥测用的维度摘要（不含源码）。"""
        return {
            "items": len(entries),
            "stale": sum(1 for e in entries if e.stale),
            "partial": sum(1 for e in entries if e.partial),
            "edited": sum(1 for e in entries if e.edited_seq),
        }
