"""TUI 专用格式化：diff 识别与着色、write_file 变更摘要、调用参数美化。"""

from __future__ import annotations

import difflib
import json
from dataclasses import dataclass
from pathlib import Path

from xsgent.llm import ToolCall

# 审批弹窗里最多展示的 diff 行数（头部摘要之外）
_CHANGE_DIFF_LINES = 8
# 审批弹窗里调用参数的最大展示字符数（超出截断）
_ARGS_MAX_CHARS = 600


def looks_like_diff(text: str) -> bool:
    """判断工具结果是不是 unified diff（git diff 或普通 diff）。"""
    lines = text.splitlines()
    if any(line.startswith("diff --git ") for line in lines):
        return True
    has_old = any(line.startswith("--- ") for line in lines)
    has_new = any(line.startswith("+++ ") for line in lines)
    has_hunk = any(line.startswith("@@") for line in lines)
    return has_old and has_new and has_hunk


def diff_line_style(line: str) -> str | None:
    """给 unified diff 的每一行挑 Rich 样式；普通上下文行返回 None（用暗色）。"""
    if line.startswith(
        (
            "diff --git ",
            "index ",
            "--- ",
            "+++ ",
            "Index: ",
            "new file mode",
            "deleted file mode",
            "similarity index",
            "rename ",
        )
    ):
        return "bold"
    if line.startswith("@@"):
        return "cyan"
    if line.startswith("+"):
        return "green"
    if line.startswith("-"):
        return "red"
    return None


def prettify_arguments(call: ToolCall, *, max_chars: int = _ARGS_MAX_CHARS) -> str:
    """把调用参数转成缩进 JSON 文本；解析失败原样显示，太长时截断。"""
    try:
        parsed = json.loads(call.arguments or "{}")
        text = json.dumps(parsed, ensure_ascii=False, indent=2)
    except json.JSONDecodeError:
        text = call.arguments
    if len(text) > max_chars:
        text = text[:max_chars] + "\n…（参数较长，已截断）"
    return text


@dataclass(frozen=True)
class FileChange:
    """write_file 调用的新旧差异摘要（审批弹窗用）。"""

    path: str
    new_file: bool
    added: int
    removed: int
    old_lines: int
    new_lines: int
    diff_lines: tuple[str, ...]
    truncated: bool


def write_file_change(call: ToolCall | None, root: Path) -> FileChange | None:
    """按 write_file 的参数计算新旧内容差异。

    非 write_file、参数不合法、文件在工作区外或读取失败时返回 None；
    工作区外的文件绝不读取旧内容，避免借审批弹窗探测文件。
    """
    if call is None or call.name != "write_file":
        return None
    try:
        args = json.loads(call.arguments or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(args, dict):
        return None
    raw_path = args.get("path")
    content = args.get("content")
    if not isinstance(raw_path, str) or not isinstance(content, str) or not raw_path:
        return None
    try:
        base = root.resolve()
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = base / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(base):
            return None
        existed = resolved.is_file()
        old_text = resolved.read_text(encoding="utf-8") if existed else ""
    except (OSError, UnicodeDecodeError, RuntimeError):
        return None
    old_lines = old_text.splitlines()
    new_lines = content.splitlines()
    diff = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{raw_path}",
            tofile=f"b/{raw_path}",
            lineterm="",
            n=2,
        )
    )
    added = sum(
        1 for line in diff if line.startswith("+") and not line.startswith("+++")
    )
    removed = sum(
        1 for line in diff if line.startswith("-") and not line.startswith("---")
    )
    body = [
        line
        for line in diff
        if line.startswith(("+", "-", " ")) and not line.startswith(("--- ", "+++ "))
    ]
    return FileChange(
        path=raw_path,
        new_file=not existed,
        added=added,
        removed=removed,
        old_lines=len(old_lines),
        new_lines=len(new_lines),
        diff_lines=tuple(body[:_CHANGE_DIFF_LINES]),
        truncated=len(body) > _CHANGE_DIFF_LINES,
    )
