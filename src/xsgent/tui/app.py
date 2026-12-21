"""Textual 全屏界面：现代双极主题、欢迎卡片、实时阶段指示、斜杠浮层与无框输入栏。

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
from textual.containers import Horizontal, VerticalScroll
from textual.css.query import NoMatches
from textual.widget import Widget
from textual.widgets import Input, Static
from textual.worker import Worker

from xsgent import __version__
from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.loop import AgentError
from xsgent.agent.permissions import SandboxMode, confines_to_workspace
from xsgent.agent.sandbox_linux import SandboxProvider
from xsgent.agent.session import Session, SessionStore, is_checkpoint_message
from xsgent.agent.tools import build_default_registry
from xsgent.cli import (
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
from xsgent.tui.screens import ApprovalScreen, HelpScreen
from xsgent.tui.theme import (
    XSGENT_DARK_THEME,
    XSGENT_LIGHT_THEME,
    permission_badge,
    shorten_path,
)
from xsgent.tui.widgets import (
    ActivityBar,
    AssistantMessage,
    GoalBar,
    PromptInput,
    SlashMenu,
    SystemLine,
    ToolCallLine,
    ToolResultBlock,
    UserMessage,
    WelcomeBanner,
)

# 恢复会话时最多重放的消息条数，避免超长历史拖慢启动
_REPLAY_LIMIT = 50
# 空闲时连按两次 Ctrl+C 退出的确认窗口（秒）
_EXIT_CONFIRM_SECONDS = 2.0
# 实时任务状态行的动画刷新间隔（10Hz）
_ACTIVITY_TICK_SECONDS = 0.1


class XsgentApp(App[None]):
    """xsgent 的 Textual 全屏界面（参考 Claude Code 与 Hermes TUI 排版）。"""

    CSS = """
    Screen {
        layout: vertical;
        background: $background;
        color: $foreground;
    }

    #status {
        dock: top;
        height: 1;
        background: $surface;
        padding: 0 2;
    }

    #transcript {
        height: 1fr;
        padding: 0 2 1 2;
        scrollbar-size-vertical: 1;
    }

    .welcome-banner {
        width: 100%;
        margin: 1 0 0 0;
        padding: 0 2;
        background: $surface;
        border: round $primary 55%;
    }

    .message {
        width: 100%;
    }

    .user {
        margin-top: 1;
        padding: 0 1;
        background: $panel;
        border-left: thick $primary;
    }

    AssistantMessage {
        height: auto;
        margin-top: 1;
        margin-bottom: 0;
    }

    .assistant-name {
        margin-bottom: 0;
    }

    AssistantMessage > Markdown {
        margin: 0 0 0 2;
        padding: 0;
    }

    .tool-call {
        margin-top: 0;
        padding-left: 2;
    }

    .tool-result {
        margin-bottom: 1;
        padding-left: 4;
    }

    .usage {
        margin-top: 1;
        padding-left: 2;
    }

    .system {
        margin-top: 1;
        padding-left: 2;
    }

    .system.notice {
        border-left: tall $warning;
        padding-left: 1;
    }

    .system.warning, .system.error {
        border-left: tall $error;
        padding-left: 1;
    }

    #slash-menu {
        margin: 0 2;
        padding: 0 1;
        background: $surface;
        border: round $primary 60%;
    }

    #goal-bar {
        height: 1;
        padding: 0 2;
        background: $surface;
    }

    #activity-bar {
        height: 1;
        padding: 0 2;
    }

    #composer {
        height: auto;
        min-height: 3;
        background: $surface;
        border-top: solid $panel;
        border-bottom: solid $panel;
        padding: 0 2;
        align: left middle;
    }

    #prompt-prefix {
        width: auto;
        height: 1;
        padding: 0;
    }

    #prompt {
        width: 1fr;
        height: 1;
        border: none;
        background: transparent;
        padding: 0;
        margin: 0;
    }

    #prompt:focus {
        border: none;
        background: transparent;
    }

    #prompt:disabled {
        opacity: 0.65;
    }

    #hint {
        height: 1;
        padding: 0 2;
        background: $background;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+c", "interrupt", "中断当前回合/退出", priority=True),
        Binding("ctrl+q", "quit_app", "退出", priority=True),
        Binding("shift+tab", "cycle_permission", "切换读写权限", priority=True),
        Binding("f1", "show_help", "快捷键与命令", priority=True),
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
        self.register_theme(XSGENT_DARK_THEME)
        self.register_theme(XSGENT_LIGHT_THEME)
        self.theme = "xsgent-dark"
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
        yield SlashMenu()
        yield GoalBar()
        yield ActivityBar()
        with Horizontal(id="composer"):
            yield Static(Text("❯ ", style="bold #e5a93c"), id="prompt-prefix")
            yield PromptInput(
                settings=self._settings,
                on_completion_state=self._on_prompt_completion_state,
                placeholder="输入问题，或输入 / 查看命令…",
                id="prompt",
            )
        yield Static("", id="hint")

    async def on_mount(self) -> None:
        self._renderer.start()
        self.set_interval(_ACTIVITY_TICK_SECONDS, self.refresh_activity)
        self.refresh_status()
        await self.mount_message(
            WelcomeBanner(
                settings=self._settings,
                session=self._session,
                cwd=self._root,
                sandbox_text=_sandbox_backend_text(self._provider),
                resumed=self._resumed,
            )
        )
        _print_permission_warning(
            self._session.permission, self._renderer, self._provider, show_backend=False
        )
        await self._renderer.idle()
        if self._resumed:
            await self._replay()
        self._set_idle_hint()
        self.query_one("#prompt", PromptInput).focus()

    async def on_unmount(self) -> None:
        await self._renderer.aclose()

    # ---- 布局与状态刷新 ---------------------------------------------------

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
        self.call_after_refresh(transcript.scroll_end, animate=False)

    def refresh_status(self) -> None:
        """刷新顶部状态栏与底部常驻目标条：版本、标题、模型、权限、用量、目录与沙箱。"""
        session = self._session
        title = session.title or "新会话"
        model = session.model or self._settings.model
        perm_glyph, perm_style = permission_badge(session.permission)

        status = Text(no_wrap=True, overflow="ellipsis")
        status.append(f"✦ xSgent v{__version__} ", style="bold #d97757")
        status.append("· ", style="dim")
        status.append(f"{title} ", style="bold")
        status.append("· ", style="dim")
        status.append(f"{model_display(self._settings, model)} ", style="#6cb6ff")
        status.append("· ", style="dim")
        status.append(f"{perm_glyph} {session.permission.describe()} ", style=perm_style)
        status.append(
            f"· 用量 {format_count(session.usage.total_tokens)} "
            f"· {shorten_path(self._root, max_chars=24)} "
            f"· 沙箱 {_sandbox_backend_text(self._provider)}",
            style="dim",
        )
        with contextlib.suppress(NoMatches):
            self.query_one("#status", Static).update(status)
        with contextlib.suppress(NoMatches):
            self.query_one(GoalBar).refresh_goal(
                session, max_rounds=self._settings.goal_max_rounds
            )

    def refresh_activity(self) -> None:
        """10Hz 与阶段切换时刷新输入区上方的实时活动状态行。"""
        now = time.monotonic()
        snapshot = self._renderer.status_snapshot(now)
        frame = int(now * 10)
        with contextlib.suppress(NoMatches):
            self.query_one(ActivityBar).refresh_snapshot(snapshot, frame=frame)

    def _refresh_slash_menu(self, active_value: str | None = None) -> None:
        try:
            prompt = self.query_one("#prompt", PromptInput)
            menu = self.query_one(SlashMenu)
        except NoMatches:
            return
        menu.update_for_input(
            prompt.value,
            settings=self._settings,
            session=self._session,
            active_value=active_value if active_value is not None else prompt.active_completion,
            busy=self._busy,
        )

    def _on_prompt_completion_state(self, active_value: str | None) -> None:
        self._refresh_slash_menu(active_value)

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "prompt":
            return
        prompt = cast(PromptInput, event.input)
        if prompt.active_completion is not None and event.value != prompt.active_completion:
            prompt._reset_completion()
            return
        self._refresh_slash_menu(prompt.active_completion)

    def _set_prompt_prefix(self, *, busy: bool) -> None:
        glyph = (
            Text("… ", style="dim")
            if busy
            else Text("❯ ", style="bold #e5a93c")
        )
        with contextlib.suppress(NoMatches):
            self.query_one("#prompt-prefix", Static).update(glyph)

    def _set_hint(self, content: Text | str) -> None:
        renderable = (
            content if isinstance(content, Text) else Text(content, style="dim")
        )
        with contextlib.suppress(NoMatches):
            self.query_one("#hint", Static).update(renderable)

    def _set_idle_hint(self) -> None:
        """底部常驻提示行：效仿 Claude Code 在左下角突出当前权限档位与快捷提示。"""
        perm_glyph, perm_style = permission_badge(self._session.permission)
        hint = Text(no_wrap=True, overflow="ellipsis")
        hint.append(
            f"{perm_glyph} {self._session.permission.describe()}",
            style=perm_style,
        )
        hint.append(" (Shift+Tab) ", style="dim")
        hint.append(
            "· /model 切换模型 · /help 命令 · F1 快捷键 · Ctrl+C 中断/连按退出",
            style="dim",
        )
        self._set_hint(hint)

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
        self._set_prompt_prefix(busy=False)
        try:
            prompt = self.query_one("#prompt", PromptInput)
        except NoMatches:
            return
        prompt.disabled = False
        prompt.focus()
        self._refresh_slash_menu()
        self.refresh_activity()
        self.refresh_status()
        self._set_idle_hint()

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
        self._set_prompt_prefix(busy=True)
        with contextlib.suppress(NoMatches):
            self.query_one(SlashMenu).hide()
        self._set_hint("正在执行…  Ctrl+C 中断当前回合 · F1 快捷键")
        if text.startswith("/"):
            self._active_worker = self._run_slash(text)
        else:
            self._active_worker = self._run_turn(text)

    def action_cycle_permission(self) -> None:
        """Shift+Tab：空闲时在 read-only 与 workspace-write 两档安全预设间切换。

        不会通过快捷键意外切入 danger-full-access（后者需显式执行 /permission danger-full-access）；
        若当前处于 danger-full-access 或 custom，按 Shift+Tab 会安全收回到 workspace-write。
        """
        if self._busy or isinstance(self.screen, (ApprovalScreen, HelpScreen)):
            return
        current = self._session.permission
        target = (
            "workspace-write"
            if current.sandbox is not SandboxMode.WORKSPACE_WRITE
            or current.preset_name != "workspace-write"
            else "read-only"
        )
        self._session.set_permission(target)
        self.refresh_status()
        self._set_idle_hint()
        self._refresh_slash_menu()

    def action_show_help(self) -> None:
        """F1：打开快捷键与斜杠命令速查弹窗。"""
        if isinstance(self.screen, (ApprovalScreen, HelpScreen)):
            return
        self.push_screen(HelpScreen())

    def action_interrupt(self) -> None:
        """Ctrl+C：运行中取消回合；空闲有输入清空；空输入连按两次退出。"""
        if self._busy:
            if self._active_worker is not None:
                self._active_worker.cancel()
            return
        if isinstance(self.screen, HelpScreen):
            self.pop_screen()
            return
        try:
            prompt = self.query_one("#prompt", PromptInput)
        except NoMatches:
            return
        if prompt.value:
            prompt.value = ""
            prompt._reset_completion()
            self._exit_armed_at = None
            self._refresh_slash_menu()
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
        self._set_hint(
            Text("⚠ 再按一次 Ctrl+C 退出 · Ctrl+Q 或 /exit 退出", style="bold #d29922")
        )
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
            renderer.info(renderer.cancel_message(), style="#d29922")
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
        previous_session = self._session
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
                self.refresh_status()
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
                if session is not previous_session:
                    self._session = session
                    self._renderer.set_names(
                        user_name=session.user_name, agent_name=session.agent_name
                    )
                    await self._renderer.idle()
                    await self._reset_transcript_for_new_session()
        finally:
            await self._renderer.idle()
            if keep_going:
                self._end_busy()
            else:
                self.exit()

    async def _reset_transcript_for_new_session(self) -> None:
        """/clear 开启新会话后清屏并重新挂载欢迎卡片，保持界面整洁。"""
        try:
            transcript = self.query_one("#transcript", VerticalScroll)
        except NoMatches:
            return
        await transcript.remove_children()
        await self.mount_message(
            WelcomeBanner(
                settings=self._settings,
                session=self._session,
                cwd=self._root,
                sandbox_text=_sandbox_backend_text(self._provider),
                resumed=False,
            )
        )
        await self.mount_message(
            SystemLine(f"已开始新会话：{self._session.id}", kind="info")
        )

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
        replayed_calls: dict[str, tuple[ToolCall, ToolCallLine]] = {}
        for message in messages[start:]:
            await self._replay_message(message, replayed_calls)

    async def _replay_message(
        self,
        message: ChatCompletionMessageParam,
        replayed_calls: dict[str, tuple[ToolCall, ToolCallLine]],
    ) -> None:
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
                line = ToolCallLine(call, status="done")
                if call.id:
                    replayed_calls[call.id] = (call, line)
                await self.mount_message(line)
        elif role == "tool":
            call_id = str(data.get("tool_call_id", ""))
            matched = replayed_calls.get(call_id)
            matched_call: ToolCall | None = None
            if matched is not None:
                matched_call, line_widget = matched
                line_widget.mark_finished(is_error=text.startswith("错误："))
            await self.mount_message(
                ToolResultBlock(
                    text, matched_call, dark=self.current_theme.dark
                )
            )
