"""TUI 模态屏幕：权限审批弹窗（默认拒绝，fail-closed）与快捷键/命令帮助弹窗。"""

from __future__ import annotations

from typing import ClassVar

from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.syntax import Syntax
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.llm import ToolCall
from xsgent.tui.formatting import FileChange, diff_line_style, prettify_arguments
from xsgent.tui.widgets import SLASH_COMMAND_DESCRIPTIONS


class ApprovalScreen(ModalScreen[ApprovalOutcome]):
    """审批弹窗：单层圆角卡片展示工具、升权目标与理由、JSON 参数高亮及文件 diff 预览。

    默认焦点在「拒绝」，键盘 y 允许、n 或 Esc 拒绝；直接关闭弹窗（没有返回值）
    按拒绝处理，符合 fail-closed。
    """

    DEFAULT_CSS = """
    ApprovalScreen {
        align: center middle;
        background: rgba(0, 0, 0, 0.58);
    }
    ApprovalScreen > #approval-card {
        width: 88;
        max-width: 94%;
        height: auto;
        max-height: 88%;
        background: $surface;
        border: round $warning;
        padding: 1 2;
    }
    ApprovalScreen #approval-scroll {
        height: auto;
        max-height: 24;
    }
    ApprovalScreen #approval-body {
        height: auto;
    }
    ApprovalScreen #approval-actions {
        height: auto;
        align: right middle;
        margin-top: 1;
        padding-top: 1;
        border-top: solid $panel;
    }
    ApprovalScreen #approval-keys {
        width: 1fr;
        content-align: left middle;
    }
    ApprovalScreen Button {
        min-width: 16;
        height: 1 !important;
        min-height: 1 !important;
        border: none !important;
        padding: 0 2;
        margin-left: 1;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("y", "allow", "允许一次"),
        Binding("n", "reject", "拒绝"),
        Binding("escape", "reject", "拒绝", show=False),
    ]

    def __init__(
        self,
        request: ApprovalRequest,
        call: ToolCall | None = None,
        change: FileChange | None = None,
    ) -> None:
        super().__init__()
        self.request = request
        self.call = call
        self.change = change

    def compose(self) -> ComposeResult:
        dark = self.app.current_theme.dark
        card = Vertical(id="approval-card")
        card.border_title = " ⚠ 需要审批 "
        with card:
            with VerticalScroll(id="approval-scroll"):
                yield Static(self._build_body(dark=dark), id="approval-body")
            with Horizontal(id="approval-actions"):
                yield Static(
                    Text("y 允许一次 · n / Esc / Enter（默认焦点）拒绝", style="dim"),
                    id="approval-keys",
                )
                yield Button("允许一次 (y)", id="allow", variant="success")
                yield Button("拒绝 (n)", id="reject", variant="error")

    def _build_body(self, *, dark: bool = True) -> RenderableType:
        request = self.request
        header = Text()
        header.append("⚠ 需要审批", style="bold #d29922")
        header.append("  ·  请确认是否放行本次工具调用", style="dim")
        if request.agent and request.agent != "main":
            header.append(f"  [{request.agent}]", style="bold #e5a93c")
        header.append("\n")

        header.append("工具        ", style="dim")
        header.append(request.tool_name, style="bold #6cb6ff")
        header.append("\n")

        if request.requested_mode is not None:
            header.append("申请升权到  ", style="dim")
            header.append(request.requested_mode.value, style="bold #f85149")
            header.append("\n")
            reason = request.display_reason or request.reason or "未说明理由"
            header.append("理由        ", style="dim")
            header.append(reason)
        else:
            header.append("动作        ", style="dim")
            header.append("执行该工具")

        parts: list[RenderableType] = [header]

        if self.call is not None and self.call.name == request.tool_name:
            parts.append(
                Text(
                    "\n── 调用参数 ────────────────────────────────────────",
                    style="dim",
                )
            )
            parts.append(
                Syntax(
                    prettify_arguments(self.call),
                    "json",
                    theme="monokai" if dark else "friendly",
                    line_numbers=False,
                    word_wrap=True,
                    background_color="default",
                )
            )
        if self.change is not None:
            parts.append(self._change_section(self.change))
        return Group(*parts)

    @staticmethod
    def _change_section(change: FileChange) -> RenderableType:
        divider = Text("\n── 文件变更 ────────────────────────────────────────", style="dim")
        summary = Text()
        summary.append("新增文件" if change.new_file else "修改文件", style="bold")
        summary.append(f"  +{change.added} 行", style="bold green")
        summary.append(f"  -{change.removed} 行", style="bold red")
        summary.append(
            f"  （原 {change.old_lines} 行 → 新 {change.new_lines} 行）", style="dim"
        )
        lines: list[RenderableType] = [divider, summary]
        if change.diff_lines:
            diff_block = Text()
            for index, raw in enumerate(change.diff_lines):
                if index > 0:
                    diff_block.append("\n")
                diff_block.append("│ ", style="dim")
                diff_block.append(raw, style=diff_line_style(raw) or "dim")
            lines.append(diff_block)
        else:
            lines.append(Text("│ （内容没有变化）", style="dim"))
        if change.truncated:
            lines.append(Text("  …（diff 已截断）", style="dim"))
        return Group(*lines)

    def on_mount(self) -> None:
        self.query_one("#reject", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        allowed = event.button.id == "allow"
        self.dismiss(
            ApprovalOutcome.ALLOWED_ONCE if allowed else ApprovalOutcome.REJECTED
        )

    def action_allow(self) -> None:
        self.dismiss(ApprovalOutcome.ALLOWED_ONCE)

    def action_reject(self) -> None:
        self.dismiss(ApprovalOutcome.REJECTED)


class HelpScreen(ModalScreen[None]):
    """快捷键与斜杠命令速查弹窗（F1 打开，Esc / Enter / F1 / q 关闭）。"""

    DEFAULT_CSS = """
    HelpScreen {
        align: center middle;
        background: rgba(0, 0, 0, 0.58);
    }
    HelpScreen > #help-card {
        width: 84;
        max-width: 94%;
        height: auto;
        max-height: 88%;
        background: $surface;
        border: round $primary;
        padding: 1 2;
    }
    HelpScreen #help-scroll {
        height: auto;
        max-height: 24;
    }
    HelpScreen #help-footer {
        height: auto;
        margin-top: 1;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "close", "关闭", show=False),
        Binding("enter", "close", "关闭", show=False),
        Binding("f1", "close", "关闭", show=False),
        Binding("q", "close", "关闭", show=False),
    ]

    def compose(self) -> ComposeResult:
        card = Vertical(id="help-card")
        card.border_title = " ✦ 快捷键与命令速查 "
        with card:
            with VerticalScroll(id="help-scroll"):
                yield Static(self._build_content())
            yield Static(
                Text("── 按 Esc / Enter / F1 / q 关闭 ──", style="dim"),
                id="help-footer",
            )

    @staticmethod
    def _build_content() -> Text:
        hotkeys = [
            ("Enter", "发送消息或执行当前斜杠命令"),
            ("Tab", "接受幽灵补全，或在斜杠命令/参数候选之间循环"),
            ("Shift+Tab", "在 read-only 与 workspace-write 安全权限间快速切换"),
            ("↑ / ↓", "浏览已发送的输入历史"),
            ("点击工具结果", "展开或收起被折叠的长工具输出"),
            ("Ctrl+C", "运行中中断当前回合；空闲清空草稿；空输入双击退出"),
            ("Ctrl+Q", "立即退出 xSgent"),
            ("F1", "打开或关闭本快捷键与命令速查面板"),
        ]
        body = Text()
        body.append("键盘与交互\n", style="bold #d97757")
        key_width = max(cell_len(key) for key, _ in hotkeys) + 3
        for key, desc in hotkeys:
            pad = " " * max(1, key_width - cell_len(key))
            body.append(f"  {key}{pad}", style="bold #e5a93c")
            body.append(f"{desc}\n", style="dim")

        body.append("\n斜杠命令\n", style="bold #d97757")
        cmd_rows = [
            (f"{cmd} {usage}".strip(), desc)
            for cmd, (usage, desc) in SLASH_COMMAND_DESCRIPTIONS.items()
        ]
        cmd_width = max(cell_len(label) for label, _ in cmd_rows) + 3
        for index, (label, desc) in enumerate(cmd_rows):
            if index > 0:
                body.append("\n")
            pad = " " * max(1, cmd_width - cell_len(label))
            body.append(f"  {label}{pad}", style="bold #6cb6ff")
            body.append(desc, style="dim")
        return body

    def action_close(self) -> None:
        self.dismiss(None)
