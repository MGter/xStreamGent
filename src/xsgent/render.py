"""终端渲染：给用户、模型、工具和用量各自一个清晰的视觉身份。

模型文本必须流式输出，所以这里不做整段 Markdown 重排，也不画需要预先知道
高度的边框；只用带样式的角色标签、缩进和留白区分来源。所有内容都通过
rich 的 Text 输出，终端不支持颜色时会自动退化成纯文本标签。

助手文本按“完整块”做 Markdown 排版：空行分隔的普通块、代码围栏在收齐后
立即渲染；还没收齐的残余文本在工具调用、用量输出或回合结束时补渲染。这样
既能用上 Markdown 的标题/列表/代码高亮，又不会在流式过程中把半截语法印出来。
"""

from __future__ import annotations

from typing import Protocol

from rich.console import Console
from rich.markdown import Markdown
from rich.text import Text

from xsgent.agent.approval import format_tool_call
from xsgent.config import DEFAULT_AGENT_NAME, DEFAULT_USER_NAME
from xsgent.llm import TokenUsage, ToolCall

# 工具结果默认只展开前 3 行；完整结果仍然回传给模型
TOOL_RESULT_PREVIEW_LINES = 3
# 预览最多保留的字符数（防止单行超长内容刷屏）
TOOL_RESULT_PREVIEW_CHARS = 300


class ChatRenderer(Protocol):
    """聊天输出接口：行模式 TerminalRenderer 与 TUI 渲染器都实现同一组方法。"""

    user_name: str
    agent_name: str

    def set_names(
        self, *, user_name: str | None = None, agent_name: str | None = None
    ) -> None: ...

    def set_context(
        self, *, model: str | None = None, permission: str | None = None
    ) -> None: ...

    def user(self, message: str) -> None: ...

    def text(self, chunk: str) -> None: ...

    def tool_call(self, call: ToolCall) -> None: ...

    def tool_result(self, call: ToolCall, result: str) -> None: ...

    def usage(self, turn_usage: TokenUsage, total_usage: TokenUsage) -> None: ...

    def notice(self, message: str) -> None: ...

    def warning(self, message: str) -> None: ...

    def error(self, message: str) -> None: ...

    def info(self, message: str, *, style: str = "dim") -> None: ...

    def finish(self) -> None: ...


def format_count(value: int) -> str:
    """把计数转成带 K/M/B/T/P 递进单位的短文本，例如 17165 -> 17.2K。"""
    if value < 1000:
        return str(value)
    scaled = float(value)
    units = ("K", "M", "B", "T", "P")
    for index, unit in enumerate(units):
        scaled /= 1000.0
        rounded = round(scaled, 1)
        if rounded < 1000.0 or index == len(units) - 1:
            text = f"{rounded:.1f}".rstrip("0").rstrip(".")
            return f"{text}{unit}"
    return str(value)


def tool_result_preview_parts(
    result: str,
    *,
    max_lines: int = TOOL_RESULT_PREVIEW_LINES,
    max_chars: int = TOOL_RESULT_PREVIEW_CHARS,
) -> tuple[str, str]:
    """把工具结果切成 (预览正文, 省略提示后缀)。

    后缀为空串表示没有省略；否则可能是直接接在末尾的“后续省略”提示，
    或以换行开头的“还有 N 行”提示。调用方按自己的排版决定怎么接。
    """
    lines = result.splitlines() or [""]
    hidden_lines = max(0, len(lines) - max_lines)
    preview = "\n".join(lines[:max_lines])
    truncated_chars = len(preview) > max_chars
    if truncated_chars:
        preview = preview[:max_chars]
    if truncated_chars and hidden_lines:
        suffix = f"…（后续省略，另有 {hidden_lines} 行未显示）"
    elif truncated_chars:
        suffix = "…（后续省略）"
    elif hidden_lines:
        suffix = f"\n…（还有 {hidden_lines} 行未显示，完整结果已传给模型）"
    else:
        suffix = ""
    return preview, suffix


def format_tool_result_preview(result: str) -> str:
    """工具结果预览：默认最多 3 行，超出部分只统计行数。"""
    preview, suffix = tool_result_preview_parts(result)
    return preview + suffix


def _fence_marker(line: str) -> str | None:
    """识别 Markdown 代码围栏的开头（``` 或 ~~~，至少 3 个）。"""
    stripped = line.strip()
    for char in ("`", "~"):
        run = len(stripped) - len(stripped.lstrip(char))
        if run >= 3:
            return char * run
    return None


def _closes_fence(line: str, marker: str) -> bool:
    """判断这一行是否闭合了给定围栏（只由同种围栏字符组成，长度不少于开头）。"""
    stripped = line.strip()
    return len(stripped) >= len(marker) and all(ch == marker[0] for ch in stripped)


def _split_complete_blocks(text: str) -> tuple[list[str], str]:
    """把缓冲区切成已经收齐的 Markdown 块，返回 (完整块列表, 残余文本)。

    普通块以空行分隔；代码围栏在闭合后立即成块，不要求后面有空行。
    """
    blocks: list[str] = []
    current: list[str] = []
    fence: str | None = None
    for line in text.splitlines(keepends=True):
        if fence is None:
            marker = _fence_marker(line)
            if marker is not None:
                fence = marker
                current.append(line)
                continue
            if not line.strip():
                if current:
                    blocks.append("".join(current))
                    current = []
                continue
            current.append(line)
        else:
            current.append(line)
            if _closes_fence(line, fence):
                blocks.append("".join(current))
                current = []
                fence = None
    return blocks, "".join(current)


class TerminalRenderer:
    """按“块”渲染一轮对话：用户提问、模型回答、工具调用与结果、用量。

    模型回答可能分多次到达（中间夹着工具调用），每次开始输出文本时打印
    一个 `● <助手名称>` 标签；工具调用和结果缩进在模型文本之下，用量用暗色脚注。
    """

    def __init__(
        self,
        console: Console,
        *,
        user_name: str = DEFAULT_USER_NAME,
        agent_name: str = DEFAULT_AGENT_NAME,
    ) -> None:
        self._console = console
        self.user_name = user_name
        self.agent_name = agent_name
        self._model = ""  # 当前模型名，用于用量脚注
        self._permission = ""  # 当前权限预设/状态，用于用量脚注
        self._at_line_start = True  # 当前光标是否位于一行开头
        self._section = ""  # 上一个输出块的类型，用于决定是否空行
        self._has_output = False  # 本次运行是否已经输出过内容
        self._last_blank = False  # 上一行是否已经是空行，避免连续空行
        self._assistant_open = False  # 模型文本是否正在流式输出中
        self._text_buffer = ""  # 还没凑成完整 Markdown 块的模型文本

    def set_names(self, *, user_name: str | None = None, agent_name: str | None = None) -> None:
        """更新聊天双方的显示名称。"""
        if user_name is not None:
            self.user_name = user_name
        if agent_name is not None:
            self.agent_name = agent_name

    def set_context(self, *, model: str | None = None, permission: str | None = None) -> None:
        """设置用量脚注里附带的模型名和权限状态。"""
        if model is not None:
            self._model = model
        if permission is not None:
            self._permission = permission

    # ---- 基础排版 ---------------------------------------------------------

    def _write(self, text: Text | str, *, end: str = "\n") -> None:
        """打印一段内容并更新行状态。"""
        self._console.print(text, end=end, highlight=False, markup=False)
        # end 为空表示流式片段：是否到行首要看这一段内容本身的结尾。
        self._at_line_start = (
            end.endswith("\n") if end else isinstance(text, str) and text.endswith("\n")
        )
        if text:
            self._has_output = True
            if not (isinstance(text, str) and text == ""):
                self._last_blank = False

    def _ensure_newline(self) -> None:
        """流式文本可能停在行中间，开始新块前先补一个换行。"""
        if not self._at_line_start:
            self._console.print()
            self._at_line_start = True

    def _blank_line(self) -> None:
        """在已经输出过内容时补一个空行；连续调用不会叠加。"""
        self._ensure_newline()
        if self._has_output and not self._last_blank:
            self._console.print()
            self._last_blank = True

    def _begin_block(self, section: str, *, separate: bool = True) -> None:
        """开始一个新块：收尾上一段并可选地空一行。"""
        self._ensure_newline()
        if separate and self._section != section:
            self._blank_line()
        self._section = section

    # ---- Markdown 缓冲 ----------------------------------------------------

    def _print_markdown_block(self, text: str) -> None:
        """渲染一个完整的 Markdown 块；首次输出时补助手标签。"""
        if not text.strip():
            return
        if not self._assistant_open:
            self._begin_block("assistant")
            self._write(Text(f"● {self.agent_name}", style="bold green"))
            self._assistant_open = True
            self._section = "assistant"
        self._ensure_newline()
        self._console.print(Markdown(text.strip("\n"), justify="left"))
        self._at_line_start = True
        self._has_output = True
        self._last_blank = False

    def _flush_ready_blocks(self) -> None:
        """把缓冲区里已经完整的 Markdown 块打印出来。"""
        if not self._text_buffer:
            return
        blocks, remaining = _split_complete_blocks(self._text_buffer)
        if not blocks:
            return
        self._text_buffer = remaining
        for block in blocks:
            self._print_markdown_block(block)

    def _flush_markdown(self) -> None:
        """把缓冲区剩余文本作为最后一个块渲染（工具调用/回合结束前调用）。"""
        if not self._text_buffer:
            return
        text = self._text_buffer
        self._text_buffer = ""
        self._print_markdown_block(text)

    # ---- 各个角色 ---------------------------------------------------------

    def user(self, message: str) -> None:
        """在单次任务模式里回显用户问题，让输出自带上下文。"""
        self._flush_markdown()
        self._begin_block("user")
        # 行首的“用户名称 ›”是提问者，正文用普通字重，避免整屏都像警告。
        self._write(Text.assemble((f"{self.user_name} › ", "bold cyan"), (message, "")))

    def text(self, chunk: str) -> None:
        """接收模型文本增量：缓冲到完整 Markdown 块后立即排版输出。"""
        if not chunk:
            return
        self._text_buffer += chunk
        self._flush_ready_blocks()

    def tool_call(self, call: ToolCall) -> None:
        """展示模型请求的工具调用：缩进、工具名加粗、参数变暗。"""
        self._flush_markdown()
        self._assistant_open = False
        self._begin_block("tool")
        rendered = format_tool_call(call)
        # format_tool_call 以工具名开头；拆开是为了只加粗工具名。
        name = call.name
        args = rendered[len(name) :].lstrip() if rendered.startswith(name) else ""
        line = Text.assemble(
            ("  ▸ ", "bold cyan"),
            ("工具调用", "bold cyan"),
            ("  ", ""),
            (name, "bold"),
        )
        if args:
            line.append(" ")
            line.append(args, style="dim")
        self._write(line)

    def tool_result(self, call: ToolCall, result: str) -> None:
        """展示工具结果预览，缩进续行，错误用红色。"""
        self._flush_markdown()
        self._assistant_open = False
        self._begin_block("result", separate=False)
        preview = format_tool_result_preview(result)
        is_error = preview.startswith("错误：")
        style = "red" if is_error else "dim"
        lines = preview.splitlines() or [""]
        first = Text.assemble(
            ("  ↳ ", style),
            ("工具结果", style),
            ("  ", ""),
            (lines[0], style),
        )
        self._write(first)
        for continuation in lines[1:]:
            # 14 列 = 2 空格 + “↳ ” + “工具结果”（4 个汉字占 8 列）+ 2 空格
            self._write(Text(" " * 14 + continuation, style=style))

    def usage(self, turn_usage: TokenUsage, total_usage: TokenUsage) -> None:
        """用暗色脚注展示当前模型/权限以及本次和累计 Token 用量。"""
        self._flush_markdown()
        self._assistant_open = False
        self._begin_block("usage", separate=False)
        context_parts: list[str] = []
        if self._model:
            context_parts.append(f"模型 {self._model}")
        if self._permission:
            context_parts.append(f"权限 {self._permission}")
        if context_parts:
            self._write(Text(f"  · {' · '.join(context_parts)}", style="dim"))
        self._write(
            Text(
                f"  · 用量  本次  输入 {format_count(turn_usage.prompt_tokens)} / "
                f"输出 {format_count(turn_usage.completion_tokens)} / "
                f"合计 {format_count(turn_usage.total_tokens)}",
                style="dim",
            )
        )
        self._write(
            Text(
                f"{' ' * 10}累计  输入 {format_count(total_usage.prompt_tokens)} / "
                f"输出 {format_count(total_usage.completion_tokens)} / "
                f"合计 {format_count(total_usage.total_tokens)}",
                style="dim",
            )
        )

    def notice(self, message: str) -> None:
        """上下文裁剪等提示：黄色，和模型正文区分开。"""
        self._flush_markdown()
        self._assistant_open = False
        self._begin_block("notice")
        self._write(
            Text.assemble(
                ("  ! ", "bold yellow"),
                ("提示", "bold yellow"),
                ("  ", ""),
                (message, "yellow"),
            )
        )

    def warning(self, message: str) -> None:
        """启动时的权限警告等需要用户注意的信息。"""
        self._flush_markdown()
        self._begin_block("warning")
        self._write(
            Text.assemble(
                ("  ! ", "bold red"),
                ("权限", "bold red"),
                ("  ", ""),
                (message, "red"),
            )
        )

    def error(self, message: str) -> None:
        """请求失败、循环错误等：红色，仍留在聊天循环里。"""
        self._flush_markdown()
        self._assistant_open = False
        self._begin_block("error")
        self._write(Text(f"  ✗ {message}", style="bold red"))

    def info(self, message: str, *, style: str = "dim") -> None:
        """会话信息、斜杠命令输出等辅助文本，默认用暗色。"""
        self._flush_markdown()
        self._begin_block("info")
        self._write(Text(message, style=style))

    # ---- 回合结束 ---------------------------------------------------------

    def finish(self) -> None:
        """结束本轮：把未收尾的 Markdown 渲染掉，收好行尾并留一个空行。"""
        self._flush_markdown()
        self._assistant_open = False
        self._ensure_newline()
        self._blank_line()
