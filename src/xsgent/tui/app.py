"""Textual 全屏界面：布局、输入、回合调度与审批应答。

只复用现有 core（Agent 回调、ApprovalResponder、SessionStore、斜杠命令），
不复制 Agent 循环与审批语义；行模式（xsgent chat）保持原样。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path
from typing import Any, ClassVar, cast

from openai.types.chat import ChatCompletionMessageParam
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import VerticalScroll
from textual.css.query import NoMatches
from textual.widget import Widget
from textual.widgets import Static
from textual.worker import Worker

from xsgent import __version__
from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.loop import AgentError
from xsgent.agent.permissions import confines_to_workspace
from xsgent.agent.sandbox_linux import SandboxProvider
from xsgent.agent.session import Session, SessionStore, is_checkpoint_message
from xsgent.agent.tools import build_default_registry
from xsgent.cli import (
    _announce_session,
    _handle_goal_command,
    _handle_slash_command,
    _print_permission_warning,
    _run_agent_turn,
    _sandbox_backend_text,
)
from xsgent.config import Settings, model_display
from xsgent.llm import LLMError, ToolCall
from xsgent.render import format_count
from xsgent.tui.formatting import write_file_change
from xsgent.tui.renderer import TuiRenderer
from xsgent.tui.screens import ApprovalScreen
from xsgent.tui.widgets import (
    AssistantMessage,
    PromptInput,
    SystemLine,
    ToolCallLine,
    ToolResultBlock,
    UserMessage,
)

# 恢复会话时最多重放的消息条数，避免超长历史拖慢启动
_REPLAY_LIMIT = 50
# 空闲时连按两次 Ctrl+C 退出的确认窗口（秒）
_EXIT_CONFIRM_SECONDS = 2.0


class XsgentApp(App[None]):
    """xsgent 的 Textual 全屏界面。"""

    CSS = """
    Screen {
        layout: vertical;
    }

    #status {
        dock: top;
        height: 1;
        background: $boost;
        padding: 0 1;
    }

    #transcript {
        height: 1fr;
        padding: 0 1;
    }

    #hint {
        height: 1;
        padding: 0 1;
    }

    #prompt {
        margin: 0 1 1 1;
    }

    .message {
        width: 100%;
    }

    .user {
        margin-top: 1;
    }

    .assistant-name {
        color: $success;
        text-style: bold;
        margin-top: 1;
    }

    AssistantMessage {
        height: auto;
        margin-bottom: 1;
    }

    .tool-call {
        padding-left: 2;
    }

    .tool-result {
        padding-left: 4;
    }

    .usage {
        padding-left: 2;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+c", "interrupt", "中断当前回合/退出", priority=True),
        Binding("ctrl+q", "quit_app", "退出", priority=True),
    ]

    def __init__(
        self,
        *,
        settings: Settings,
        root: Path,
        store: SessionStore,
        session: Session,
        resumed: bool = False,
        provider: SandboxProvider | None = None,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._root = root
        self._store = store
        self._session = session
        self._resumed = resumed
        self._provider = provider
        self._renderer = TuiRenderer(self)
        self._busy = False
        self._active_worker: Worker[None] | None = None
        self._exit_armed_at: float | None = None  # 空闲时第一次 Ctrl+C 的时间

    @property
    def session(self) -> Session:
        return self._session

    # ---- 生命周期 ---------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static("", id="status")
        yield VerticalScroll(id="transcript")
        yield Static("", id="hint")
        yield PromptInput(
            settings=self._settings,
            placeholder="输入问题，或 /help 查看命令；Ctrl+C 中断当前回合",
            id="prompt",
        )

    async def on_mount(self) -> None:
        self._renderer.start()
        self.refresh_status()
        _print_permission_warning(
            self._session.permission, self._renderer, self._provider, show_backend=False
        )
        _announce_session(self._session, self._renderer, resumed=self._resumed)
        self._renderer.info("输入 /help 查看命令，/exit 或 Ctrl+Q 退出。")
        await self._renderer.idle()
        if self._resumed:
            await self._replay()
        self._set_idle_hint()
        self.query_one("#prompt", PromptInput).focus()

    async def on_unmount(self) -> None:
        await self._renderer.aclose()

    # ---- 布局辅助 ---------------------------------------------------------

    async def mount_message(self, widget: Widget) -> None:
        """把一条消息挂到对话区并滚到底部。"""
        transcript = self.query_one("#transcript", VerticalScroll)
        await transcript.mount(widget)
        self.scroll_to_end()

    def scroll_to_end(self) -> None:
        try:
            transcript = self.query_one("#transcript", VerticalScroll)
        except NoMatches:
            return
        transcript.scroll_end(animate=False)

    def refresh_status(self) -> None:
        """刷新顶部状态栏：版本、标题、模型、权限、沙箱后端、累计用量。"""
        session = self._session
        title = session.title or "（未命名）"
        model = session.model or self._settings.model
        status = Text()
        status.append(f" xSgent v{__version__}  ", style="bold cyan")
        status.append(f"· {title}  ", style="bold")
        status.append(
            f"· 模型 {model_display(self._settings, model)}  "
            f"· 权限 {session.permission.describe()}  "
            f"· 沙箱 {_sandbox_backend_text(self._provider)}  "
            f"· 用量 {format_count(session.usage.total_tokens)}",
            style="dim",
        )
        with contextlib.suppress(NoMatches):
            self.query_one("#status", Static).update(status)

    def _set_hint(self, message: str) -> None:
        with contextlib.suppress(NoMatches):
            self.query_one("#hint", Static).update(Text(message, style="dim"))

    def _set_idle_hint(self) -> None:
        """空闲提示行：常用快捷键；模型/权限由顶部状态栏常驻展示。"""
        self._set_hint(
            "Enter 发送 · ↑↓ 历史 · Ctrl+C 中断/连按退出 · /model 切换模型 · "
            "/permission 切换权限 · /help 命令"
        )

    def _disarm_exit_confirm(self) -> None:
        """退出确认窗口过期后撤销待确认状态并恢复空闲提示。"""
        if self._exit_armed_at is None:
            return
        self._exit_armed_at = None
        if not self._busy:
            self._set_idle_hint()

    def _end_busy(self) -> None:
        self._busy = False
        self._active_worker = None
        self._exit_armed_at = None
        try:
            prompt = self.query_one("#prompt", PromptInput)
        except NoMatches:
            return
        prompt.disabled = False
        prompt.focus()
        self._set_idle_hint()
        self.refresh_status()

    # ---- 输入与快捷键 -----------------------------------------------------

    async def on_input_submitted(self, event: PromptInput.Submitted) -> None:
        if self._busy:
            return
        text = event.value.strip()
        if not text:
            return
        prompt = self.query_one("#prompt", PromptInput)
        prompt.value = ""
        prompt.remember(text)
        self._exit_armed_at = None
        self._busy = True
        prompt.disabled = True
        self._set_hint("生成中…  Ctrl+C 中断当前回合")
        if text.startswith("/"):
            self._active_worker = self._run_slash(text)
        else:
            self._active_worker = self._run_turn(text)

    def action_interrupt(self) -> None:
        """Ctrl+C：运行中取消回合；空闲有输入清空；空输入连按两次退出。"""
        if self._busy:
            if self._active_worker is not None:
                self._active_worker.cancel()
            return
        try:
            prompt = self.query_one("#prompt", PromptInput)
        except NoMatches:
            return
        if prompt.value:
            prompt.value = ""
            self._exit_armed_at = None
            self._set_idle_hint()
            return
        now = time.monotonic()
        if (
            self._exit_armed_at is not None
            and now - self._exit_armed_at <= _EXIT_CONFIRM_SECONDS
        ):
            self.exit()
            return
        self._exit_armed_at = now
        self._set_hint("再按一次 Ctrl+C 退出 · Ctrl+Q 或 /exit 退出")
        self.set_timer(_EXIT_CONFIRM_SECONDS, self._disarm_exit_confirm)

    def action_quit_app(self) -> None:
        self.exit()

    # ---- 回合与命令 -------------------------------------------------------

    async def _execute_turn(self, question: str) -> None:
        """跑一个 Agent 回合；busy 状态与收尾由调用方的 worker 负责。"""
        renderer = self._renderer
        renderer.user(question)
        try:
            registry = build_default_registry(
                self._root,
                confine_to_root=confines_to_workspace(self._session.permission),
                provider=self._provider,
            )
            await _run_agent_turn(
                self._settings,
                question,
                registry,
                self._session,
                renderer,
                responders=[self._respond],
            )
        except LLMError as exc:
            renderer.error(f"错误：{exc}")
        except AgentError as exc:
            renderer.error(f"错误：{exc}")
        except asyncio.CancelledError:
            renderer.info("已取消本轮。", style="yellow")
            raise

    @work(exclusive=True, group="turn")
    async def _run_turn(self, question: str) -> None:
        try:
            await self._execute_turn(question)
        finally:
            await self._renderer.idle()
            self._end_busy()

    @work(exclusive=True, group="turn")
    async def _run_slash(self, text: str) -> None:
        keep_going = True
        try:
            name, _, argument = text.partition(" ")
            if name == "/goal":
                # 与行模式一致：/goal 设置/恢复时返回要立即运行的提问文本
                question = _handle_goal_command(
                    argument.strip(),
                    session=self._session,
                    renderer=self._renderer,
                    max_rounds=self._settings.goal_max_rounds,
                )
                if question is not None:
                    await self._execute_turn(question)
            else:
                session, keep_going = await _handle_slash_command(
                    text,
                    settings=self._settings,
                    session=self._session,
                    store=self._store,
                    root=self._root,
                    renderer=self._renderer,
                    provider=self._provider,
                )
                if session is not self._session:
                    self._session = session
                    self._renderer.set_names(
                        user_name=session.user_name, agent_name=session.agent_name
                    )
        finally:
            await self._renderer.idle()
            if keep_going:
                self._end_busy()
            else:
                self.exit()

    async def _respond(self, request: ApprovalRequest) -> ApprovalOutcome:
        """审批应答者：弹模态框等结果；取消回合或直接关闭弹窗都按拒绝处理。"""
        call = self._renderer.last_call
        change = (
            write_file_change(call, self._root)
            if request.tool_name == "write_file"
            else None
        )
        screen = ApprovalScreen(request, call=call, change=change)
        try:
            outcome = await self.push_screen_wait(screen)
        except asyncio.CancelledError:
            if screen is self.screen:
                self.pop_screen()
            raise
        if isinstance(outcome, ApprovalOutcome):
            return outcome
        return ApprovalOutcome.REJECTED

    # ---- 会话恢复重放 -----------------------------------------------------

    async def _replay(self) -> None:
        messages = self._session.messages
        if not messages:
            return
        start = max(0, len(messages) - _REPLAY_LIMIT)
        if start:
            await self.mount_message(
                SystemLine(
                    f"只显示最近 {len(messages) - start} 条消息（共 {len(messages)} 条历史）。"
                )
            )
        for message in messages[start:]:
            await self._replay_message(message)

    async def _replay_message(self, message: ChatCompletionMessageParam) -> None:
        data = cast(dict[str, Any], message)
        role = data.get("role")
        content = data.get("content")
        text = content if isinstance(content, str) else ""
        if role == "user":
            if is_checkpoint_message(message):
                await self.mount_message(SystemLine("（更早的对话已压缩为检查点摘要）"))
            elif text:
                await self.mount_message(UserMessage(self._session.user_name, text))
        elif role == "assistant":
            if text:
                block = AssistantMessage(self._session.agent_name)
                await self.mount_message(block)
                await block.markdown.update(text)
            for raw_call in data.get("tool_calls") or []:
                if not isinstance(raw_call, dict):
                    continue
                function = raw_call.get("function")
                if not isinstance(function, dict):
                    continue
                call = ToolCall(
                    id=str(raw_call.get("id", "")),
                    name=str(function.get("name", "")),
                    arguments=str(function.get("arguments", "")),
                )
                await self.mount_message(ToolCallLine(call))
        elif role == "tool":
            await self.mount_message(ToolResultBlock(text))
