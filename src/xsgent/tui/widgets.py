"""TUI 控件：消息块、系统提示行、用量脚注，以及带历史和斜杠提示的输入框。"""

from __future__ import annotations

from typing import Any, ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.suggester import Suggester
from textual.widgets import Input, Markdown, Static

from xsgent.agent.approval import format_tool_call
from xsgent.cli import SLASH_COMMANDS
from xsgent.llm import TokenUsage, ToolCall
from xsgent.render import format_count, format_tool_result_preview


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


class ToolResultBlock(Static):
    """工具结果预览：沿用行模式的 3 行 / 300 字符截断规则。"""

    def __init__(self, result: str) -> None:
        preview = format_tool_result_preview(result)
        style = "red" if preview.startswith("错误：") else "dim"
        lines = preview.splitlines() or [""]
        body = Text()
        body.append("↳ ", style=style)
        body.append("工具结果", style=style)
        body.append("  ")
        body.append(lines[0], style=style)
        for continuation in lines[1:]:
            body.append("\n" + " " * 12 + continuation, style=style)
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
    """带上下键历史与斜杠命令提示的输入框。"""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("up", "history_previous", "上一条历史", show=False),
        Binding("down", "history_next", "下一条历史", show=False),
    ]

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(suggester=SlashSuggester(), **kwargs)
        self.history: list[str] = []
        self._history_index: int | None = None
        self._draft = ""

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
