"""TUI 模态屏幕：审批弹窗（默认拒绝，Esc 也视为拒绝）。"""

from __future__ import annotations

from typing import ClassVar

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest, format_tool_call
from xsgent.llm import ToolCall


class ApprovalScreen(ModalScreen[ApprovalOutcome]):
    """审批弹窗：显示工具、调用参数、升权目标与理由，按钮「允许一次」/「拒绝」。

    默认焦点在「拒绝」，键盘 y 允许、n 或 Esc 拒绝；直接关闭弹窗（没有返回值）
    按拒绝处理，符合 fail-closed。
    """

    DEFAULT_CSS = """
    ApprovalScreen {
        align: center middle;
    }
    ApprovalScreen > Vertical {
        width: 72;
        max-width: 90%;
        height: auto;
        max-height: 80%;
        border: round $warning;
        background: $surface;
        padding: 1 2;
    }
    ApprovalScreen .approval-title {
        text-style: bold;
        color: $warning;
        margin-bottom: 1;
    }
    ApprovalScreen #approval-body {
        height: auto;
        margin-bottom: 1;
    }
    ApprovalScreen Horizontal {
        height: auto;
        align: right middle;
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

    def __init__(self, request: ApprovalRequest, call: ToolCall | None = None) -> None:
        super().__init__()
        self.request = request
        self.call = call

    def compose(self) -> ComposeResult:
        request = self.request
        lines: list[str] = [f"工具：{request.tool_name}"]
        if self.call is not None and self.call.name == request.tool_name:
            lines.append(f"调用：{format_tool_call(self.call)}")
        if request.requested_mode is not None:
            reason = request.display_reason or request.reason or "未说明理由"
            lines.append(f"申请升权到：{request.requested_mode.value}")
            lines.append(f"理由：{reason}")
        else:
            lines.append("要求执行该工具")
        with Vertical():
            yield Static(Text("需要审批", style="bold"), classes="approval-title")
            yield Static(Text("\n".join(lines)), id="approval-body")
            with Horizontal():
                yield Button("允许一次 (y)", id="allow", variant="primary")
                yield Button("拒绝 (n)", id="reject", variant="error")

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
