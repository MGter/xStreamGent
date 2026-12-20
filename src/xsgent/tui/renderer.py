"""TUI 渲染器：把 Agent 的同步回调变成按序执行的异步渲染操作。

`Agent` / `_run_agent_turn` 的回调都是同步函数（`text(chunk)` 等），而挂载控件、
写 `MarkdownStream` 都要 `await`。所以回调只把事件放进 asyncio 队列；App 启动一个
后台消费任务，按入队顺序逐个渲染。`idle()` 等待队列清空，用于测试和回合收尾。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any

from textual.widget import Widget
from textual.widgets import Markdown

from xsgent.llm import TokenUsage, ToolCall
from xsgent.status import StatusPhase
from xsgent.tui.widgets import (
    AssistantMessage,
    SystemLine,
    ToolCallLine,
    ToolResultBlock,
    UsageFooter,
    UserMessage,
)

if TYPE_CHECKING:
    from textual.widgets._markdown import MarkdownStream

    from xsgent.tui.app import XsgentApp

_STOP = "stop"
# 流式文本的滚动节流：太频繁调用 scroll_end 会让长文渲染变慢
_SCROLL_INTERVAL = 0.08


class TuiRenderer:
    """与 TerminalRenderer 同名的方法集合，供 `_run_agent_turn` 直接调用。"""

    def __init__(self, app: XsgentApp) -> None:
        self._app = app
        self.user_name = app.session.user_name
        self.agent_name = app.session.agent_name
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._stream: MarkdownStream | None = None
        self._last_call: ToolCall | None = None
        self._model = ""
        self._permission = ""
        self._last_scroll = 0.0

    # ---- 生命周期 ---------------------------------------------------------

    def start(self) -> None:
        """启动后台消费任务（在事件循环中调用一次）。"""
        if self._task is None:
            self._task = asyncio.create_task(self._consume(), name="xsgent-tui-render")

    async def aclose(self) -> None:
        """把已入队的事件渲染完后停止消费任务（App 退出时调用）。"""
        if self._task is None:
            return
        task, self._task = self._task, None
        self._queue.put_nowait((_STOP, None))
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def idle(self) -> None:
        """等当前已入队的事件全部处理完。"""
        await self._queue.join()

    @property
    def last_call(self) -> ToolCall | None:
        """最近一次工具调用，供审批弹窗展示参数。"""
        return self._last_call

    # ---- 与 TerminalRenderer 同名的同步回调（只入队） ---------------------

    def set_names(
        self, *, user_name: str | None = None, agent_name: str | None = None
    ) -> None:
        if user_name is not None:
            self.user_name = user_name
        if agent_name is not None:
            self.agent_name = agent_name

    def set_context(
        self, *, model: str | None = None, permission: str | None = None
    ) -> None:
        if model is not None:
            self._model = model
        if permission is not None:
            self._permission = permission

    def user(self, message: str) -> None:
        self._queue.put_nowait(("user", message))

    def text(self, chunk: str) -> None:
        if chunk:
            self._queue.put_nowait(("text", chunk))

    def tool_call(self, call: ToolCall) -> None:
        self._last_call = call  # 立刻记下，审批弹窗可能在消费队列前就打开
        self._queue.put_nowait(("tool_call", call))

    def tool_result(self, call: ToolCall, result: str) -> None:
        self._queue.put_nowait(("tool_result", (call, result)))

    def usage(self, turn_usage: TokenUsage, total_usage: TokenUsage) -> None:
        self._queue.put_nowait(("usage", (turn_usage, total_usage)))

    def notice(self, message: str) -> None:
        self._queue.put_nowait(("notice", message))

    def warning(self, message: str) -> None:
        self._queue.put_nowait(("warning", message))

    def error(self, message: str) -> None:
        self._queue.put_nowait(("error", message))

    def info(self, message: str, *, style: str = "dim") -> None:
        self._queue.put_nowait(("info", (message, style)))

    def start_status(self) -> None:
        """行模式瞬态状态行的生命周期方法；TUI 状态栏后续接入。"""

    def status(self, phase: StatusPhase, detail: str = "") -> None:
        """TUI 暂不消费阶段事件；保留与 TerminalRenderer 相同的接口。"""

    def stop_status(
        self, *, completed: bool = True, show_elapsed: bool = True
    ) -> None:
        """行模式状态行的收尾方法；TUI 无瞬态行。"""

    def finish(self, *, completed: bool = True) -> None:
        self._queue.put_nowait(("finish", None))

    # ---- 消费与渲染 -------------------------------------------------------

    async def _consume(self) -> None:
        while True:
            kind, payload = await self._queue.get()
            try:
                if kind == _STOP:
                    await self._close_stream()
                    return
                try:
                    await self._dispatch(kind, payload)
                except Exception as exc:  # 渲染异常不应弄死消费任务
                    self._app.log(f"xsgent tui render error: {exc!r}")
            finally:
                self._queue.task_done()

    async def _dispatch(self, kind: str, payload: Any) -> None:
        if kind == "user":
            await self._mount(UserMessage(self.user_name, payload))
        elif kind == "text":
            await self._write_text(payload)
        elif kind == "tool_call":
            await self._close_stream()
            await self._mount(ToolCallLine(payload))
        elif kind == "tool_result":
            call, result = payload
            await self._close_stream()
            await self._mount(
                ToolResultBlock(
                    result, call, dark=self._app.current_theme.dark
                )
            )
        elif kind == "usage":
            turn_usage, total_usage = payload
            await self._close_stream()
            await self._mount(
                UsageFooter(
                    turn_usage,
                    total_usage,
                    model=self._model,
                    permission=self._permission,
                )
            )
            self._app.refresh_status()
        elif kind == "notice":
            await self._mount(SystemLine(payload, kind="notice"))
        elif kind == "warning":
            await self._mount(SystemLine(payload, kind="warning"))
        elif kind == "error":
            await self._mount(SystemLine(payload, kind="error"))
        elif kind == "info":
            message, style = payload
            await self._mount(SystemLine(message, kind="info", style=style))
        elif kind == "finish":
            await self._close_stream()

    async def _write_text(self, chunk: str) -> None:
        if self._stream is None:
            message = AssistantMessage(self.agent_name)
            await self._mount(message)
            self._stream = Markdown.get_stream(message.markdown)
        await self._stream.write(chunk)
        self._scroll_throttled()

    async def _close_stream(self) -> None:
        if self._stream is not None:
            stream, self._stream = self._stream, None
            await stream.stop()

    async def _mount(self, widget: Widget) -> None:
        await self._app.mount_message(widget)
        self._last_scroll = time.monotonic()

    def _scroll_throttled(self) -> None:
        now = time.monotonic()
        if now - self._last_scroll >= _SCROLL_INTERVAL:
            self._last_scroll = now
            self._app.scroll_to_end()
