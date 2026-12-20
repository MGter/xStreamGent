"""终端渲染：给用户、模型、工具和用量各自一个清晰的视觉身份。

模型文本必须流式输出，所以这里不做整段 Markdown 重排，也不画需要预先知道
高度的边框；只用带样式的角色标签、缩进和留白区分来源。所有内容都通过
rich 的 Text 输出，终端不支持颜色时会自动退化成纯文本标签。
"""

from __future__ import annotations

from rich.console import Console
from rich.text import Text

from gent.agent.approval import format_tool_call
from gent.llm import TokenUsage, ToolCall

# 用户输入提示符。聊天模式下由 input() 直接显示，所以只在这里定义一次。
USER_PROMPT = "你 › "


class TerminalRenderer:
    """按“块”渲染一轮对话：用户提问、模型回答、工具调用与结果、用量。

    模型回答可能分多次到达（中间夹着工具调用），每次开始输出文本时打印
    一个 `● gent` 标签；工具调用和结果缩进在模型文本之下，用量用暗色脚注。
    """

    def __init__(self, console: Console) -> None:
        self._console = console
        self._at_line_start = True  # 当前光标是否位于一行开头
        self._section = ""  # 上一个输出块的类型，用于决定是否空行
        self._has_output = False  # 本次运行是否已经输出过内容
        self._last_blank = False  # 上一行是否已经是空行，避免连续空行
        self._assistant_open = False  # 模型文本是否正在流式输出中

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

    # ---- 各个角色 ---------------------------------------------------------

    def user(self, message: str) -> None:
        """在单次任务模式里回显用户问题，让输出自带上下文。"""
        self._begin_block("user")
        # 行首的“你 ›”是提问者，正文用普通字重，避免整屏都像警告。
        self._write(Text.assemble(("你 › ", "bold cyan"), (message, "")))

    def text(self, chunk: str) -> None:
        """流式打印模型文本；一段回答的第一块前面打印模型标签。"""
        if not chunk:
            return
        if not self._assistant_open:
            self._begin_block("assistant")
            self._write(Text("● gent", style="bold green"))
            self._assistant_open = True
            self._section = "assistant"
        self._write(chunk, end="")

    def tool_call(self, call: ToolCall) -> None:
        """展示模型请求的工具调用：缩进、工具名加粗、参数变暗。"""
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
        self._assistant_open = False
        self._begin_block("result", separate=False)
        preview = result if len(result) <= 300 else result[:300] + "…（后续省略）"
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
        """用暗色脚注展示本次和累计 Token 用量。"""
        self._assistant_open = False
        self._begin_block("usage", separate=False)
        self._write(
            Text(
                f"  · 用量  本次 输入 {turn_usage.prompt_tokens} / "
                f"输出 {turn_usage.completion_tokens} / 合计 {turn_usage.total_tokens}；"
                f"累计 输入 {total_usage.prompt_tokens} / "
                f"输出 {total_usage.completion_tokens} / 合计 {total_usage.total_tokens}",
                style="dim",
            )
        )

    def notice(self, message: str) -> None:
        """上下文裁剪等提示：黄色，和模型正文区分开。"""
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
        self._assistant_open = False
        self._begin_block("error")
        self._write(Text(f"  ✗ {message}", style="bold red"))

    def info(self, message: str, *, style: str = "dim") -> None:
        """会话信息、斜杠命令输出等辅助文本，默认用暗色。"""
        self._begin_block("info")
        self._write(Text(message, style=style))

    # ---- 回合结束 ---------------------------------------------------------

    def finish(self) -> None:
        """结束本轮：收好行尾并留一个空行，下一轮从干净的位置开始。"""
        self._assistant_open = False
        self._ensure_newline()
        self._blank_line()
