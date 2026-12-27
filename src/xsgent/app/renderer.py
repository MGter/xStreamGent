"""对话渲染协议（C4 契约）：行模式、TUI 与 Web 共用的抽象接口。

本模块不依赖 Rich 或 Textual，也不依赖具体实现层。
"""

from __future__ import annotations

from typing import Protocol

from xsgent.llm import TokenUsage, ToolCall
from xsgent.status import StatusActivity, StatusPhase


class ChatRenderer(Protocol):
    """聊天输出接口：行模式 TerminalRenderer、TUI 与 Web 渲染器都实现同一组方法。

    可选能力（不强制实现，Agent 通过回调绑定的宿主对象自动探测）：
    - `activity(activity, detail)`：细分活动与详情变化；
    - `step_start(tokens_up, estimated=True)`：新的模型调用开始；
    - `step_update(tokens_down, estimated=True)`：流式接收中的下行 token 估算；
    - `step_usage(usage, elapsed)`：模型调用结束后的本步耗时与用量（见 `StepUsageRenderer`）。
    """

    user_name: str
    agent_name: str

    def set_names(self, *, user_name: str | None = None, agent_name: str | None = None) -> None: ...

    def set_context(self, *, model: str | None = None, permission: str | None = None) -> None: ...

    def user(self, message: str) -> None: ...

    def text(self, chunk: str) -> None: ...

    def tool_call(self, call: ToolCall) -> None: ...

    def tool_result(self, call: ToolCall, result: str) -> None: ...

    def usage(self, turn_usage: TokenUsage, total_usage: TokenUsage) -> None: ...

    def notice(self, message: str) -> None: ...

    def warning(self, message: str) -> None: ...

    def error(self, message: str) -> None: ...

    def info(self, message: str, *, style: str = "dim", folded: bool = False) -> None: ...

    def start_status(self) -> None: ...

    def status(self, phase: StatusPhase, detail: str = "") -> None: ...

    def stop_status(self, *, completed: bool = True, show_elapsed: bool = True) -> None: ...

    def finish(self, *, completed: bool = True) -> None: ...


class StepUsageRenderer(Protocol):
    """可选协议：渲染器实现后，Agent 在每次模型调用结束回调本步耗时与用量。"""

    def step_usage(self, usage: TokenUsage, elapsed: float) -> None: ...


class ActivityStatusRenderer(Protocol):
    """可选协议：渲染器实现后，Agent 把细分活动与 token 估算写入状态快照。"""

    def activity(self, activity: StatusActivity, detail: str = "") -> None: ...

    def step_start(self, tokens_up: int = 0, *, estimated: bool = True) -> None: ...

    def step_update(self, tokens_down: int, *, estimated: bool = True) -> None: ...
