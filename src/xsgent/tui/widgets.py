"""TUI 控件：消息块、系统提示行、用量脚注，以及带历史和斜杠提示的输入框。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar

from pygments.lexers import get_lexer_for_filename
from pygments.util import ClassNotFound
from rich.console import Group, RenderableType
from rich.syntax import Syntax
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.suggester import Suggester
from textual.widgets import Input, Markdown, Static

from xsgent.agent.approval import format_tool_call
from xsgent.cli import SLASH_COMMANDS, _slash_candidates
from xsgent.config import Settings
from xsgent.llm import TokenUsage, ToolCall
from xsgent.render import format_count, tool_result_preview_parts
from xsgent.tui.formatting import diff_line_style, looks_like_diff

# TUI 里 diff 结果放宽预览：显示前 12 行 / 1200 字符，才能看到实际增删行
DIFF_PREVIEW_LINES = 12
DIFF_PREVIEW_CHARS = 1200


class UserMessage(Static):
    """用户提问气泡：青色加粗的「名称 ›」加正文。"""

    def __init__(self, name: str, message: str) -> None:
        body = Text.assemble((f"{name} › ", "bold cyan"), (message, ""))
        super().__init__(body, classes="message user")


class AssistantMessage(Vertical):
    """助手消息块：绿色标题标签 + 一个可流式追加的 Markdown 控件。"""

    def __init__(self, agent_name: str) -> None:
        super().__init__(classes="message assistant")
        self.agent_name = agent_name
        self.markdown = Markdown()

    def compose(self) -> ComposeResult:
        yield Static(
            Text(f"● {self.agent_name}", style="bold green"),
            classes="assistant-name",
        )
        yield self.markdown


class ToolCallLine(Static):
    """工具调用：缩进 + 工具名加粗 + 参数变暗。"""

    def __init__(self, call: ToolCall) -> None:
        rendered = format_tool_call(call)
        name = call.name
        args = rendered[len(name) :].lstrip() if rendered.startswith(name) else ""
        line = Text.assemble(
            ("▸ ", "bold cyan"),
            ("工具调用", "bold cyan"),
            ("  ", ""),
            (name, "bold"),
        )
        if args:
            line.append(" ")
            line.append(args, style="dim")
        super().__init__(line, classes="message tool-call")


def _read_file_lexer(call: ToolCall | None) -> str | None:
    """read_file 调用按文件后缀挑 Pygments lexer；猜不到返回 None。"""
    if call is None or call.name != "read_file":
        return None
    try:
        args = json.loads(call.arguments or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(args, dict):
        return None
    raw_path = args.get("path")
    if not isinstance(raw_path, str) or not raw_path:
        return None
    try:
        lexer = get_lexer_for_filename(Path(raw_path).name)
    except ClassNotFound:
        return None
    if lexer.aliases:
        return str(lexer.aliases[0])
    return lexer.name


class ToolResultBlock(Static):
    """工具结果预览：普通结果沿用行模式的 3 行 / 300 字符截断。

    额外增强：
    - unified diff 结果放宽到前 12 行，并按 +（绿）/ -（红）/ @@（青）着色；
    - read_file 结果能按文件后缀识别语言时，用 rich.syntax.Syntax 语法高亮。
    """

    def __init__(
        self,
        result: str,
        call: ToolCall | None = None,
        *,
        dark: bool = True,
    ) -> None:
        is_error = result.startswith("错误：")
        is_diff = not is_error and looks_like_diff(result)
        if is_diff:
            preview, suffix = tool_result_preview_parts(
                result, max_lines=DIFF_PREVIEW_LINES, max_chars=DIFF_PREVIEW_CHARS
            )
        else:
            preview, suffix = tool_result_preview_parts(result)
        note = suffix.lstrip("\n")
        lexer = None if (is_error or is_diff) else _read_file_lexer(call)
        if lexer is not None:
            children: list[RenderableType] = [
                Text("↳ 工具结果", style="dim"),
                Syntax(
                    preview,
                    lexer,
                    theme="monokai" if dark else "friendly",
                    line_numbers=False,
                    word_wrap=True,
                ),
            ]
            if note:
                children.append(Text(note, style="dim"))
            super().__init__(Group(*children), classes="message tool-result")
            return
        if is_diff:
            body = Text()
            body.append("↳ ", style="dim")
            body.append("工具结果", style="dim")
            for index, line in enumerate(preview.splitlines() or [""]):
                body.append("  " if index == 0 else "\n" + " " * 12)
                body.append(line, style=diff_line_style(line) or "dim")
            if note:
                body.append("\n" + " " * 12 + note, style="dim")
            super().__init__(body, classes="message tool-result")
            return
        style = "red" if is_error else "dim"
        lines = preview.splitlines() or [""]
        body = Text()
        body.append("↳ ", style=style)
        body.append("工具结果", style=style)
        body.append("  ")
        body.append(lines[0], style=style)
        for continuation in lines[1:]:
            body.append("\n" + " " * 12 + continuation, style=style)
        if note:
            body.append("\n" + " " * 12 + note, style=style)
        super().__init__(body, classes="message tool-result")


class UsageFooter(Static):
    """用量脚注：模型/权限一行，本次与累计用量各一行。"""

    def __init__(
        self,
        turn_usage: TokenUsage,
        total_usage: TokenUsage,
        *,
        model: str = "",
        permission: str = "",
    ) -> None:
        context_parts: list[str] = []
        if model:
            context_parts.append(f"模型 {model}")
        if permission:
            context_parts.append(f"权限 {permission}")
        body = Text()
        if context_parts:
            body.append(f"· {' · '.join(context_parts)}\n", style="dim")
        body.append(
            f"· 用量  本次  输入 {format_count(turn_usage.prompt_tokens)} / "
            f"输出 {format_count(turn_usage.completion_tokens)} / "
            f"合计 {format_count(turn_usage.total_tokens)}\n",
            style="dim",
        )
        body.append(
            f"  {' ' * 8}累计  输入 {format_count(total_usage.prompt_tokens)} / "
            f"输出 {format_count(total_usage.completion_tokens)} / "
            f"合计 {format_count(total_usage.total_tokens)}",
            style="dim",
        )
        super().__init__(body, classes="message usage")


class SystemLine(Static):
    """系统提示、命令输出、错误等辅助文本；kind 决定前缀与颜色。"""

    PREFIXES: ClassVar[dict[str, str]] = {
        "info": "· ",
        "notice": "! ",
        "warning": "! ",
        "error": "✗ ",
    }
    STYLES: ClassVar[dict[str, str]] = {
        "info": "dim",
        "notice": "yellow",
        "warning": "bold red",
        "error": "bold red",
    }

    def __init__(
        self, message: str, *, kind: str = "info", style: str | None = None
    ) -> None:
        text_style = style if style is not None else self.STYLES.get(kind, "dim")
        prefix = self.PREFIXES.get(kind, "· ")
        super().__init__(
            Text(prefix + message, style=text_style),
            classes=f"message system {kind}",
        )


class SlashSuggester(Suggester):
    """输入以 / 开头的命令词时，给出第一个匹配的斜杠命令。"""

    def __init__(self) -> None:
        super().__init__(case_sensitive=True)

    async def get_suggestion(self, value: str) -> str | None:
        if not value.startswith("/") or " " in value:
            return None
        for command in SLASH_COMMANDS:
            if command.startswith(value) and command != value:
                return command
        return None


class PromptInput(Input):
    """带上下键历史、Tab 补全与斜杠命令提示的输入框。"""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("tab", "complete", "补全", show=False, priority=True),
        Binding("up", "history_previous", "上一条历史", show=False),
        Binding("down", "history_next", "下一条历史", show=False),
    ]

    def __init__(
        self, *, settings: Settings | None = None, **kwargs: Any
    ) -> None:
        super().__init__(suggester=SlashSuggester(), **kwargs)
        self._settings = settings
        self.history: list[str] = []
        self._history_index: int | None = None
        self._draft = ""
        self._completion_prefix = ""
        self._completion_candidates: list[str] = []
        self._completion_index = 0
        self._completion_last: str | None = None

    def _reset_completion(self) -> None:
        """清空 Tab 补全的候选与循环状态。"""
        self._completion_prefix = ""
        self._completion_candidates = []
        self._completion_index = 0
        self._completion_last = None

    def action_complete(self) -> None:
        """Tab：接受幽灵建议，或补全 / 循环当前斜杠命令与参数候选。"""
        if self.disabled:
            return
        if self.cursor_at_end and self._suggestion:
            self.action_cursor_right()
            self._reset_completion()
            return
        line = self.value
        if self._completion_last is not None and line == self._completion_last:
            if not self._completion_candidates:
                return
            self._completion_index = (
                self._completion_index + 1
            ) % len(self._completion_candidates)
        else:
            if not line.startswith("/"):
                self._reset_completion()
                return
            if " " in line:
                _, _, token = line.rpartition(" ")
                prefix = line[: len(line) - len(token)]
                all_candidates = _slash_candidates(prefix, self._settings)
                candidates = [
                    candidate
                    for candidate in all_candidates
                    if candidate.startswith(token)
                ]
            else:
                prefix = ""
                candidates = [
                    command
                    for command in SLASH_COMMANDS
                    if command.startswith(line)
                ]
            if not candidates:
                self._reset_completion()
                return
            self._completion_prefix = prefix
            self._completion_candidates = candidates
            self._completion_index = 0
        value = (
            self._completion_prefix
            + self._completion_candidates[self._completion_index]
        )
        self.value = value
        self.cursor_position = len(value)
        self._completion_last = value

    def remember(self, text: str) -> None:
        """把一条已提交输入放进历史，并重置浏览位置。"""
        if text and (not self.history or self.history[-1] != text):
            self.history.append(text)
        self._history_index = None
        self._draft = ""

    def action_history_previous(self) -> None:
        if not self.history:
            return
        if self._history_index is None:
            self._draft = self.value
            self._history_index = len(self.history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        self._set_value_from_history(self.history[self._history_index])

    def action_history_next(self) -> None:
        if self._history_index is None:
            return
        if self._history_index < len(self.history) - 1:
            self._history_index += 1
            self._set_value_from_history(self.history[self._history_index])
        else:
            self._history_index = None
            self._set_value_from_history(self._draft)

    def _set_value_from_history(self, value: str) -> None:
        self.value = value
        self.cursor_position = len(value)
