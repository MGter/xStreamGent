"""TUI 模态屏幕：审批弹窗（默认拒绝，Esc 也视为拒绝）。"""

from __future__ import annotations

from typing import ClassVar

from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.llm import ToolCall
from xsgent.tui.formatting import FileChange, diff_line_style, prettify_arguments


class ApprovalScreen(ModalScreen[ApprovalOutcome]):
    """审批弹窗：Panel 展示工具、升权目标与理由、调用参数和文件变更摘要。

    默认焦点在「拒绝」，键盘 y 允许、n 或 Esc 拒绝；直接关闭弹窗（没有返回值）
    按拒绝处理，符合 fail-closed。
    """

    DEFAULT_CSS = """
    ApprovalScreen {
        align: center middle;
    }
    ApprovalScreen > Vertical {
        width: 86;
        max-width: 94%;
        height: auto;
        max-height: 90%;
        background: $surface;
    }
    ApprovalScreen #approval-body {
        height: auto;
    }
    ApprovalScreen Horizontal {
        height: auto;
        align: right middle;
        padding: 1 2 0 2;
    }
    ApprovalScreen Button {
        margin-left: 2;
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
        with Vertical():
            yield Static(self._build_body(), id="approval-body")
            with Horizontal():
                yield Button("允许一次 (y)", id="allow", variant="primary")
                yield Button("拒绝 (n)", id="reject", variant="error")

    def _build_body(self) -> RenderableType:
        request = self.request
        parts: list[RenderableType] = [
            Text.assemble(("工具  ", "bold"), (request.tool_name, "bold cyan"))
        ]
        if request.requested_mode is not None:
            parts.append(
                Text.assemble(
                    ("申请升权到  ", "bold"),
                    (request.requested_mode.value, "bold red"),
                )
            )
            reason = request.display_reason or request.reason or "未说明理由"
            parts.append(Text.assemble(("理由  ", "bold"), (reason, "")))
        else:
            parts.append(Text.assemble(("动作  ", "bold"), ("执行该工具", "")))
        if self.call is not None and self.call.name == request.tool_name:
            parts.append(
                Panel(
                    Text(prettify_arguments(self.call)),
                    title="调用参数",
                    title_align="left",
                    border_style="cyan",
                    padding=(0, 1),
                )
            )
        if self.change is not None:
            parts.append(self._change_panel(self.change))
        return Panel(
            Group(*parts),
            title="需要审批",
            title_align="left",
            border_style="yellow",
            padding=(0, 1),
        )

    @staticmethod
    def _change_panel(change: FileChange) -> Panel:
        summary = Text()
        summary.append("新增文件" if change.new_file else "修改文件", style="bold")
        summary.append(f"  +{change.added} 行", style="bold green")
        summary.append(f"  -{change.removed} 行", style="bold red")
        summary.append(
            f"  （原 {change.old_lines} 行 → 新 {change.new_lines} 行）", style="dim"
        )
        lines: list[RenderableType] = [summary]
        if change.diff_lines:
            for raw in change.diff_lines:
                lines.append(Text(raw, style=diff_line_style(raw) or "dim"))
        else:
            lines.append(Text("（内容没有变化）", style="dim"))
        if change.truncated:
            lines.append(Text("…（diff 已截断）", style="dim"))
        return Panel(
            Group(*lines),
            title="文件变更",
            title_align="left",
            border_style="yellow",
            padding=(0, 1),
        )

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
