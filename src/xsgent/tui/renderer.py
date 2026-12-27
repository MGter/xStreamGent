"""TUI 渲染器：把 Agent 的同步回调变成按序执行的异步渲染操作，并驱动实时活动状态。

`Agent` / `_run_agent_turn` 的回调都是同步函数（`text(chunk)` 等），而挂载控件、
写 `MarkdownStream` 都要 `await`。所以回调只把事件放进 asyncio 队列；App 启动一个
后台消费任务，按入队顺序逐个渲染。`idle()` 等待队列清空，用于测试和回合收尾。

每个会话有自己的渲染器和对话区（``scroll``）：后台会话的回合照常渲染到它自己的
对话区（只是不显示），切回来时内容完整。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from textual.widget import Widget
from textual.widgets import Markdown

from xsgent.attachments import Attachment
from xsgent.llm import TokenUsage, ToolCall
from xsgent.status import (
    StatusActivity,
    StatusPhase,
    StatusSnapshot,
    StatusTracker,
    format_elapsed,
    format_tokens,
)
from xsgent.tui.widgets import (
    AssistantMessage,
    SystemLine,
    ToolResultBlock,
    UsageFooter,
    UserMessage,
)

if TYPE_CHECKING:
    from textual.containers import VerticalScroll
    from textual.widgets._markdown import MarkdownStream

    from xsgent.agent.session import Session
    from xsgent.tui.app import XsgentApp

_STOP = "stop"
# 流式文本的滚动节流：太频繁调用 scroll_end 会让长文渲染变慢
_SCROLL_INTERVAL = 0.08


def step_usage_text(usage: TokenUsage, elapsed: float) -> str:
    """本步耗时与上下行 token 的小字文本（与行模式渲染器一致）。"""
    text = (
        f"耗时 {format_elapsed(elapsed, precise=True)} · "
        f"↑ {format_tokens(usage.prompt_tokens)} ↓ {format_tokens(usage.completion_tokens)}"
    )
    extras: list[str] = []
    if usage.cached_tokens:
        extras.append(f"缓存命中 {format_tokens(usage.cached_tokens)}")
    if usage.reasoning_tokens:
        extras.append(f"思考 {format_tokens(usage.reasoning_tokens)}")
    if extras:
        text += f"（{'，'.join(extras)}）"
    return text


class TuiRenderer:
    """与 TerminalRenderer 同名的方法集合，供 `_run_agent_turn` 直接调用。"""

    def __init__(
        self, app: XsgentApp, session: Session, scroll: VerticalScroll | None = None
    ) -> None:
        self._app = app
        self._session = session
        self.scroll = scroll  # 这个会话的对话区；None 表示挂到当前显示的对话区
        self.user_name = session.user_name
        self.agent_name = session.agent_name
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._stream: MarkdownStream | None = None
        self._stream_widget: AssistantMessage | None = None  # 正在流式写入的消息块
        self._last_call: ToolCall | None = None
        self._pending_tools: dict[str, tuple[ToolResultBlock, float]] = {}
        self._last_usage_footer: UsageFooter | None = None
        self._tracker = StatusTracker()
        self._last_elapsed: float | None = None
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

    def status_snapshot(self, now: float | None = None) -> StatusSnapshot:
        """读取当前回合的活动阶段与耗时快照。"""
        return self._tracker.snapshot(now)

    def cancel_message(self) -> str:
        """取消回合时的提示文案；已记录本轮主动耗时时一并展示。"""
        if self._last_elapsed is not None and self._last_elapsed >= 0.05:
            return f"已取消本轮（耗时 {format_elapsed(self._last_elapsed, precise=True)}）。"
        return "已取消本轮。"

    # ---- 与 TerminalRenderer 同名的同步回调（只入队/更内存状态） ------------

    def set_names(self, *, user_name: str | None = None, agent_name: str | None = None) -> None:
        if user_name is not None:
            self.user_name = user_name
        if agent_name is not None:
            self.agent_name = agent_name

    def set_context(self, *, model: str | None = None, permission: str | None = None) -> None:
        if model is not None:
            self._model = model
        if permission is not None:
            self._permission = permission

    def user(self, message: str, *, attachments: Sequence[Attachment] = ()) -> None:
        self._last_usage_footer = None
        self._queue.put_nowait(("user", (message, tuple(attachments))))

    def text(self, chunk: str) -> None:
        if chunk:
            self._queue.put_nowait(("text", chunk))

    def tool_call(self, call: ToolCall) -> None:
        self._last_call = call  # 立刻记下，审批弹窗可能在消费队列前就打开
        self._queue.put_nowait(("tool_call", call))

    def tool_result(self, call: ToolCall, result: str) -> None:
        self._queue.put_nowait(("tool_result", (call, result)))

    def usage(self, turn_usage: TokenUsage, total_usage: TokenUsage) -> None:
        tok_per_s = (
            self._session.usage_history[-1].tok_per_s if self._session.usage_history else None
        )
        self._queue.put_nowait(("usage", (turn_usage, total_usage, tok_per_s)))

    def notice(self, message: str) -> None:
        self._queue.put_nowait(("notice", message))

    def warning(self, message: str) -> None:
        self._queue.put_nowait(("warning", message))

    def error(self, message: str) -> None:
        self._queue.put_nowait(("error", message))

    def info(self, message: str, *, style: str = "dim", folded: bool = False) -> None:
        self._queue.put_nowait(("info", (message, style, folded)))

    def start_status(self) -> None:
        """开始一轮任务或手动压缩的实时活动状态与计时。"""
        self._last_elapsed = None
        self._tracker.begin_turn()
        self._app.refresh_activity()

    def status(self, phase: StatusPhase, detail: str = "") -> None:
        """切换活动阶段（思考中 / 生成中 / 调用工具 / 等待审批 / 压缩 / 评估目标）。"""
        self._tracker.enter(phase, detail)
        self._app.refresh_activity()

    def activity(self, activity: StatusActivity, detail: str = "") -> None:
        """切换细分活动（思考/生成/阅读/搜索/修改/执行/验证/委派/压缩/等待审批）。"""
        self._tracker.enter_activity(activity, detail)
        self._app.refresh_activity()

    def step_start(self, tokens_up: int = 0, *, estimated: bool = True) -> None:
        """新的模型调用开始：重置本步计时并写入估算上行 token。"""
        self._tracker.reset_step(tokens_up, estimated=estimated)
        self._app.refresh_activity()

    def step_update(self, tokens_down: int, *, estimated: bool = True) -> None:
        """流式输出期间更新本步已收到的下行 token 估算与实时速率。"""
        self._tracker.update_tokens_down(tokens_down, estimated=estimated)
        self._app.refresh_activity()

    def reset_stream(self) -> None:
        """新一轮模型请求前重置实时速率窗口。"""
        self._tracker.reset_stream()

    def record_stream_tokens(self, tokens_down: int) -> None:
        """流式接收输出时更新实时估算速率。"""
        self._tracker.record_stream_tokens(tokens_down)

    def step_usage(self, usage: TokenUsage, elapsed: float) -> None:
        """模型调用结束：快照里的 token 换成真实值，并排队留一行本步小字。"""
        if self._tracker.active:
            self._tracker.set_step_usage(usage.prompt_tokens, usage.completion_tokens)
        self._app.refresh_activity()
        self._queue.put_nowait(("step_usage", (usage, elapsed)))

    def stop_status(self, *, completed: bool = True, show_elapsed: bool = True) -> None:
        """冻结本轮耗时并收起实时活动行。"""
        del completed, show_elapsed
        if self._tracker.active:
            self._last_elapsed = self._tracker.finish()
            self._app.refresh_activity()

    def finish(self, *, completed: bool = True) -> None:
        self.stop_status(completed=completed, show_elapsed=completed)
        self._queue.put_nowait(("finish", (completed, self._last_elapsed)))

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
        if kind == "user":  # 自己提问：不管翻到哪里都回到最新
            if isinstance(payload, tuple):
                text, atts = payload
            else:
                text, atts = payload, ()
            await self._mount(
                UserMessage(self.user_name, text, attachments=atts), force=True
            )
        elif kind == "text":
            await self._write_text(payload)
        elif kind == "tool_call":
            await self._close_stream()
            call: ToolCall = payload
            line = ToolResultBlock(call, status="running")
            key = call.id or f"_anon_{id(call)}"
            self._pending_tools[key] = (line, time.monotonic())
            await self._mount(line)
        elif kind == "tool_result":
            call, result = payload
            await self._close_stream()
            key = call.id or f"_anon_{id(call)}"
            pending = self._pending_tools.pop(key, None)
            if pending is not None:
                line_widget, started_at = pending
                line_widget.mark_finished(result, elapsed=max(0.0, time.monotonic() - started_at))
            else:
                line = ToolResultBlock(call)
                line.mark_finished(result)
                await self._mount(line)
        elif kind == "usage":
            turn_usage, total_usage, tok_per_s = payload
            await self._close_stream()
            footer = UsageFooter(
                turn_usage,
                total_usage,
                model=self._model,
                permission=self._permission,
                tok_per_s=tok_per_s,
            )
            self._last_usage_footer = footer
            await self._mount(footer)
            self._app.refresh_status()
        elif kind == "notice":
            await self._mount(SystemLine(payload, kind="notice"))
            self._app.refresh_status()
        elif kind == "step_usage":
            usage, elapsed = payload
            await self._close_stream()
            await self._mount(SystemLine(step_usage_text(usage, elapsed), kind="info", style="dim"))
        elif kind == "warning":
            await self._mount(SystemLine(payload, kind="warning"))
        elif kind == "error":
            await self._mount(SystemLine(payload, kind="error"))
        elif kind == "info":
            message, style, folded = payload
            await self._mount(SystemLine(message, kind="info", style=style, folded=folded))
        elif kind == "finish":
            completed, elapsed = payload
            await self._close_stream()
            if (
                completed
                and elapsed is not None
                and elapsed >= 0.05
                and self._last_usage_footer is not None
            ):
                self._last_usage_footer.set_elapsed(elapsed)
            self._pending_tools.clear()
            self._app.refresh_status()

    async def _write_text(self, chunk: str) -> None:
        if self._stream is None:
            message = AssistantMessage(self.agent_name)
            await self._mount(message)
            self._stream = Markdown.get_stream(message.markdown)
            self._stream_widget = message
        if self._stream_widget is not None:
            self._stream_widget.text += chunk
        await self._stream.write(chunk)
        self._scroll_throttled()

    async def _close_stream(self) -> None:
        if self._stream is not None:
            stream, self._stream = self._stream, None
            self._stream_widget = None
            await stream.stop()

    async def _mount(self, widget: Widget, *, force: bool = False) -> None:
        await self._app.mount_message(widget, scroll=self.scroll, force=force)
        self._last_scroll = time.monotonic()

    def _scroll_throttled(self) -> None:
        now = time.monotonic()
        if now - self._last_scroll >= _SCROLL_INTERVAL:
            self._last_scroll = now
            self._app.scroll_to_end(self.scroll)
