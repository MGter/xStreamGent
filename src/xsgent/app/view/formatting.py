"""界面无关的格式化工具：diff 识别与着色、write_file 变更摘要、调用参数美化。"""

from __future__ import annotations

import difflib
import json
import re
from dataclasses import dataclass
from pathlib import Path

from xsgent.llm import ToolCall

# 审批弹窗里最多展示的 diff 行数（头部摘要之外）
_CHANGE_DIFF_LINES = 8
# 审批弹窗里调用参数的最大展示字符数（超出截断）
_ARGS_MAX_CHARS = 600


_NUMBERED_LINE = re.compile(r"^ *(\d+)\t")


def split_numbered_lines(text: str) -> tuple[str, str, int] | None:
    """拆开 read_file / read_symbol 的 ``行号\t内容`` 输出。

    返回 (标题行, 去掉行号的正文, 起始行号)；标题行是正文前不带行号的说明
    （read_symbol 的 ``路径:范围 种类 名字``），没有时为空串。不是这种格式时返回 None。
    """
    lines = text.splitlines()
    header: list[str] = []
    body: list[str] = []
    start: int | None = None
    for line in lines:
        match = _NUMBERED_LINE.match(line)
        if match is None:
            if start is None and not header:  # 正文前最多一行标题
                header.append(line)
                continue
            if line.startswith("...[") and body:  # 末尾的分页/截断提示
                break
            return None
        if start is None:
            start = int(match.group(1))
        body.append(line[match.end() :])
    if start is None:
        return None
    return "\n".join(header), "\n".join(body), start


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
        return "#6cb6ff"
    if line.startswith("+"):
        return "#3fb950"
    if line.startswith("-"):
        return "#f85149"
    return None


THINKING_PREFIX = "💭 "  # 思考过程那条系统行的开头
_OPEN_LINES = 14  # 多行系统消息不超过这么多行时默认展开


def opens_by_default(message: str, *, folded: bool = False) -> bool:
    """多行系统消息是否默认展开：思考过程总是展开；显式 folded=True 或超过行数阈值的长文收起。"""
    first, _, rest = message.partition("\n")
    if first.startswith(THINKING_PREFIX):
        return True
    if folded:
        return False
    return rest.count("\n") < _OPEN_LINES


# 改文件的工具结果默认展开时最多显示的行数（新建文件按内容逐行显示为新增）
CHANGE_VIEW_LINES = 120
_FILE_TOOLS = ("write_file", "edit_file", "multi_edit")


@dataclass(frozen=True)
class ChangeView:
    """write_file / edit_file 结果里的增删：界面默认展开显示，像 Claude Code 那样。"""

    path: str
    new_file: bool
    added: int
    removed: int
    lines: tuple[str, ...]  # 默认展开时显示的 diff 行（含 ---/+++/@@ 头），超出上限截断
    truncated: bool
    full_lines: tuple[str, ...] = ()  # 完整 diff 行；Ctrl+O 全展开时使用
    hidden_lines: int = 0  # lines 之外还剩多少行


def change_view(call: ToolCall | None, result: str | None) -> ChangeView | None:
    """从改文件工具的调用与结果里取出增删；不是改文件、失败或没有改动时返回 None。"""
    if call is None or call.name not in _FILE_TOOLS or not result:
        return None
    if result.startswith("错误：") or not result.startswith(("已编辑", "已写入")):
        return None
    try:
        args = json.loads(call.arguments or "{}")
    except json.JSONDecodeError:
        return None
    path = args.get("path") if isinstance(args, dict) else None
    if not isinstance(path, str):
        return None
    body = result.splitlines()[1:]
    if looks_like_diff("\n".join(body)):
        while body and not body[0].startswith("--- "):
            body.pop(0)
        diff: list[str] = []
        for line in body:  # diff 之后可能跟着语法检查等说明，到那里为止
            if not line.startswith((" ", "+", "-", "@", "\\")):
                break
            diff.append(line)
        omitted = any(line.startswith("...[diff 还有") for line in body)
        added = sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
        removed = sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
        full = tuple(diff)
        shown = full[:CHANGE_VIEW_LINES]
        hidden = max(0, len(full) - len(shown))
        truncated = omitted or hidden > 0
        return ChangeView(
            path, False, added, removed, shown, truncated, full_lines=full, hidden_lines=hidden
        )
    content = args.get("content")
    if call.name != "write_file" or not isinstance(content, str) or "覆盖原文件" in result:
        return None
    if "内容与原文件相同" in result:
        return None
    rows = content.splitlines()
    headers = [f"+++ b/{path}", f"@@ -0,0 +1,{len(rows)} @@"]
    full = tuple(headers + ["+" + row for row in rows])
    shown = full[: CHANGE_VIEW_LINES + len(headers)]
    hidden = max(0, len(full) - len(shown))
    return ChangeView(
        path,
        True,
        len(rows),
        0,
        shown,
        hidden > 0,
        full_lines=full,
        hidden_lines=hidden,
    )


# 工具行里排在最前、不写参数名的主参数；正文类参数（内容在展开后看）不上工具行
_MAIN_ARGUMENTS = ("command", "pattern", "path", "query", "url", "symbol", "name", "description")
_BODY_ARGUMENTS = frozenset({"content", "old_string", "new_string", "prompt"})


def call_brief(call: ToolCall, *, max_chars: int = 160) -> str:
    """工具行上的一行参数：主参数直接写值，其余写成 键=值；解析不了时退回原文。"""
    try:
        arguments = json.loads(call.arguments or "{}")
    except json.JSONDecodeError:
        arguments = None
    if not isinstance(arguments, dict):
        return " ".join(call.arguments.split())[:max_chars]
    main = next((key for key in _MAIN_ARGUMENTS if arguments.get(key)), None)
    parts = [str(arguments[main])] if main else []
    for key, value in arguments.items():
        if key == main or key in _BODY_ARGUMENTS or value is None:
            continue
        shown = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        parts.append(f"{key}={shown}")
    text = " ".join(" ".join(parts).split())
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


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
    """按 write_file / edit_file 的参数计算新旧内容差异。

    其他工具、参数不合法、文件在工作区外或读取失败时返回 None；
    工作区外的文件绝不读取旧内容，避免借审批弹窗探测文件。
    """
    if call is None or call.name not in ("write_file", "edit_file", "multi_edit"):
        return None
    try:
        args = json.loads(call.arguments or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(args, dict):
        return None
    raw_path = args.get("path")
    content = args.get("content")
    if call.name in ("edit_file", "multi_edit"):
        content = ""  # 占位，读到旧内容后再按替换规则算出新内容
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
        if call.name == "multi_edit":
            old_text = resolved.read_bytes().decode("utf-8")
        else:
            old_text = resolved.read_text(encoding="utf-8") if existed else ""
    except (OSError, UnicodeDecodeError, RuntimeError):
        return None
    if call.name == "multi_edit":
        from xsgent.agent.tools import MultiEditArgs, ToolError, _apply_edit

        try:
            content = old_text
            for edit in MultiEditArgs.model_validate(args).edits:
                content, _ = _apply_edit(content, raw_path, edit)
        except (ValueError, ToolError):
            return None
    elif call.name == "edit_file":
        old_string = args.get("old_string")
        new_string = args.get("new_string")
        if not existed or not isinstance(old_string, str) or not isinstance(new_string, str):
            return None
        if not old_string or old_string not in old_text:
            return None
        count = -1 if args.get("replace_all") is True else 1
        content = old_text.replace(old_string, new_string, count)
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
    added = sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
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
