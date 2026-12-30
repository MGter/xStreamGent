"""Textual 全屏界面：现代双极主题、欢迎卡片、实时阶段指示、斜杠浮层与无框输入栏。

只复用现有 core（Agent 回调、ApprovalResponder、SessionStore、斜杠命令），
不复制 Agent 循环与审批语义；行模式（xsgent chat）保持原样。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast

from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult, ScreenStackError, SuspendNotSupported
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.filter import LineFilter
from textual.geometry import Offset
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widget import Widget
from textual.widgets import Input, OptionList, Static, TextArea
from textual.worker import Worker

from xsgent import __version__, model_catalog, persona
from xsgent.agent import suggest
from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.ask import AskOutcome, AskRequest, AskResponse
from xsgent.agent.loop import AgentError
from xsgent.agent.permissions import SandboxMode, confines_to_workspace
from xsgent.agent.recovery import recover_interrupted_session
from xsgent.agent.sandbox_linux import SandboxProvider, select_sandbox_provider
from xsgent.agent.session import (
    ExternalChange,
    Session,
    SessionBusyError,
    SessionError,
    SessionStore,
    fork_cut,
    fork_session,
    is_temp_workspace,
)
from xsgent.app import commands
from xsgent.app.commands import CompletionContext
from xsgent.app.inbox import InboxState, InboxStore, max_staged_seq
from xsgent.app.turns import (
    download_command,
    effective_effort,
    handle_goal_command,
    handle_slash_command,
    model_with_effort,
    print_permission_warning,
    remote_status_text,
    sandbox_backend_text,
    skill_command,
    swarm_command,
    swarm_kwargs,
    system_prompt_preview,
)
from xsgent.app.turns import (
    run_agent_turn as _run_agent_turn,  # 保留此名以兼容 tests/test_tui.py 的 monkeypatch
)
from xsgent.app.zmodem import TransferResult
from xsgent.attachments import (
    MAX_ATTACHMENTS_PER_MESSAGE,
    Attachment,
    attachment_from_path,
    extract_message_parts,
)
from xsgent.config import Settings, model_display, xsgent_home
from xsgent.extensions.runtime import ExtensionRuntime
from xsgent.llm import LLMError, ToolCall, preload_sdk
from xsgent.logs import get_logger, install_asyncio_handler, preview
from xsgent.remote import active as remote_active
from xsgent.remote.active import (
    origin_for,
    workspace_for,
    workspace_problem,
    workspace_registry,
)
from xsgent.remote.client import RemoteWorkspace
from xsgent.remote.protocol import RemoteError
from xsgent.remote.registry import RemoteSandboxInfo
from xsgent.remote.target import RemoteTarget
from xsgent.render import format_count
from xsgent.terminal import ssh_spec
from xsgent.tui.explorer import Explorer, send_to_terminal
from xsgent.tui.formatting import write_file_change
from xsgent.tui.hints import HintScreen, HintTarget
from xsgent.tui.keymap import ACTIONS as KEY_ACTIONS
from xsgent.tui.keymap import (
    DEFAULT_KEYS,
    key_display,
    load_keymap,
    short_label,
    works_in_terminal,
)
from xsgent.tui.preferences import (
    WorkspaceState,
    load_collapsed_workspaces,
    load_theme,
    load_tui_settings,
    load_workspace_order,
    move_workspace_order,
    order_workspaces,
    save_collapsed_workspaces,
    save_theme,
    save_workspace_order,
)
from xsgent.tui.remote_screens import (
    RemoteConnectScreen,
    RemoteFolderScreen,
    close_in_background,
)
from xsgent.tui.renderer import TuiRenderer
from xsgent.tui.screens import (
    ApprovalScreen,
    AskScreen,
    HelpScreen,
    MessageMenu,
    RenameScreen,
    SettingsResult,
    SettingsScreen,
    SubagentDetailScreen,
    ThemeScreen,
    UploadAttachmentScreen,
)
from xsgent.tui.terminal_panel import TerminalPanel, TerminalView
from xsgent.tui.theme import (
    DEFAULT_VARIABLES,
    THEMES,
    XSGENT_DARK_THEME,
    ThemePalette,
    key_button,
    permission_badge,
    shorten_path,
)
from xsgent.tui.widgets import (
    WORKSPACE_OPTION_PREFIX,
    ActivityBar,
    AssistantMessage,
    AttachmentBar,
    GoalBar,
    JumpToLatest,
    MetricsPanel,
    PanelCloseButton,
    PromptInput,
    ResizeHandle,
    SessionList,
    SlashMenu,
    StagedBar,
    SubagentPanel,
    SubagentRow,
    SuggestionBar,
    SystemLine,
    ToolResultBlock,
    TranscriptScroll,
    UserMessage,
    WelcomeBanner,
    transcript_widgets,
)

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入约 0.45 s，推迟到真正发请求时
    from openai.types.chat import ChatCompletionMessageParam

_log = get_logger(__name__)


def _following(scroll: VerticalScroll) -> bool:
    """对话区是否在跟随新内容（用户没有往上翻看）。"""
    return not isinstance(scroll, TranscriptScroll) or scroll.following


# 恢复会话时最多重放的消息条数，避免超长历史拖慢启动
_REPLAY_LIMIT = 50
# 空闲时连按两次 Ctrl+C 退出的确认窗口（秒）
_EXIT_CONFIRM_SECONDS = 2.0
# 实时任务状态行的动画刷新间隔（10Hz）
_ACTIVITY_TICK_SECONDS = 0.1
# 最多保留多少个空闲会话的对话区（切走后再切回来不用重放）；运行中的会话不受限制
_MAX_IDLE_VIEWS = 16
# 右上角带 ✕ 关闭按钮的面板（与 action_explore 的面板名一致）
_CLOSABLE_PANELS = ("sessions", "chat", "files", "git", "agents", "metrics", "terminal")
_CLOSE_BUTTON_TICK_SECONDS = 0.2  # 面板拖动、开关后 ✕ 跟随位置的刷新间隔
_EXTERNAL_CHECK_SECONDS = 2.0  # 检查会话是否被别处（Web / 命令行 / 另一个 TUI）写过的间隔


def _shorten_remote(path: str) -> str:
    """远端路径过长时只留最后一级目录名（不按本机主目录折叠成 ~）。"""
    return path if len(path) <= 18 else f"…/{path.rstrip('/').rpartition('/')[2]}"


def terminal_supports_unicode() -> bool:
    """终端编码能表示盲文/框线字符时用 Unicode 动画，否则退回 `|/-\\`。"""
    encoding = getattr(sys.stdout, "encoding", None)
    if not encoding:
        return True
    try:
        "⠋".encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def status_animation_enabled(settings: Settings) -> bool:
    """活动状态栏是否播放动画：设置开着且不是 dumb 终端。"""
    if not settings.animate_status:
        return False
    return os.environ.get("TERM", "").strip().lower() != "dumb"


@dataclass(eq=False)
class _PendingApproval:
    """后台会话的审批请求：等用户切到该会话时再弹窗，结果通过 future 交回 Agent。"""

    request: ApprovalRequest
    call: ToolCall | None
    change: Any
    future: asyncio.Future[ApprovalOutcome]


@dataclass(eq=False)
class _PendingAsk:
    """后台会话的提问请求：等用户切到该会话时再弹窗，结果通过 future 交回 Agent。"""

    request: AskRequest
    future: asyncio.Future[AskResponse]
    screen: AskScreen | None = None


@dataclass(frozen=True)
class QueuedInput:
    """排队中等待执行的用户输入（可含附件）。"""

    text: str
    attachments: tuple[Attachment, ...] = ()


@dataclass(frozen=True)
class StagedMessage:
    """暂存区里的一条待发送消息：不自动插话，本轮正常结束后自动按序提交。"""

    id: str
    text: str
    attachments: tuple[Attachment, ...] = ()
    origin: str = "user"  # user | recovered（中断恢复条需用户确认，绝不自动发送）
    note: str = ""
    request_id: str = ""

    def display_text(self) -> str:
        body = self.text
        if self.attachments:
            body = f"{self.text} [附件×{len(self.attachments)}]".strip()
        if self.origin == "recovered":
            return f"↺ [已中断恢复] {body}"
        return body


def _extension_root_key(root: Any) -> Path | None:
    """扩展缓存用的工作区键：规范化为 resolve 后的路径，非法/非路径对象返回 None。"""
    if not isinstance(root, (str, os.PathLike)):
        return None
    try:
        return Path(root).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


@dataclass(eq=False)
class SessionView:
    """一个会话在界面里的全部运行时状态：对话区、渲染器、正在跑的回合与排队输入。

    任务与“当前看的会话”解耦：回合在 worker 里跑，渲染到自己的对话区（切走后只是隐藏），
    所以输入框随时可用、随时可以切换会话；左侧会话列表展示每个会话的任务状态。
    """

    session: Session
    root: Path
    renderer: TuiRenderer
    resumed: bool = False
    scroll: VerticalScroll | None = None
    worker: Worker[None] | None = None
    queue: deque[str | QueuedInput] = field(default_factory=deque)
    queued_item_ids: deque[str] = field(default_factory=deque)
    active_inbox_item: str = ""
    staged: list[StagedMessage] = field(default_factory=list)
    staged_seq: int = 0
    recovered_notice: str = ""
    pending_attachments: list[Attachment] = field(default_factory=list)
    # 回合中插话：用户显式选择“直接插入”后，在下一次模型请求前交给模型（H6）
    interjections: deque[str] = field(default_factory=deque)
    approvals: list[_PendingApproval] = field(default_factory=list)
    asks: list[_PendingAsk] = field(default_factory=list)
    state: str = "idle"  # idle / running / done / failed / cancelled
    started_at: float | None = None
    unread: bool = False  # 后台完成后还没切过来看
    last_active: float = field(default_factory=time.monotonic)
    asked: bool = False  # 本次任务是提问（而非斜杠命令）：结束后才生成下一问建议
    suggestions: list[str] = field(default_factory=list)  # 下一问建议
    suggest_gen: int = 0
    suggest_worker: Worker[None] | None = None  # 正在生成建议的后台任务

    @property
    def running(self) -> bool:
        return self.worker is not None

    def badge(self) -> tuple[str, str] | None:
        """会话列表里的状态标记（文字, 样式）；空闲且已读时返回 None。"""
        if self.approvals:
            return "⚠ 待审批", "bold #d29922"
        if self.asks:
            return "❓ 待回答", "bold #d29922"
        if self.running:
            parts = ["⟳ 运行中"]
            if self.staged:
                parts.append(f"暂存 {len(self.staged)}")
            if self.queue:
                parts.append(f"排队 {len(self.queue)}")
            return " · ".join(parts), "bold #6cb6ff"
        if self.unread:
            if self.state == "failed":
                return "✗ 出错", "bold #f85149"
            return "✓ 已完成", "bold #3fb950"
        if self.staged:
            return f"▣ 暂存 {len(self.staged)}", "bold #e5a93c"
        return None


class XsgentApp(App[None]):
    """xsgent 的 Textual 全屏界面（参考 Claude Code 与 Hermes TUI 排版）。"""

    CSS = """
    Screen {
        layout: vertical;
        layers: base overlay;
        background: $background;
        color: $foreground;
    }
    /* 上面的 Screen 规则会盖过各弹窗 DEFAULT_CSS 里的半透明底：这里统一给弹窗压暗、不遮死 */
    ModalScreen { background: $background 60%; }
    .panel-close {
        layer: overlay;
        position: absolute;
        width: 3;
        height: 1;
        color: $text-muted;
        display: none;
    }
    .panel-close:hover { color: $error; text-style: bold; background: $boost; }
    .floating {
        background: transparent;
    }

    #topbar {
        dock: top;
        height: 1;
        background: $surface;
        padding: 0 1;
    }
    #status {
        width: 1fr;
        height: 1;
        padding: 0 2;
        background: $background;
    }
    .panel-toggle, .topbar-action { width: auto; height: 1; color: $text-muted; }
    .panel-toggle:hover, .topbar-action:hover { background: $boost; color: $foreground; }
    .panel-toggle.active { background: $boost; color: $foreground; text-style: bold; }
    #topbar-lead { width: auto; height: 1; }
    #topbar-gap { width: 1fr; height: 1; }

    #main { height: 1fr; }
    #center { width: 1fr; height: 1fr; min-width: 24; }
    #chat {
        width: 1fr; height: 1fr; border: round $box-chat; border-title-color: $text-muted;
    }
    #chat:focus-within {
        border: round $box-chat-focus; border-title-color: $box-chat-focus;
    }
    #right { display: none; width: 31%; height: 1fr; background: $surface; }
    #right-header {
        height: 1;
        padding: 0 1;
        background: $surface;
        border-bottom: none;
    }
    .right-tab { width: auto; height: 1; color: $text-muted; padding: 0 1 0 0; }
    .right-tab:hover { color: $foreground; background: $boost; }
    .right-tab.active { color: $primary; text-style: bold; }
    #right-header-gap { width: 1fr; height: 1; }
    #right-collapse { width: auto; height: 1; color: $text-muted; }
    #right-collapse:hover { color: $error; text-style: bold; }
    #session-pane {
        display: none; width: 22%; min-width: 20; height: 1fr; border: round $box-sessions;
        border-title-color: $text-muted; background: $surface;
    }
    #session-pane:focus-within {
        border: round $box-sessions-focus; border-title-color: $box-sessions-focus;
    }
    #session-new-row { height: 1; padding: 0 1; background: $boost; margin-bottom: 0; }
    #new-session { width: 1fr; color: $foreground; text-style: bold; }
    #new-session:hover { color: $primary; }
    #files { border: round $box-files; }
    #files:focus-within {
        border: round $box-files-focus; border-title-color: $box-files-focus;
    }
    #git { border: round $box-git; }
    #git:focus-within { border: round $box-git-focus; border-title-color: $box-git-focus; }
    #agents { border: round $box-agents; }
    #agents:focus, #agents:focus-within {
        border: round $box-agents-focus; border-title-color: $box-agents-focus;
    }
    #terminal { border: round $box-terminal; }
    #terminal:focus-within {
        border: round $box-terminal-focus; border-title-color: $box-terminal-focus;
    }
    #sessions {
        width: 1fr; height: 1fr; border: none; padding: 0; background: $surface;
        text-wrap: nowrap; text-overflow: ellipsis; scrollbar-size-vertical: 1;
    }
    #session-controls { height: auto; }
    .session-row { height: 1; }
    .session-button {
        width: auto; height: 1; color: $text-muted;
    }
    .session-button:hover { background: $boost; color: $foreground; }
    .session-button.active { background: $boost; color: $foreground; text-style: bold; }
    #settings:hover { background: $panel; }
    #transcript {
        width: 1fr;
        height: 1fr;
    }
    .session-transcript {
        width: 1fr;
        height: 1fr;
        padding: 0 2 1 2;
        scrollbar-size-vertical: 1;
    }

    .welcome-banner {
        width: 1fr;
        height: auto;
        margin: 1 2 0 2;
        padding: 0 2;
        background: $surface;
        border: round $panel;
        border-title-color: $primary;
    }
    .welcome-banner.compact {
        height: 1; margin: 0 2; padding: 0; border: none; background: $background;
    }

    .message {
        width: 100%;
    }

    .user {
        margin-top: 1;
        background: $surface;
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

    .tool-call { height: 1; padding-left: 2; }
    .tool-call.expanded { height: auto; }
    .tool-call:hover { background: $surface; }

    .usage {
        margin-top: 1;
        padding-left: 2;
    }

    .system {
        height: 1;
        padding-left: 2;
    }
    .system.expanded { height: auto; }
    .system:hover { background: $surface; }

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
        border: round $panel;
    }

    #suggestion-bar {
        height: auto;
        max-height: 5;
        padding: 0 2;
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
        border: round $panel;
        padding: 0 1;
        align: left middle;
    }
    #composer:focus-within { border: round $primary; }

    #prompt-prefix {
        width: auto;
        height: 1;
        padding: 0;
    }

    #prompt {
        width: 1fr;
        height: auto;
        max-height: 5;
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

    # Ctrl+O 最大化面板时仍然显示的屏幕级组件（顶部栏、状态栏、提示行）
    ALLOW_IN_MAXIMIZED_VIEW = "#topbar, #status, #hint"
    # Esc 在各面板里已有“返回/关闭”含义，不让 Textual 拿它来还原最大化（用 Ctrl+O 还原）
    ESCAPE_TO_MINIMIZE = False

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("ctrl+c", "interrupt", "中断当前回合/退出", priority=True),
        Binding("ctrl+q", "quit_app", "退出", priority=True),
        Binding("ctrl+end", "jump_to_latest", "回到最新", show=False),
        # 焦点不在输入框时才轮得到（输入框会先吃掉可打印字符）：同 Vimium / vim
        Binding("f", "hints", "字母标签跳转", show=False),
        Binding("i", "focus_prompt", "回到输入框", show=False),
        # 可在设置里改键的绑定：带 id，由 set_keymap 覆盖默认键（见 tui/keymap.py）
        *(
            Binding(item.default, item.action, item.label, priority=True, id=item.id)
            for item in KEY_ACTIONS
        ),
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
        extensions: ExtensionRuntime | None = None,
    ) -> None:
        super().__init__()
        for theme in THEMES:
            self.register_theme(theme)
        self._palette = ThemePalette(XSGENT_DARK_THEME)
        saved_theme = load_theme()
        self.theme = saved_theme if saved_theme in self.available_themes else "xsgent-dark"
        self._base_settings = settings
        self._settings = load_tui_settings(settings)
        self._root = root
        self._store = store
        self._resumed = resumed
        self._views: dict[str, SessionView] = {}
        self._inbox = InboxStore(store.directory)
        self._extensions = extensions
        self._extensions_by_root: dict[Path, tuple[ExtensionRuntime | None, Settings]] = {}
        initial_key = _extension_root_key(root)
        if extensions is not None and initial_key is not None:
            # 构造注入的扩展用于初始视图根（测试可注入假实现）
            self._extensions_by_root[initial_key] = (extensions, self._settings)
        self._view = self._new_view(session, root, resumed=resumed)
        self._state = WorkspaceState.load(root)
        self._drafts = self._state.drafts
        self._show_archived = self._state.session_view == "archived"
        self._session_sort = (
            self._state.session_sort
            if self._state.session_sort in ("time", "workspace")
            else "workspace"
        )
        self._right_last: list[str] = [self._state.right_last or "files"]
        self._collapsed_workspaces = load_collapsed_workspaces()  # 按工作区分组时折叠起来的工作区
        self._workspace_order = load_workspace_order()  # 按工作区分组时记住的项目顺序
        self._visible_workspaces: list[str] = []  # 当前会话列表按顺序显示的工作区
        self._focus_workspace: str | None = None  # 折叠/展开/移动后让高亮停在该工作区标题上
        self._panels: dict[str, Widget] = {}
        self._panel_widths: dict[str, int] = {}
        # 本机沙箱后端；以 --remote 启动时传入的是远端的，断开后再探测本机
        self._local_provider = provider
        self._local_session: tuple[str, Path] | None = None  # /remote off 后回到的本机会话
        self._remote_busy = False  # /remote 正在进行，避免重入
        self._exit_armed_at: float | None = None  # 空闲时第一次 Ctrl+C 的时间
        self._after_escape = False  # 上一个按键是不是 Esc
        self._armed_panel: str | None = None  # 第一次按键定位，第二次才开关
        self._transcript_expanded = False  # Ctrl+O 全展开：之后到达的工具结果也保持展开
        self._keys = load_keymap()  # 动作 id → 按键（用户自定义 + 默认）
        self.set_keymap(self._keys)

    def get_theme_variable_defaults(self) -> dict[str, str]:
        return DEFAULT_VARIABLES

    def get_line_filters(self) -> Sequence[LineFilter]:
        """把写死在文字里的默认配色换成当前主题的（见 theme.ThemePalette）。"""
        filters = super().get_line_filters()
        theme = self.current_theme
        if theme.name == XSGENT_DARK_THEME.name:
            return filters
        if self._palette.theme is not theme:
            self._palette = ThemePalette(theme)
        return [*filters, self._palette]

    def action_pick_theme(self) -> None:
        """打开配色选择；已打开时关闭并还原。"""
        if isinstance(self.screen, ThemeScreen):
            self.screen.action_cancel()
        elif not isinstance(self.screen, ModalScreen):
            self.push_screen(ThemeScreen(self.theme), self._theme_picked)

    def _theme_picked(self, name: str | None) -> None:
        if name is None:
            return
        self.theme = name
        self._remember_theme(name)

    def _theme_changed(self, theme: Theme) -> None:
        if not isinstance(self.screen, ThemeScreen):  # 预览中的不记，选定后再记
            self._remember_theme(theme.name)

    def _remember_theme(self, name: str) -> None:
        try:
            save_theme(name)
        except OSError as exc:
            _log.warning("保存配色失败：%s", exc)

    @property
    def transcript_expanded(self) -> bool:
        """当前是否处于 Ctrl+O 全展开状态（供新挂载的消息块读取）。"""
        return self._transcript_expanded

    def key_label(self, action_id: str) -> str:
        """某个可改键动作当前的按键显示名，如 "Alt+E"、"Ctrl+O"。"""
        return key_display(self._keys[action_id])

    def apply_keymap(self, keys: dict[str, str]) -> None:
        """应用新的键位，并刷新界面上所有写着按键名的地方。"""
        self._keys = dict(keys)
        self.set_keymap(self._keys)
        self._refresh_key_labels()

    def _refresh_key_labels(self) -> None:
        with contextlib.suppress(NoMatches):
            for view, toggle in (
                ("sessions", "sessions-toggle"),
                ("chat", "chat-toggle"),
                ("files", "files-toggle"),
                ("git", "git-toggle"),
                ("agents", "agents-toggle"),
                ("metrics", "metrics-toggle"),
                ("terminal", "terminal-toggle"),
            ):
                label = next(a.label for a in KEY_ACTIONS if a.id == f"panel.{view}")
                self.query_one(f"#{toggle}", Static).update(
                    key_button(short_label(self._keys[f"panel.{view}"]), label)
                )
            self.query_one("#settings", Static).update(
                key_button(short_label(self._keys["settings"]), "设置")
            )
            self.query_one("#help-button", Static).update(
                key_button(short_label(self._keys["help"]), "帮助")
            )
            self.query_one("#chat").border_title = f"{self.key_label('panel.chat')} 对话"
            self.query_one("#agents").border_title = f"{self.key_label('panel.agents')} 子代理"
            self.query_one("#metrics").border_title = f"{self.key_label('panel.metrics')} 统计"
            for panel in self.query(Explorer):
                panel.refresh_header()
        self._update_session_controls()
        if not self._busy:
            self._set_idle_hint()

    def _provider_for(self, root: Path) -> SandboxProvider | None:
        """root 所在机器的沙箱后端：远端会话与本机会话可以同时存在，各用各的。"""
        workspace = workspace_for(root)
        if workspace is not None:
            return RemoteSandboxInfo(workspace.backend, workspace.target.display())
        if isinstance(self._local_provider, RemoteSandboxInfo):
            self._local_provider = select_sandbox_provider()
        return self._local_provider

    @property
    def _provider(self) -> SandboxProvider | None:
        return self._provider_for(self._root)

    def _extension_for_key(self, key: Path) -> ExtensionRuntime | None:
        """按根取扩展运行时；设置变化时重载旧运行时以作废旧配置。"""
        settings = self._settings
        cached = self._extensions_by_root.get(key)
        if cached is not None:
            runtime, cached_settings = cached
            if cached_settings == settings:
                return runtime
            if runtime is not None:
                reload = getattr(runtime, "reload", None)
                if callable(reload):
                    reload(settings, key)
                self._extensions_by_root[key] = (runtime, settings)
                return runtime
            if not settings.plugins and not settings.mcp_servers:
                self._extensions_by_root[key] = (None, settings)
                return None
        runtime = ExtensionRuntime.create(settings, key)
        self._extensions_by_root[key] = (runtime, settings)
        return runtime

    def extensions_for(self, root: Any) -> ExtensionRuntime | None:
        """按 resolve 后的工作区根缓存扩展运行时；同一根复用同一实例。"""
        key = _extension_root_key(root)
        if key is None:
            return None
        if workspace_for(Path(root)) is not None:
            return None  # 远程工作区禁用本地项目插件
        return self._extension_for_key(key)

    def extensions_for_view(self, view: SessionView) -> ExtensionRuntime | None:
        """当前会话视图对应的扩展运行时；远程会话不启用本地项目插件。"""
        session = getattr(view, "session", None)
        remote = getattr(session, "remote", None) if session is not None else None
        if isinstance(remote, str):
            return None
        return self.extensions_for(getattr(view, "root", None))

    def _refresh_extensions(self) -> None:
        """设置变更后按新配置刷新已缓存的扩展，丢弃旧配置快照。"""
        for key in list(self._extensions_by_root):
            self._extension_for_key(key)

    def _cached_extensions(self) -> list[ExtensionRuntime]:
        runtimes: list[ExtensionRuntime] = []
        seen: set[int] = set()
        for runtime, _ in self._extensions_by_root.values():
            if runtime is not None and id(runtime) not in seen:
                seen.add(id(runtime))
                runtimes.append(runtime)
        if self._extensions is not None and id(self._extensions) not in seen:
            runtimes.append(self._extensions)
        return runtimes

    @property
    def session(self) -> Session:
        return self._view.session

    # 这些动作每次都记 info；其余（光标移动、滚动等）只在 debug 级记录，避免刷屏
    _LOGGED_ACTIONS = frozenset(
        {
            "explore",
            "settings",
            "toggle_maximize",
            "toggle_expand",
            "cycle_permission",
            "show_help",
            "hints",
            "pick_theme",
            "interrupt",
            "quit_app",
            "edit",
            "upload",
            "download",
            "stage_view",
            "find",
            "full_text_search",
        }
    )

    async def run_action(
        self, action: Any, default_namespace: Any = None, namespaces: Any = None
    ) -> bool:
        """所有按键绑定、点击动作都经过这里：顺手记一笔，便于复盘“按了什么之后出的问题”。"""
        name = action if isinstance(action, str) else str(action)
        base = name.split("(", 1)[0].rsplit(".", 1)[-1]
        level = logging.INFO if base in self._LOGGED_ACTIONS else logging.DEBUG
        if _log.isEnabledFor(level):
            target = type(default_namespace).__name__ if default_namespace is not None else "app"
            _log.log(
                level,
                "动作 %s 目标=%s 焦点=%s 会话=%s",
                name,
                target,
                self._focus_label(),
                self._session.id,
            )
        return await super().run_action(action, default_namespace, namespaces)

    def _focus_label(self) -> str:
        """焦点位置的可读描述：组件类型 + 最近一个带 id 的祖先（如 OptionList@files）。"""
        focused = self.focused
        if focused is None:
            return "无"
        if focused.id:
            return focused.id
        node = focused.parent
        while node is not None and not getattr(node, "id", None):
            node = node.parent
        owner = getattr(node, "id", None)
        return f"{type(focused).__name__}@{owner}" if owner else type(focused).__name__

    def _handle_exception(self, error: Exception) -> None:
        """界面层未捕获的异常（Textual 会因此退出）：先完整记进日志。"""
        _log.critical("界面未捕获的异常，程序即将退出", exc_info=error)
        super()._handle_exception(error)

    @property
    def _session(self) -> Session:
        """当前显示的会话（后台会话各有自己的 SessionView）。"""
        return self._view.session

    @property
    def _renderer(self) -> TuiRenderer:
        return self._view.renderer

    @property
    def _busy(self) -> bool:
        """当前显示的会话是否有回合在跑（其他会话在后台跑不影响当前会话）。"""
        return self._view.running

    @property
    def any_task_running(self) -> bool:
        return any(view.running for view in self._views.values())

    def _new_view(self, session: Session, root: Path, *, resumed: bool) -> SessionView:
        view = SessionView(session, root, TuiRenderer(self, session), resumed=resumed)
        self._load_inbox_into_view(view)
        self._views[session.id] = view
        return view

    def _session_lease_held(self, session: Session) -> bool:
        """当前会话是否正被其他进程持租约（本进程回合内的锁同样视为占用）。"""
        if session.remote is not None:
            return False
        store = session.store if session.store is not None else self._store
        return store.is_lease_held(session.id)

    def _load_inbox_into_view(self, view: SessionView) -> None:
        """打开会话时恢复收件箱：闭合断回合占位、降级残留项为待确认恢复条，绝不自动执行。"""
        session = view.session
        recovered: list[Any] = []
        if session.remote is None and session.depth == 0:
            # 与 Web 一致：用同一把租约覆盖同步、恢复与队列降级；被占用时完全不改。
            with (
                contextlib.suppress(SessionBusyError),
                self._store.acquire_lease(session, activity="恢复收件箱"),
            ):
                session.sync_external()
                report = recover_interrupted_session(session, persist=True, check_lease=False)
                recovered = self._inbox.recover_to_staged(
                    session.id, interrupted_claim=report.interrupted_claim
                )
        items = self._inbox.list_items(session.id, states=[InboxState.STAGED])
        if items:
            view.staged = [
                StagedMessage(
                    id=item.id,
                    text=item.text,
                    attachments=item.attachments,
                    origin=item.origin,
                    note=item.note,
                    request_id=item.request_id,
                )
                for item in items
            ]
            view.staged_seq = max(view.staged_seq, max_staged_seq(view.staged))
        if recovered:
            view.recovered_notice = (
                f"检测到上次回合中断/未完成遗留的 {len(recovered)} 条消息，"
                "已放入暂存区并标记为已中断恢复，请手动确认发送或丢弃。"
            )

    def _persist_staged(self, view: SessionView) -> None:
        self._inbox.save_staged(view.session.id, view.staged)

    def _enqueue(self, view: SessionView, item: str | QueuedInput) -> str:
        """把一条输入追加到内存队列并同步写入持久化收件箱。"""
        text = item.text if isinstance(item, QueuedInput) else item
        attachments = item.attachments if isinstance(item, QueuedInput) else ()
        inbox_item = self._inbox.enqueue(view.session.id, text=text, attachments=attachments)
        view.queue.append(item)
        view.queued_item_ids.append(inbox_item.id)
        return inbox_item.id

    def _prepend_queue(self, view: SessionView, texts: Sequence[str]) -> None:
        """把插话按原顺序放回队列头部，并同步写入持久化收件箱。"""
        for text in reversed(list(texts)):
            inbox_item = self._inbox.enqueue(view.session.id, text=text)
            view.queue.appendleft(text)
            view.queued_item_ids.appendleft(inbox_item.id)

    def _pop_queue(self, view: SessionView) -> tuple[str | QueuedInput, str]:
        """弹出队首输入并标记对应持久化条目为 claimed。"""
        if not view.queue:
            return "", ""
        item = view.queue.popleft()
        item_id = view.queued_item_ids.popleft() if view.queued_item_ids else ""
        if item_id:
            self._inbox.claim_item(view.session.id, item_id)
        return item, item_id

    def _clear_queue(self, view: SessionView) -> None:
        """清空队列并删除对应未消费的持久化排队条目。"""
        for item_id in view.queued_item_ids:
            self._inbox.remove(view.session.id, item_id)
        view.queue.clear()
        view.queued_item_ids.clear()

    @staticmethod
    def _first_auto_staged_index(view: SessionView) -> int | None:
        """仅自动发送用户暂存的条目；恢复条必须由用户手动确认。"""
        for index, item in enumerate(view.staged):
            if item.origin != "recovered":
                return index
        return None

    def _attach_scroll(self, view: SessionView) -> VerticalScroll:
        """给会话创建自己的对话区（由调用方挂到 #transcript 里）。"""
        scroll = TranscriptScroll(classes="session-transcript")
        view.scroll = scroll
        view.renderer.scroll = scroll
        return scroll

    # ---- 生命周期 ---------------------------------------------------------

    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield Static(Text(" Alt+", style="dim"), id="topbar-lead")
            # 文字由 _refresh_key_labels 填：键位可改，写在一处
            for name in ("sessions", "chat", "files", "git", "agents"):
                yield Static("", id=f"{name}-toggle", classes="panel-toggle")
            yield Static("", id="settings", classes="panel-toggle")
            yield Static("", id="terminal-toggle", classes="panel-toggle")
            yield Static("", id="topbar-gap")
            yield Static("", id="metrics-toggle", classes="topbar-action")
            right_toggle = Static(" ◨ 右栏 ", id="right-toggle", classes="topbar-action")
            right_toggle.tooltip = "展开或收起右侧工具栏"
            yield right_toggle
            yield Static("", id="help-button", classes="topbar-action")
            theme_button = Static(" ◐ ", id="theme-button", classes="topbar-action")
            theme_button.tooltip = "选择配色"
            yield theme_button
        with Horizontal(id="main"):
            with Vertical(id="session-pane"):
                with Horizontal(id="session-new-row"):
                    yield Static(
                        key_button("n", "新建会话"), id="new-session", classes="session-button"
                    )
                yield SessionList(id="sessions")
                # 底部次要操作：快捷字母在会话列表获得焦点时直接可用
                with Vertical(id="session-controls"):
                    with Horizontal(classes="session-row"):
                        yield Static(key_button("r", "改名"), id="rename", classes="session-button")
                        yield Static("", id="archive-action", classes="session-button")
                    with Horizontal(classes="session-row"):
                        yield Static("", id="archive-view", classes="session-button")
                        yield Static("", id="session-sort", classes="session-button")
                    with Horizontal(id="workspace-move-row", classes="session-row"):
                        up_btn = Static(
                            key_button("K", "上移"), id="workspace-up", classes="session-button"
                        )
                        up_btn.tooltip = "上移当前项目（K / Shift+↑）"
                        yield up_btn
                        down_btn = Static(
                            key_button("J", "下移"), id="workspace-down", classes="session-button"
                        )
                        down_btn.tooltip = "下移当前项目（J / Shift+↓）"
                        yield down_btn
            yield ResizeHandle("#session-pane", side="left", id="handle-left")
            with Vertical(id="center"):
                with Vertical(id="chat"):
                    # 会话状态卡固定在对话区顶部，不随对话滚动；切换会话时就地刷新
                    yield WelcomeBanner(
                        settings=self._settings,
                        session=self._session,
                        cwd=self._root,
                        sandbox_text=sandbox_backend_text(self._provider),
                        resumed=self._resumed,
                    )
                    with Vertical(id="transcript"):  # 每个会话一个对话区，只显示当前会话的
                        yield self._attach_scroll(self._view)
                    yield JumpToLatest()
                    yield SlashMenu()
                    yield SuggestionBar()
                    yield GoalBar()
                    yield ActivityBar()
                    yield StagedBar()
                    yield AttachmentBar()
                    with Horizontal(id="composer"):
                        yield Static(Text("❯ ", style="bold #e5a93c"), id="prompt-prefix")
                        yield PromptInput(
                            settings=self._settings,
                            on_completion_state=self._on_prompt_completion_state,
                            context_provider=self._completion_context,
                            placeholder="输入问题，或输入 / 查看命令…（Ctrl+J 或行尾 \\ 换行）",
                            id="prompt",
                        )
                yield TerminalPanel(self._root)
            yield ResizeHandle("#right", side="right", id="handle-right")
            with Vertical(id="right"):
                with Horizontal(id="right-header"):
                    for name, label in (
                        ("files", "目录"),
                        ("git", "Git"),
                        ("agents", "子代理"),
                        ("metrics", "统计"),
                    ):
                        yield Static(label, id=f"rtab-{name}", classes="right-tab")
                    yield Static("", id="right-header-gap")
                    collapse = Static("✕", id="right-collapse")
                    collapse.tooltip = "收起右侧栏"
                    yield collapse
                yield Explorer(self._root)
                yield Explorer(self._root, git=True)
                yield SubagentPanel(id="agents")
                yield MetricsPanel(id="metrics")
        yield Static("", id="status")
        yield Static("", id="hint")
        # 每个面板右上角的 ✕：浮在最上层，按面板位置定位（见 _place_close_buttons）
        for name in _CLOSABLE_PANELS:
            yield PanelCloseButton(name)

    async def on_mount(self) -> None:
        install_asyncio_handler(asyncio.get_running_loop(), echo=False)
        _log.info(
            "TUI 启动 session=%s root=%s resumed=%s 终端=%sx%s 自定义键位=%s",
            self._session.id,
            self._root,
            self._resumed,
            self.size.width,
            self.size.height,
            {k: v for k, v in self._keys.items() if v != DEFAULT_KEYS[k]} or "无",
        )
        self._refresh_key_labels()
        self.theme_changed_signal.subscribe(self, self._theme_changed)
        self._renderer.start()
        self.set_interval(_ACTIVITY_TICK_SECONDS, self.refresh_activity)
        self.set_interval(_CLOSE_BUTTON_TICK_SECONDS, self._place_close_buttons)
        self.set_interval(_EXTERNAL_CHECK_SECONDS, self._check_external)
        self.refresh_status()
        # 首帧画出来之后再在后台导入 openai SDK（约 0.45 s）：不拖慢启动，第一次请求也不用等
        self.call_after_refresh(
            lambda: threading.Thread(target=preload_sdk, name="preload-sdk", daemon=True).start()
        )
        self.call_after_refresh(self._prefetch_models)
        print_permission_warning(
            self._session.permission,
            self._renderer,
            self._provider,
            show_backend=False,
            auto_review_enabled=self._settings.auto_review.enabled,
        )
        await self._renderer.idle()
        if self._resumed:
            await self._replay()
        else:
            await self._mount_system_prompt()
        if self._view.recovered_notice:
            self._view.renderer.warning(self._view.recovered_notice)
            self._view.recovered_notice = ""
        self._prompt = self.query_one(PromptInput)
        self._panels = {
            "sessions": self.query_one("#session-pane"),
            "chat": self.query_one("#chat"),
            "files": self.query_one("#files"),
            "git": self.query_one("#git"),
            "agents": self.query_one("#agents"),
            "metrics": self.query_one("#metrics"),
            "terminal": self.query_one("#terminal"),
        }
        self._panel_widths = {
            name: width
            for name, width in self._state.widths.items()
            if name in ("session-pane", "right") and isinstance(width, int)
        }
        for name in ("files", "git"):
            panel = self._panels[name]
            assert isinstance(panel, Explorer)
            try:
                folder = (panel.root / self._state.folders.get(name, ".")).resolve()
                if folder.is_relative_to(panel.root) and folder.is_dir():
                    panel.folder = folder
            except (OSError, ValueError, RuntimeError):
                pass
            panel.staged = panel.git and self._state.staged
        chat = self._panels["chat"]
        chat.display = self._state.chat_visible
        self.query_one("#chat-toggle").set_class(chat.display, "active")
        for name in ("sessions", "files", "git", "agents", "metrics", "terminal"):
            panel = self._panels[name]
            visible = name in self._state.panels
            panel.display = visible
            self.query_one(f"#{name}-toggle").set_class(visible, "active")
            if visible:
                if isinstance(panel, Explorer):
                    panel.action_reload()
                elif isinstance(panel, MetricsPanel):
                    self._refresh_metrics_panel(panel)
                elif name == "sessions":
                    self.refresh_sessions()
        self._sync_layout()
        self._update_session_controls()
        self._prompt.value = self._drafts.get(self._session.id, "")
        self._prompt.cursor_position = len(self._prompt.value)
        self._set_idle_hint()
        if chat.display:
            self._prompt.focus()
        else:
            self._focus_fallback()

    async def on_unmount(self) -> None:
        running = [view.session.id for view in self._views.values() if view.running]
        _log.info("TUI 退出 session=%s 仍在运行的会话=%s", self._session.id, running or "无")
        for view in list(self._views.values()):
            if view.running:
                view.session.request_cancel("shutdown", "shutdown")
            await view.renderer.aclose()
        runtimes = self._cached_extensions()
        self._extensions_by_root.clear()
        for runtime in runtimes:
            await runtime.aclose()
        self._inbox.close()
        for panel in self.query(TerminalPanel):
            await panel.aclose()
        if not self._panels:
            self._panels = {
                "sessions": self.query_one("#session-pane"),
                "chat": self.query_one("#chat"),
                "files": self.query_one("#files"),
                "git": self.query_one("#git"),
                "agents": self.query_one("#agents"),
                "metrics": self.query_one("#metrics"),
                "terminal": self.query_one("#terminal"),
            }
            self._prompt = self.query_one(PromptInput)
        self._save_workspace_state(keep_visibility=True)

    def _sync_layout(self) -> None:
        if not self._panels:
            return
        session = self._panels["sessions"]
        chat = self._panels["chat"]
        terminal = self._panels["terminal"]
        center = self.query_one("#center")
        center.display = bool(chat.display or terminal.display)
        # 对话隐藏时终端占满中间一栏
        terminal.styles.height = "40%" if chat.display else "1fr"
        right = self.query_one("#right")
        right_open = any(
            self._panels[name].display for name in ("files", "git", "agents", "metrics")
        )
        right.display = right_open
        with contextlib.suppress(NoMatches):
            self.query_one("#right-toggle").set_class(right_open, "active")
            for name in ("files", "git", "agents", "metrics"):
                self.query_one(f"#rtab-{name}").set_class(self._panels[name].display, "active")
        session.styles.width = self._panel_widths.get("session-pane", "21%")
        if center.display:
            right.styles.width = self._panel_widths.get("right", "31%")
        elif right.display:
            right.styles.width = "1fr"
        elif session.display:
            session.styles.width = "1fr"
        left = self.query_one("#handle-left", ResizeHandle)
        right_handle = self.query_one("#handle-right", ResizeHandle)
        left.display = bool(session.display and (center.display or right.display))
        right_handle.display = bool(center.display and right.display)

    def _focus_fallback(self) -> None:
        if not self._panels:
            return
        if self._panels["chat"].display:
            self._prompt.focus()
            return
        for name in ("terminal", "sessions", "files", "git", "agents", "metrics"):
            panel = self._panels[name]
            if not panel.display:
                continue
            if isinstance(panel, TerminalPanel):
                panel.view.focus()
                return
            if isinstance(panel, Explorer):
                panel.options.focus()
            elif isinstance(panel, (SubagentPanel, MetricsPanel)):
                panel.focus()
            else:
                self.query_one("#sessions").focus()
            return
        self.screen.set_focus(None)

    # ---- 布局与状态刷新 ---------------------------------------------------

    async def mount_message(
        self, widget: Widget, *, scroll: VerticalScroll | None = None, force: bool = False
    ) -> None:
        """把一条消息挂到对话区（默认当前会话的）并滚到底部；用户往上翻看时不打断，只提示有新内容。"""
        target = scroll or self._view.scroll
        if target is None:
            return
        await target.mount(widget)
        if self._transcript_expanded and isinstance(widget, (SystemLine, ToolResultBlock)):
            widget.set_transcript_expanded(True)
        if not force and target is self._view.scroll and not _following(target):
            bar = self.query_one(JumpToLatest)
            bar.show(visible=True, unseen=bar.unseen + 1)
        self.scroll_to_end(target, force=force)

    def scroll_to_end(self, scroll: VerticalScroll | None = None, *, force: bool = False) -> None:
        """滚到对话区底部；用户正往上翻看时不动（force 除外：自己提问、切换会话、点“回到最新”）。"""
        target = scroll or self._view.scroll
        if target is None or target is not self._view.scroll:
            return  # 后台会话的对话区不可见，切回来时再滚到底
        if not force and not _following(target):
            return
        if isinstance(target, TranscriptScroll):
            target.following = True
        with contextlib.suppress(NoMatches):  # 退出时定时器可能还在同步外部改动，界面已拆掉
            self.query_one(JumpToLatest).show(visible=False, unseen=0)

        def follow_after_refresh() -> None:
            # Textual's scroll_end defaults to another deferred refresh. A
            # queued callback from before the user scrolled up must not drag
            # them back; resolve the current layout and intent in one callback.
            if target is self._view.scroll and _following(target):
                target.scroll_end(animate=False, immediate=True)

        self.call_after_refresh(follow_after_refresh)

    def action_jump_to_latest(self) -> None:
        self.scroll_to_end(force=True)

    def on_jump_to_latest_pressed(self, message: JumpToLatest.Pressed) -> None:
        del message
        self.scroll_to_end(force=True)

    def on_transcript_scroll_follow_changed(self, message: TranscriptScroll.FollowChanged) -> None:
        if message.scroll is not self._view.scroll or message.following != message.scroll.following:
            return
        bar = self.query_one(JumpToLatest)
        if message.following:
            bar.show(visible=False, unseen=0)
        else:
            bar.show(visible=True)

    def refresh_status(self) -> None:
        """刷新底部状态栏与常驻目标条：版本、标题、模型、权限、用量、目录与沙箱。"""
        session = self._session
        title = session.title or "新会话"
        model = session.model or self._settings.model
        # 权限档位在下面的提示行（带切换键），这里不重复；窄屏从末尾截断，重要的放前面
        status = Text(no_wrap=True, overflow="ellipsis")
        status.append(title, style="bold")
        status.append("  ")
        effort = effective_effort(self._settings, session)
        status.append(
            model_with_effort(model_display(self._settings, model), effort), style="#6cb6ff"
        )
        remote = workspace_for(self._root)
        if remote is not None:
            status.append(f"  ⇄ {remote.target.destination}", style="bold #6cb6ff")
        metrics_parts = [f"{format_count(session.usage.total_tokens)} tokens"]
        if session.usage.cache_hit_rate is not None and session.usage.cached_tokens > 0:
            metrics_parts.append(f"缓存 {session.usage.cache_hit_rate:.0%}")
        latest_rate = next(
            (
                sample.tok_per_s
                for sample in reversed(session.usage_history)
                if sample.tok_per_s is not None
            ),
            None,
        )
        if latest_rate is not None:
            from xsgent.status import format_rate

            metrics_parts.append(format_rate(latest_rate))
        status.append(
            f"  {shorten_path(self._root, max_chars=24)}"
            f" · {' · '.join(metrics_parts)}"
            f" · 沙箱 {sandbox_backend_text(self._provider)} · xSgent v{__version__}",
            style="dim",
        )
        background = sum(
            1 for view in self._views.values() if view.running and view is not self._view
        )
        if background:
            running = Text(f"⟳ 后台任务 {background}  ", style="bold #e5a93c")
            running.no_wrap, running.overflow = True, "ellipsis"
            status = running.append_text(status)
        with contextlib.suppress(NoMatches):
            self.query_one("#status", Static).update(status)
        with contextlib.suppress(NoMatches):
            self.query_one(WelcomeBanner).refresh_banner(
                settings=self._settings,
                session=session,
                cwd=self._root,
                sandbox_text=sandbox_backend_text(self._provider),
                resumed=self._resumed,
            )
        with contextlib.suppress(NoMatches):
            self.query_one(GoalBar).refresh_goal(session, max_rounds=self._settings.goal_max_rounds)
        with contextlib.suppress(NoMatches):
            metrics = self.query_one(MetricsPanel)
            if metrics.display:
                self._refresh_metrics_panel(metrics)
        self._refresh_attachment_bar()

    def _refresh_metrics_panel(self, panel: MetricsPanel, *, live_tok_per_s: float = 0.0) -> None:
        from xsgent import model_catalog
        from xsgent.config import find_model_price

        model_name = self._session.model or self._settings.model
        budget, _ = model_catalog.effective_context_budget(self._settings, model_name)
        panel.show_session(
            self._session,
            max_context_tokens=budget,
            price=find_model_price(self._settings, model_name),
            live_tok_per_s=live_tok_per_s,
        )

    def refresh_activity(self) -> None:
        """10Hz 与阶段切换时刷新输入区上方的实时活动状态行。"""
        now = time.monotonic()
        with contextlib.suppress(NoMatches):
            agents = self.query_one(SubagentPanel)
            if agents.display:
                agents.show_session(self._session)
        snapshot = self._renderer.status_snapshot(now)
        with contextlib.suppress(NoMatches):
            metrics = self.query_one(MetricsPanel)
            if metrics.display:
                self._refresh_metrics_panel(metrics, live_tok_per_s=snapshot.live_tok_per_s)
        frame = int(now * 10)
        if self._view.approvals or self._view.asks:
            self._pump_interactions()  # 当前会话有挂起审批/提问：别的弹窗一关就接着弹
        with contextlib.suppress(NoMatches):
            self.query_one(ActivityBar).refresh_snapshot(
                snapshot,
                frame=frame,
                animate=status_animation_enabled(self._settings),
                unicode=terminal_supports_unicode(),
            )

    def _completion_context(self) -> CompletionContext:
        """当前会话的补全上下文：Tab 补全与斜杠菜单共用（主题名、检查点、工作区文件等）。"""
        view = self._view
        return CompletionContext(
            settings=self._settings,
            session=view.session,
            store=self._store,
            root=view.root,
            extensions=self.extensions_for_view(view),
            themes=tuple(theme.name for theme in THEMES),
        )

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
            context=self._completion_context(),
        )

    def _on_prompt_completion_state(self, active_value: str | None) -> None:
        self._refresh_slash_menu(active_value)
        self._refresh_suggestions(active_value)

    # ---- 下一问建议 -------------------------------------------------------

    def _refresh_suggestions(self, active_value: str | None = None) -> None:
        """按当前会话的建议刷新输入区上方的建议条与输入框的 Tab 候选。"""
        try:
            prompt = self.query_one("#prompt", PromptInput)
            bar = self.query_one(SuggestionBar)
        except NoMatches:
            return
        view = self._view
        prompt.suggestions = list(view.suggestions)
        if view.suggest_worker is not None:
            bar.show_pending()
        else:
            active = active_value if active_value is not None else prompt.active_completion
            bar.set_suggestions(view.suggestions, active=active)

    def _clear_suggestions(self, view: SessionView) -> None:
        view.suggest_gen += 1
        if view.suggest_worker is not None:
            view.suggest_worker.cancel()
            view.suggest_worker = None
        view.suggestions = []
        if view is self._view:
            self._refresh_suggestions()

    def _start_suggestions(self, view: SessionView) -> None:
        """回答结束后在后台再请求一次模型，生成 3-5 条下一问建议。"""
        self._clear_suggestions(view)
        settings = self._settings
        if (
            view is not self._view
            or view.running
            or not suggest.suggestions_enabled(settings, view.session)
        ):
            return
        gen = view.suggest_gen

        async def run() -> None:
            items: list[str] = []
            try:
                if view.suggest_gen != gen or not suggest.suggestions_enabled(
                    self._settings, view.session
                ):
                    return
                from xsgent.agent.privacy_context import bind_session_privacy_async
                from xsgent.app.privacy import privacy_policy_for_session_async

                policy = await privacy_policy_for_session_async(settings, view.session)
                if (
                    view.suggest_gen != gen
                    or view.running
                    or not suggest.suggestions_enabled(self._settings, view.session)
                ):
                    return
                async with bind_session_privacy_async(view.session, policy, call_site="suggest"):
                    items = await suggest.suggest_followups(settings, view.session)
            except Exception:  # 建议只是锦上添花：失败不打扰用户
                _log.exception("生成下一问建议失败 session=%s", view.session.id)
            finally:
                if view.suggest_gen == gen:
                    view.suggest_worker = None
            if (
                view.suggest_gen != gen
                or view.running
                or view is not self._view
                or not suggest.suggestions_enabled(self._settings, view.session)
            ):
                return  # 生成期间取消或切换：建议已过时
            view.suggestions = items
            _log.info("下一问建议 session=%s %d 条", view.session.id, len(items))
            if view is self._view:
                self._refresh_suggestions()
                self.refresh_status()

        view.suggest_worker = self.run_worker(
            run(),
            name=f"suggest:{view.session.id}",
            group=f"suggest:{view.session.id}",
            exclusive=True,
            exit_on_error=False,
        )
        if view is self._view:
            self._refresh_suggestions()

    def on_suggestion_bar_picked(self, event: SuggestionBar.Picked) -> None:
        with contextlib.suppress(NoMatches):
            prompt = self.query_one("#prompt", PromptInput)
            prompt._reset_completion()
            prompt.value = event.text
            prompt.cursor_position = len(event.text)
            prompt.focus()

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if event.text_area.id != "prompt":
            return
        prompt = cast(PromptInput, event.text_area)
        if prompt.active_completion is not None and prompt.text != prompt.active_completion:
            prompt._reset_completion()
            return
        self._refresh_slash_menu(prompt.active_completion)

    def _set_prompt_prefix(self, *, busy: bool) -> None:
        glyph = Text("… ", style="dim") if busy else Text("❯ ", style="bold #e5a93c")
        with contextlib.suppress(NoMatches):
            self.query_one("#prompt-prefix", Static).update(glyph)

    def _set_hint(self, content: Text | str) -> None:
        renderable = content if isinstance(content, Text) else Text(content, style="dim")
        with contextlib.suppress(NoMatches):
            self.query_one("#hint", Static).update(renderable)

    def _set_idle_hint(self) -> None:
        """底部常驻提示行：效仿 Claude Code 在左下角突出当前权限档位与快捷提示。"""
        perm_glyph, perm_style = permission_badge(self._session.permission)
        hint = Text(no_wrap=True, overflow="ellipsis")
        if self.screen.maximized is not None:  # 放最前面：提示行过长时从末尾截断
            hint.append(f"已最大化 · {self.key_label('maximize')} 还原  ", style="bold #e5a93c")
        hint.append(
            f"{perm_glyph} {self._session.permission.describe()}",
            style=perm_style,
        )
        hint.append(f" ({self.key_label('permission')}) ", style="dim")
        hint.append(
            f"· Esc f 跳转 · /model 切换模型 · /help 命令 · {self.key_label('help')} 快捷键"
            " · Ctrl+C 中断/连按退出",
            style="dim",
        )
        self._set_hint(hint)

    def action_focus_prompt(self) -> None:
        if not isinstance(self.screen, ModalScreen) and self.query_one("#chat").display:
            self.query_one(PromptInput).focus()

    def on_prompt_input_left(self) -> None:
        """输入框里按 Esc：先收起命令菜单；没有菜单时离开输入框，之后可以按 f / i。"""
        menu = self.query_one(SlashMenu)
        if menu.display:
            menu.hide()
            return
        self._armed_panel = None  # 接着按对话的定位键是回到输入框，不是关掉面板
        if self._view.scroll is not None:
            self._view.scroll.focus(scroll_visible=False)

    async def on_event(self, event: events.Event) -> None:
        """Esc 之后紧接着的 f 总是贴标签，不管 Esc 把焦点送到了哪里、按得多快。"""
        if isinstance(event, events.Key) and not event.is_forwarded:
            after_escape, self._after_escape = self._after_escape, event.key == "escape"
            if self._wants_hints(event.key, after_escape):
                self.action_hints()
                return
        await super().on_event(event)

    def _wants_hints(self, key: str, after_escape: bool) -> bool:
        focused = self.focused
        if isinstance(self.screen, ModalScreen) or isinstance(focused, TerminalView):
            return False
        if key == "f":
            return after_escape
        # Esc 与 f 连得太快（以及 Alt+F）会被解析成 Ctrl+→；它在没有后文可跳时本来就什么都不做
        if key != "ctrl+right":
            return False
        if isinstance(focused, TextArea):
            return focused.cursor_location == focused.document.end
        return not isinstance(focused, Input)

    def action_hints(self) -> None:
        """给看得见的按钮和列表项贴字母（同 Vimium 的 f）。"""
        if isinstance(self.screen, ModalScreen):
            return
        targets = self._hint_targets()
        _log.info("字母标签 %d 个 焦点=%s", len(targets), self._focus_label())

        def chosen(index: int | None) -> None:
            if index is not None:
                targets[index].activate()

        self.push_screen(HintScreen(targets), chosen)

    def _hint_targets(self) -> list[HintTarget]:
        screen = self.screen
        targets: list[HintTarget] = []

        def letter(action_id: str) -> str | None:
            label = short_label(self._keys[action_id]).lower()
            return label if len(label) == 1 else None

        def jump(view: str) -> Callable[[], None]:
            def go() -> None:
                self._armed_panel = None  # 标签只负责跳过去，不会把已打开的面板关掉
                self.action_explore(view)

            return go

        def click(widget: Widget, y: int = 0) -> Callable[[], None]:
            def go() -> None:
                if widget.is_attached:
                    event = events.Click(widget, 0, y, 0, 0, 1, False, False, False)
                    widget.post_message(event)

            return go

        def pick(options: OptionList, index: int) -> Callable[[], None]:
            def go() -> None:
                if options.is_attached and index < options.option_count:
                    options.focus()
                    options.highlighted = index
                    options.action_select()

            return go

        for widget in screen.query("*"):
            if not widget.is_on_screen or widget.disabled:
                continue
            area = screen.find_widget(widget).visible_region.intersection(screen.region)
            if not area:  # 滚出去了
                continue
            name = widget.id or ""
            text_at = Offset(area.x + 1, area.y)  # 按钮文字前有一格空白：标签盖在按键字母上
            if widget.has_class("panel-toggle") and name != "settings":
                view = name.removesuffix("-toggle")
                targets.append(HintTarget(text_at, jump(view), letter(f"panel.{view}")))
            elif widget.has_class("panel-toggle") or widget.has_class("topbar-action"):
                if name == "metrics-toggle":
                    targets.append(HintTarget(text_at, jump("metrics"), letter("panel.metrics")))
                elif name == "right-toggle":
                    targets.append(HintTarget(text_at, click(widget)))
                else:
                    action = {"settings": "settings", "help-button": "help"}.get(name, "theme")
                    targets.append(HintTarget(text_at, click(widget), letter(action)))
            elif isinstance(widget, OptionList):
                seen: set[int] = set()
                for y in range(area.y, area.bottom):
                    index = screen.get_style_at(area.x + 1, y).meta.get("option")
                    if index is None or index in seen:
                        continue
                    seen.add(index)
                    if not widget.get_option_at_index(index).disabled:
                        targets.append(HintTarget(Offset(area.x, y), pick(widget, index)))
            elif isinstance(widget, SuggestionBar):
                rows = range(min(area.height, len(widget.suggestions)))
                targets.extend(
                    HintTarget(Offset(area.x, area.y + y), click(widget, y)) for y in rows
                )
            elif isinstance(
                widget, (PanelCloseButton, ToolResultBlock, SubagentRow, JumpToLatest)
            ) or (widget.has_class("session-button") or widget.has_class("transfer-button")):
                targets.append(HintTarget(area.offset, click(widget)))
        return targets

    def action_settings(self) -> None:
        if isinstance(self.screen, SettingsScreen):
            self.screen.dismiss()
        elif not isinstance(self.screen, ModalScreen):
            # 运行中的回合用的是开始时的配置快照，改设置只影响之后的请求，所以不必拦
            try:
                screen = SettingsScreen(
                    self._base_settings,
                    self._settings,
                    self._session.model,
                    self._keys,
                    title=self.key_label("settings"),
                    root=self._root,
                )
            except (ValueError, OSError) as exc:
                self.notify(str(exc), severity="error")
                return
            self.push_screen(screen, self._apply_settings)

    def _prefetch_models(self) -> None:
        """后台刷新 /models 缓存（超过 10 分钟才真正请求），供 /model 补全使用。"""
        from xsgent.model_catalog import refresh_in_background

        async def refresh() -> None:
            await refresh_in_background(self._settings)
            self._refresh_slash_menu()

        self.run_worker(refresh(), group="models", exclusive=True, exit_on_error=False)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        # 设置页正在录制快捷键：暂停全局快捷键，让按下的键交给录制按钮
        if getattr(self.screen, "capturing_key", False):
            return False
        if isinstance(self.focused, TerminalView):
            # 终端里 Ctrl+C、Shift+Tab 等都归终端里的程序，只留定位面板的键（works_in_terminal）
            if action in {"interrupt", "quit_app", "command_palette"}:
                return False
            item_id = self._key_action_id(action, parameters)
            if item_id is not None and not works_in_terminal(item_id, self._keys[item_id]):
                return False
        return super().check_action(action, parameters)

    @staticmethod
    def _key_action_id(action: str, parameters: tuple[object, ...]) -> str | None:
        """由动作与参数反查可改键动作的 id。"""
        text = f"{action}({', '.join(map(repr, parameters))})" if parameters else action
        return next((item.id for item in KEY_ACTIONS if item.action == text), None)

    def _apply_settings(self, result: SettingsResult | None) -> None:
        if result is not None:
            settings = result.settings
            _log.info(
                "设置已保存 model=%s judge=%s proxy=%s",
                settings.model,
                settings.judge_model or "-",
                "有" if settings.proxy else "无",
            )
            if result.keys != self._keys:
                changed = {k: v for k, v in result.keys.items() if self._keys.get(k) != v}
                _log.info("快捷键已修改：%s", changed)
                self.apply_keymap(result.keys)
            if (settings.base_url, settings.api, settings.providers) != (
                self._settings.base_url,
                self._settings.api,
                self._settings.providers,
            ):
                self._settings = settings
                self._prefetch_models()  # 换了地址、接口形式或来源：模型列表也要换
            names = (settings.user_name, settings.agent_name)
            if names != (self._settings.user_name, self._settings.agent_name):
                # 全局名称改了：当前会话也跟着改，欢迎卡片与消息前缀随之刷新
                session = self._session
                session.set_names(user_name=names[0], agent_name=names[1])
                self._view.renderer.set_names(user_name=names[0], agent_name=names[1])
            for view in self._views.values():
                if not suggest.suggestions_enabled(settings, view.session):
                    self._clear_suggestions(view)
            self._settings = settings
            self._refresh_extensions()
            self.query_one(PromptInput)._settings = settings
            self.refresh_status()
            self.refresh_activity()
            self._refresh_slash_menu()
            self.notify("设置已保存，下次请求生效")

    def on_key(self, event: events.Key) -> None:
        if self.focused is None or self.focused.id != "sessions":
            return
        if event.key == "r":
            event.stop()
            self.rename_session()
        elif event.key == "a":
            event.stop()
            self.archive_session()
        elif event.key == "n":
            event.stop()
            self.run_worker(self.new_session(), exclusive=True, group="session-switch")
        elif event.key == "t":
            event.stop()
            self.toggle_archived_view()
        elif event.key == "o":
            event.stop()
            self.toggle_session_sort()
        elif event.key in ("left", "right"):
            cwd = self._highlighted_workspace()
            if cwd is not None:
                event.stop()
                self.set_workspace_collapsed(cwd, collapsed=event.key == "left")
        elif event.key in ("K", "J", "shift+up", "shift+down"):
            cwd = self._highlighted_workspace()
            if cwd is not None:
                event.stop()
                self.move_workspace(cwd, -1 if event.key in ("K", "shift+up") else 1)

    def _highlighted_workspace(self) -> str | None:
        """高亮行所属的工作区（标题行本身或其下的会话）；不按工作区分组时为 None。"""
        listing = self.query_one("#sessions", OptionList)
        index = listing.highlighted
        while index is not None and index >= 0:
            option_id = listing.get_option_at_index(index).id or ""
            if option_id.startswith(WORKSPACE_OPTION_PREFIX):
                return option_id.removeprefix(WORKSPACE_OPTION_PREFIX)
            index -= 1
        return None

    def set_workspace_collapsed(self, cwd: str, *, collapsed: bool) -> None:
        self._focus_workspace = cwd
        if collapsed:
            self._collapsed_workspaces.add(cwd)
        else:
            self._collapsed_workspaces.discard(cwd)
        try:
            save_collapsed_workspaces(self._collapsed_workspaces)
        except OSError as exc:
            _log.warning("保存工作区折叠状态失败：%s", exc)
        self.refresh_sessions()

    def move_workspace(self, cwd: str, delta: int) -> None:
        if self._session_sort != "workspace":
            return
        updated = move_workspace_order(self._workspace_order, self._visible_workspaces, cwd, delta)
        if updated is None:
            return
        self._workspace_order = updated
        self._focus_workspace = cwd
        try:
            save_workspace_order(updated)
        except OSError as exc:
            _log.warning("保存工作区顺序失败：%s", exc)
        self.refresh_sessions()

    @on(SessionList.WorkspaceToggled)
    def _workspace_toggled(self, event: SessionList.WorkspaceToggled) -> None:
        self.set_workspace_collapsed(event.cwd, collapsed=event.collapsed)

    def _loaded_session(self, session_id: str) -> Session:
        """取会话对象：已经打开过（可能正在后台运行）的用内存里那份，避免两份互相覆盖。"""
        view = self._views.get(session_id)
        return view.session if view is not None else self._store.load(session_id)

    def rename_session(self) -> None:
        listing = self.query_one("#sessions", OptionList)
        if listing.highlighted is None:
            return
        target = listing.get_option_at_index(listing.highlighted).id
        if not target or target.startswith(WORKSPACE_OPTION_PREFIX):
            return
        try:
            session = self._loaded_session(target)
        except SessionError as exc:
            self.notify(str(exc), severity="error")
            return
        old_title = session.title
        self.push_screen(RenameScreen(session), partial(self._renamed, session, old_title))

    def archive_session(self) -> None:
        listing = self.query_one("#sessions", OptionList)
        if listing.highlighted is None:
            return
        target = listing.get_option_at_index(listing.highlighted).id
        if not target or target.startswith(WORKSPACE_OPTION_PREFIX):
            return
        view = self._views.get(target)
        if view is not None and view.running:
            self.notify("会话正在运行，结束后再归档")
            return
        try:
            session = self._loaded_session(target)
            restored = session.archived
            session.set_archived(not session.archived)
        except (SessionError, OSError) as exc:
            self.notify(str(exc), severity="error")
            return
        _log.info("%s会话 %s", "恢复" if restored else "归档", session.id)
        self.notify("会话已恢复" if restored else "会话已归档")
        self.refresh_sessions()

    @on(events.Click, ".session-button")
    def _session_button_clicked(self, event: events.Click) -> None:
        event.stop()
        if event.widget is None:
            return
        button = event.widget.id
        if button == "new-session":
            self.run_worker(self.new_session(), exclusive=True, group="session-switch")
        elif button == "archive-view":
            self.toggle_archived_view()
        elif button == "session-sort":
            self.toggle_session_sort()
        elif button == "rename":
            self.rename_session()
        elif button == "archive-action":
            self.archive_session()
        elif button in ("workspace-up", "workspace-down"):
            cwd = self._highlighted_workspace()
            if cwd is not None:
                self.move_workspace(cwd, -1 if button == "workspace-up" else 1)

    def toggle_archived_view(self) -> None:
        self._show_archived = not self._show_archived
        self._update_session_controls()
        self.refresh_sessions()
        self._save_workspace_state()

    def toggle_session_sort(self) -> None:
        self._session_sort = "workspace" if self._session_sort == "time" else "time"
        self._update_session_controls()
        self.refresh_sessions()
        self._save_workspace_state()

    def _update_session_controls(self) -> None:
        with contextlib.suppress(NoMatches):
            pane = self.query_one("#session-pane")
            title = f"{self.key_label('panel.sessions')} 会话"
            pane.border_title = Text(f"{title} · 归档" if self._show_archived else title)
            archive_view = self.query_one("#archive-view", Static)
            archive_view.update(key_button("t", "看活动" if self._show_archived else "看归档"))
            archive_view.set_class(self._show_archived, "active")
            self.query_one("#session-sort", Static).update(
                key_button("o", "按时间" if self._session_sort == "time" else "按工作区")
            )
            self.query_one("#archive-action", Static).update(
                key_button("a", "恢复" if self._show_archived else "归档")
            )
            self.query_one("#workspace-move-row").display = self._session_sort == "workspace"

    def _renamed(self, session: Session, old_title: str | None, changed: bool | None) -> None:
        if changed:
            _log.info("会话改名 session=%s %r → %r", session.id, old_title, session.title)
            self.refresh_sessions()
            self.refresh_status()

    @on(events.Click, ".panel-toggle")
    def toggle_panel(self, event: events.Click) -> None:
        if event.widget and event.widget.id:
            view = event.widget.id.removesuffix("-toggle")
            if view == "settings":
                self.action_settings()
            elif view in ("sessions", "chat", "files", "git", "agents", "terminal"):
                self.action_explore(view)

    @on(events.Click, "#metrics-toggle")
    def metrics_clicked(self) -> None:
        self.action_explore("metrics")

    @on(events.Click, "#status")
    def status_clicked(self) -> None:
        self.action_explore("metrics")

    @on(events.Click, "#help-button")
    def help_clicked(self) -> None:
        self.action_show_help()

    @on(events.Click, "#right-toggle")
    def right_toggle_clicked(self) -> None:
        self.action_toggle_right()

    @on(events.Click, "#right-collapse")
    def right_collapse_clicked(self) -> None:
        if any(self._panels[name].display for name in ("files", "git", "agents", "metrics")):
            self._collapse_right()

    @on(events.Click, ".right-tab")
    def right_tab_clicked(self, event: events.Click) -> None:
        event.stop()
        if event.widget and event.widget.id:
            view = event.widget.id.removeprefix("rtab-")
            if view in ("files", "git", "agents", "metrics"):
                self._right_last = [view]
                self.action_explore(view)

    def _collapse_right(self) -> None:
        opened = [
            name for name in ("files", "git", "agents", "metrics") if self._panels[name].display
        ]
        if opened:
            self._right_last = opened
        for name in opened:
            self._panels[name].display = False
            self.query_one(f"#{name}-toggle").remove_class("active")
        self._armed_panel = None
        self._sync_layout()
        self._focus_fallback()
        self._save_workspace_state()
        self._place_close_buttons()

    def action_toggle_right(self) -> None:
        """一键展开或收起右侧工具栏，展开时恢复上次打开的面板。"""
        if isinstance(self.screen, ModalScreen) or not self._panels:
            return
        opened = [
            name for name in ("files", "git", "agents", "metrics") if self._panels[name].display
        ]
        if opened:
            self._collapse_right()
            return
        targets = [
            name for name in self._right_last if name in ("files", "git", "agents", "metrics")
        ]
        if not targets:
            targets = ["files"]
        for name in targets:
            self._panels[name].display = True
            self.query_one(f"#{name}-toggle").add_class("active")
        self._sync_layout()
        first = targets[0]
        self._armed_panel = first
        self._focus_panel(first, self._panels[first])
        self._save_workspace_state()
        self._place_close_buttons()

    @on(events.Click, "#theme-button")
    def theme_clicked(self) -> None:
        self.action_pick_theme()

    def on_click(self, event: events.Click) -> None:
        """点击面板任意位置时跳转到该面板并聚焦。"""
        if self._message_menu_click(event):
            return
        if (
            event.widget is None
            or isinstance(event.widget, ResizeHandle)
            or event.widget.has_class("session-button")
            or event.widget.has_class("transfer-button")
            or event.widget.has_class("panel-toggle")
            or event.widget.has_class("topbar-action")
            or event.widget.has_class("right-tab")
            or event.widget.id == "right-collapse"
        ):
            return
        view_names = {
            "session-pane": "sessions",
            "chat": "chat",
            "files": "files",
            "git": "git",
            "agents": "agents",
            "metrics": "metrics",
            "terminal": "terminal",
        }
        widget: Any = event.widget
        view: str | None = None
        while widget is not None:
            if widget.id in view_names:
                view = view_names[widget.id]
                break
            widget = widget.parent
        if view is None or not self._panels:
            return
        self._armed_panel = view
        self._focus_panel(view, self._panels[view], reload=False)

    # ---- 消息右键菜单：复制 / 引用 / 分支 ----------------------------------

    @staticmethod
    def _message_block(widget: Widget | None) -> UserMessage | AssistantMessage | None:
        """从被点中的控件往上找所属的消息块。"""
        while widget is not None and not isinstance(widget, (UserMessage, AssistantMessage)):
            parent = widget.parent
            widget = parent if isinstance(parent, Widget) else None
        return widget

    def _open_message_menu(self, target: UserMessage | AssistantMessage, at: Offset) -> None:
        if isinstance(self.screen, ModalScreen):
            return
        kind = "assistant" if isinstance(target, AssistantMessage) else "user"
        self.push_screen(MessageMenu(kind, at), partial(self._message_menu_chosen, target))

    def _message_menu_click(self, event: events.Click) -> bool:
        """消息块的操作菜单：右键；或者左键单击助手名称行（✦ 名称 ⋯）、双击任意消息。

        右键常被终端/SSH 客户端截走（粘贴或它自己的菜单），所以左键入口必须保留。
        注意：真实终端里冒泡到 App 的 MouseDown 不带 widget，这里统一用 Click 处理。
        """
        if event.button not in (1, 3):
            return False
        target = self._message_block(event.widget)
        if target is None:
            return False
        if event.button == 3:
            self._open_message_menu(target, event.screen_offset)
            return True
        on_header = event.widget is not None and event.widget.has_class("assistant-name")
        if not on_header and event.chain < 2:
            return False
        self._open_message_menu(target, event.screen_offset)
        return True

    def _message_menu_chosen(
        self, target: UserMessage | AssistantMessage, action: str | None
    ) -> None:
        text = target.text.strip()
        if action is None:
            return
        if action == "copy":
            self.notify(self._copy_text(text))
        elif action in ("quote", "paste"):
            prompt = self.query_one(PromptInput)
            flat = " ".join(text.split())
            insert = f"「{flat}」 " if action == "quote" else flat
            prompt.value = (prompt.value.rstrip() + " " + insert).lstrip()
            prompt.cursor_position = len(prompt.value)
            prompt.focus()
        elif action == "fork":
            self.run_worker(self._fork_from(target), exclusive=False)

    def _copy_text(self, text: str) -> str:
        """复制文本，返回给用户的提示。

        在 tmux 里写进 tmux 缓冲区而不发 OSC 52：tmux 会把 OSC 52 转发给外层终端，
        不认识它的 SSH 客户端会花屏/黑屏，而 tmux 只发增量，黑屏会一直留着。
        """
        tmux = shutil.which("tmux") if os.environ.get("TMUX") else None
        if tmux is not None:
            try:
                subprocess.run(
                    [tmux, "load-buffer", "-"],
                    input=text.encode("utf-8"),
                    capture_output=True,
                    timeout=2,
                    check=True,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                _log.warning("写入 tmux 缓冲区失败，改用 OSC 52：%s", exc)
            else:
                self._clipboard = text  # 应用内粘贴（Ctrl+V）也能拿到
                return "已复制到 tmux 缓冲区（Ctrl+b ] 粘贴）"
        self.copy_to_clipboard(text)
        return "已复制到剪贴板"

    @staticmethod
    def _message_index(session: Session, target: UserMessage | AssistantMessage) -> int | None:
        """消息块对应会话历史里的第几条；回放的按对象认，实时渲染的按原文认（从后往前）。"""
        messages = session.messages
        if target.message is not None:
            for index, message in enumerate(messages):
                if message is target.message:
                    return index
        role = "assistant" if isinstance(target, AssistantMessage) else "user"
        wanted = target.text.strip()
        for index in range(len(messages) - 1, -1, -1):
            data = cast(dict[str, Any], messages[index])
            if data.get("role") != role:
                continue
            content = data.get("content")
            if role == "user":
                plain, _ = extract_message_parts(content)
                if plain.strip() == wanted:
                    return index
            elif isinstance(content, str) and content.strip() == wanted:
                return index
        return None

    async def _fork_from(self, target: UserMessage | AssistantMessage) -> None:
        """从这条消息分出新会话并切过去：助手消息保留到它为止；用户消息保留到它之前，
        原问题填回输入框方便改了重问。原会话不受影响（在跑的继续在后台跑）。"""
        source = self._session
        index = self._message_index(source, target)
        if index is None:
            self.notify("这条回复还没写完或已不在历史里，稍后再分支", severity="warning")
            return
        is_user = isinstance(target, UserMessage)
        upto = index if is_user else fork_cut(source.messages, index)
        try:
            fork = fork_session(source, upto, cwd=self._root)
        except (SessionError, ValueError) as exc:
            self.notify(f"分支失败：{exc}", severity="error")
            return
        _log.info("会话分支 %s[:%d] → %s", source.id, upto, fork.id)
        self._drafts[fork.id] = target.text.strip() if is_user else ""
        self._show_archived = False
        self._update_session_controls()
        await self._activate_session(fork, resumed=True)
        self.notify(f"已分支为新会话（保留 {upto} 条消息），原会话不受影响")

    def action_explore(self, view: str) -> None:
        if isinstance(self.screen, ModalScreen):
            return
        if not self._panels:
            self._panels = {
                "sessions": self.query_one("#session-pane"),
                "chat": self.query_one("#chat"),
                "files": self.query_one("#files"),
                "git": self.query_one("#git"),
                "agents": self.query_one("#agents"),
                "metrics": self.query_one("#metrics"),
                "terminal": self.query_one("#terminal"),
            }
            self._prompt = self.query_one(PromptInput)
        panel = self._panels[view]
        if self.screen.maximized is not None and self.screen.maximized is not panel:
            self.screen.minimize()  # 最大化时切到别的面板：先还原布局，免得目标面板看不见
        focused = panel.has_focus or panel.has_focus_within
        if self._armed_panel != view or not focused:
            # 第一次按键：定位到面板（隐藏时先打开），不直接关闭。
            if not panel.display:
                panel.display = True
                self.query_one(f"#{view}-toggle").add_class("active")
                self._sync_layout()
            self._focus_panel(view, panel)
            self._armed_panel = view
        else:
            # 同一个面板上再次按键：执行开关。
            self._hide_panel(view)
        self._save_workspace_state()
        self._place_close_buttons()

    def _hide_panel(self, view: str) -> None:
        panel = self._panels[view]
        if self.screen.maximized is panel:
            self.screen.minimize()
        panel.display = False
        self.query_one(f"#{view}-toggle").remove_class("active")
        self._armed_panel = None
        self._sync_layout()
        self._focus_fallback()

    def close_panel(self, view: str) -> None:
        """点面板右上角的 ✕：关闭该面板（同再按一次它的快捷键）。"""
        if isinstance(self.screen, ModalScreen) or view not in self._panels:
            return
        if self._panels[view].display:
            self._hide_panel(view)
            self._save_workspace_state()
        self._place_close_buttons()

    def _place_close_buttons(self) -> None:
        """把每个 ✕ 放到对应面板边框的右上角；面板隐藏或被别的面板最大化时隐藏。"""
        if not self._panels or not self.screen_stack:
            return
        maximized = self.screen_stack[0].maximized  # 弹窗打开时也按主界面判断
        for button in self.query(PanelCloseButton):
            panel = self._panels.get(button.panel)
            region = panel.region if panel is not None else None
            visible = (
                panel is not None
                and region is not None
                and panel.display
                and region.width > 6
                and maximized in (None, panel)
            )
            if not visible:
                if button.display:
                    button.display = False
                continue
            assert region is not None
            offset = (region.right - 5, region.y)
            if not button.display or button.placed != offset:
                button.placed = offset
                button.styles.offset = offset
                button.display = True

    def _focused_panel(self) -> Widget | None:
        """焦点所在的面板（会话 / 对话 / 目录 / Git / 子代理），没有则返回 None。"""
        focused = self.screen.focused
        panels = set(self._panels.values())
        node = focused
        while node is not None:
            if node in panels:
                return cast(Widget, node)
            node = node.parent
        return None

    def action_toggle_expand(self) -> None:
        """Ctrl+O：像 Claude Code 那样展开/收起当前对话里的全部折叠输出。"""
        if isinstance(self.screen, ModalScreen):
            return
        scroll = self._view.scroll
        if scroll is None:
            return
        widgets: list[ToolResultBlock | SystemLine] = [
            *scroll.query(ToolResultBlock),
            *scroll.query(SystemLine),
        ]
        expandable = [widget for widget in widgets if widget.expandable]
        if not expandable:
            return
        expand = not all(widget.is_expanded for widget in expandable)
        self._transcript_expanded = expand
        for widget in expandable:
            widget.set_transcript_expanded(expand)

    def action_toggle_maximize(self) -> None:
        """把焦点所在的面板铺满主区域，再按一次还原。"""
        if isinstance(self.screen, ModalScreen) or not self._panels:
            return
        if self.screen.maximized is not None:
            self.screen.minimize()
            self._set_idle_hint()
            return
        panel = self._focused_panel()
        if panel is None or not panel.display:
            return
        self.screen.maximized = panel  # 面板是容器，Screen.maximize 默认不接受，直接设置
        self._set_idle_hint()

    def _focus_panel(self, view: str, panel: Widget, *, reload: bool = True) -> None:
        if view == "chat":
            self._prompt.focus()
        elif isinstance(panel, Explorer):
            if reload:
                panel.action_reload()
            panel.options.focus()
        elif isinstance(panel, TerminalPanel):
            panel.view.focus()
            self.call_after_refresh(panel.sync)
        elif isinstance(panel, SubagentPanel):
            if reload:
                panel.show_session(self._session)
            panel.focus()
        elif isinstance(panel, MetricsPanel):
            if reload:
                self._refresh_metrics_panel(panel)
            panel.focus()
        else:
            if reload:
                self.refresh_sessions()
            self.query_one("#sessions").focus()

    def _save_workspace_state(self, *, keep_visibility: bool = False) -> None:
        if not self._panels:
            return
        prompt = getattr(self, "_prompt", None)
        if prompt is not None:
            self._drafts[self._session.id] = prompt.value
        self._state.drafts = {k: v for k, v in self._drafts.items() if v}
        self._state.session_id = self._session.id
        self._state.session_view = "archived" if self._show_archived else "active"
        self._state.session_sort = self._session_sort
        self._state.right_last = self._right_last[0] if self._right_last else "files"
        if not keep_visibility:
            self._state.chat_visible = self._panels["chat"].display
            self._state.panels = [
                name
                for name in ("sessions", "files", "git", "agents", "metrics", "terminal")
                if self._panels[name].display
            ]
        self._state.widths = dict(self._panel_widths)
        for name in ("files", "git"):
            panel = self._panels.get(name)
            if isinstance(panel, Explorer):
                self._state.folders[name] = str(panel.folder.relative_to(panel.root))
                if panel.git:
                    self._state.staged = panel.staged
        with contextlib.suppress(OSError):
            self._state.save(self._root)

    @work(exclusive=True, group="sessions")
    async def refresh_sessions(self) -> None:
        from textual.widgets.option_list import Option

        try:
            listing = self.query_one("#sessions", OptionList)
        except (NoMatches, ScreenStackError):  # 正在退出，界面已经拆掉
            return
        if not self.query_one("#session-pane").display:
            return
        rows = await asyncio.to_thread(
            self._store.list_sessions,
            include_archived=True,
            include_temp=is_temp_workspace(self._root),
        )
        rows = [row for row in rows if row.archived == self._show_archived]
        if self._session_sort == "workspace":
            self._workspace_order = load_workspace_order()
            ordered = order_workspaces((row.workspace_key for row in rows), self._workspace_order)
            rank = {key: index for index, key in enumerate(ordered)}
            rows.sort(key=lambda row: (rank[row.workspace_key], -row.modified_at))
            self._visible_workspaces = ordered
        else:
            rows.sort(key=lambda row: -row.modified_at)
            self._visible_workspaces = []
        listing.clear_options()
        current_index: int | None = None
        focus_index: int | None = None
        last_cwd: str | None = None
        counts: dict[str, int] = {}
        for row in rows:
            cwd = row.workspace_key
            counts[cwd] = counts.get(cwd, 0) + 1
        for row in rows:
            cwd = row.workspace_key
            if row.remote is not None:  # 远端路径不在本机 resolve；带上主机名
                host = RemoteTarget.parse(row.remote).host
                place = _shorten_remote(row.cwd)
            else:
                host = ""
                place = shorten_path(Path(cwd), max_chars=18)
            if self._session_sort == "workspace":
                collapsed = cwd in self._collapsed_workspaces
                if cwd != last_cwd:
                    header = Text(f"{'▸' if collapsed else '▾'} ", style="bold dim")
                    if host:
                        header.append("[remote] ", style="bold #6cb6ff")
                        header.append(f"{host}\n  {place}")
                    else:
                        header.append(shorten_path(Path(cwd), max_chars=20))
                    if collapsed:
                        header.append(f"  ({counts[cwd]})", style="dim")
                    listing.add_option(Option(header, id=f"{WORKSPACE_OPTION_PREFIX}{cwd}"))
                    if cwd == self._focus_workspace:
                        focus_index = listing.option_count - 1
                    last_cwd = cwd
                if collapsed:
                    continue
            current = row.id == self._session.id
            view = self._views.get(row.id)
            title = (view.session.title if view is not None else row.title) or row.id[-8:]
            label = Text()
            label.append("● " if current else "  ", style="bold #66a3ff")
            if host:
                label.append("[remote] ", style="bold #6cb6ff")
            label.append(title, style="bold" if current else "")
            badge = view.badge() if view is not None else None
            if badge is not None:
                label.append(f"  {badge[0]}", style=badge[1])
            stamp = row.updated_at[5:16].replace("T", " ")
            if self._session_sort == "workspace":
                label.append(f"\n  {stamp}" + (" · 已归档" if row.archived else ""), style="dim")
            else:
                label.append(
                    f"\n  {stamp} · {place}" + (" · 已归档" if row.archived else ""),
                    style="dim",
                )
                if host:
                    label.append(f"\n  {host}", style="dim")
            listing.add_option(Option(label, id=row.id))
            if current:
                current_index = listing.option_count - 1
        self._focus_workspace = None
        if focus_index is not None:
            listing.highlighted = focus_index
        elif current_index is not None:
            listing.highlighted = current_index
        self._update_session_controls()

    @on(OptionList.OptionSelected, "#sessions")
    async def select_session(self, event: OptionList.OptionSelected) -> None:
        option_id = event.option_id or ""
        if option_id.startswith(WORKSPACE_OPTION_PREFIX):  # 回车切换工作区折叠
            cwd = option_id.removeprefix(WORKSPACE_OPTION_PREFIX)
            self.set_workspace_collapsed(cwd, collapsed=cwd not in self._collapsed_workspaces)
            return
        prompt = self.query_one(PromptInput)
        if not event.option_id or event.option_id == self._session.id:
            prompt.focus()
            return
        try:
            cached_view = self._views.get(event.option_id)
            if cached_view is not None:
                session = cached_view.session
            else:
                session = await asyncio.to_thread(self._store.load, event.option_id)
        except SessionError as exc:
            self.notify(str(exc), severity="error")
            return
        if session.remote is not None and workspace_problem(session) is not None:
            # 还没连着那台机器（或在它的另一个目录）：直接去连，连上后打开这个会话
            self.run_worker(
                self._exclusive_remote(self._view, partial(self._reopen_remote, session)),
                group="remote",
            )
            return
        await self._activate_session(session, resumed=True)

    def action_new_session(self) -> None:
        """全局快捷键：在当前项目新建会话。"""
        self.run_worker(self.new_session(), exclusive=True, group="session-switch")

    async def new_session(self) -> None:
        self._save_workspace_state()
        session = self._store.create(self._root, remote=origin_for(self._root))
        # 新会话采用全局名称（配置文件 / 设置页保存的 identity.json）
        session.set_names(user_name=self._settings.user_name, agent_name=self._settings.agent_name)
        self._show_archived = False
        self._update_session_controls()
        await self._activate_session(session, resumed=False)

    async def _activate_session(self, session: Session, *, resumed: bool) -> None:
        """切到另一个会话：只切换显示，原会话正在跑的回合继续在后台执行。"""
        _log.info(
            "切换会话 %s → %s（%s）原会话%s",
            self._session.id,
            session.id,
            "恢复" if resumed else "新建",
            "在后台继续运行" if self._view.running else "空闲",
        )
        problem = workspace_problem(session)
        if problem is not None:
            self.notify(problem, severity="error", timeout=10)
            return
        prompt = self.query_one(PromptInput)
        self._drafts[self._session.id] = prompt.value
        # 远端路径不能在本机 resolve（会碰到本机同名路径的符号链接）
        remote = session.remote is not None
        new_root = Path(session.cwd) if remote else Path(session.cwd).resolve()
        same_root = new_root in (self._root, self._root.resolve())
        if not same_root or session.remote != self._session.remote:
            self._save_workspace_state()
            self._root = new_root
            self._state = WorkspaceState.load(new_root)
            self._drafts.update(self._state.drafts)
            for name in ("files", "git"):
                panel = self._panels.get(name)
                if not isinstance(panel, Explorer):
                    continue
                panel.root = new_root
                panel.folder = new_root
                try:
                    if remote:
                        raise ValueError("远端目录不在本机恢复")
                    folder = (new_root / self._state.folders.get(name, ".")).resolve()
                    if folder.is_relative_to(new_root) and folder.is_dir():
                        panel.folder = folder
                except (OSError, ValueError, RuntimeError):
                    pass
                panel.mode = "list"
                panel.view_path = None
                panel.options.display = True
                panel.preview.display = False
                panel.selection.clear()
                panel.action_reload()
            terminal = self._panels.get("terminal")
            if isinstance(terminal, TerminalPanel):
                terminal.show_target(new_root, terminal.ssh)
        view = self._views.get(session.id)
        fresh = view is None or view.scroll is None
        if view is None:
            view = self._new_view(session, new_root, resumed=resumed)
        if view.scroll is None:
            scroll = self._attach_scroll(view)
            scroll.display = False
            await self.query_one("#transcript").mount(scroll)
            view.renderer.start()
        previous = self._view
        if previous is not view:
            self._clear_suggestions(previous)
            if previous.scroll is not None:
                previous.scroll.display = False
        assert view.scroll is not None
        view.scroll.display = True
        previous.last_active = time.monotonic()
        self._view = view
        view.unread = False
        view.last_active = time.monotonic()
        self._resumed = view.resumed
        prompt.input_history.clear()
        prompt.remember("")
        prompt.value = self._drafts.get(session.id, "")
        prompt.cursor_position = len(prompt.value)
        view.renderer.set_names(user_name=session.user_name, agent_name=session.agent_name)
        if fresh:
            await self._reset_transcript_for_new_session(resumed=resumed)
        else:
            self.scroll_to_end(force=True)
        if fresh and view.recovered_notice:
            view.renderer.warning(view.recovered_notice)
            view.recovered_notice = ""
        if previous is not view:
            await self._discard_if_blank(previous)
        await self._prune_views()
        self._set_prompt_prefix(busy=view.running)
        self._refresh_hint()
        self.refresh_status()
        self.refresh_activity()
        self.refresh_sessions()
        self._update_session_controls()
        self._refresh_slash_menu()
        self._refresh_suggestions()
        self._refresh_staged_bar()
        self._refresh_attachment_bar()
        if self._panels["chat"].display:
            prompt.focus()
        self._save_workspace_state()
        self._pump_interactions()

    # ---- 远程工作区（/remote） ---------------------------------------------------

    def _remote_conflict(self, new_root: Path | None = None) -> str | None:
        """切换或断开远端会影响到的运行中会话；没有时返回 None。"""
        for view in self._views.values():
            if view.running and (view.session.remote is not None or view.root == new_root):
                title = view.session.title or view.session.id[-8:]
                return f"会话「{title}」还在运行，请等它结束或中断后再切换远程工作区"
        return None

    async def _remote_command(self, view: SessionView, argument: str) -> None:
        """/remote：不属于任何回合，当前会话在跑时也能用（连接后是在新会话里工作）。"""
        await self._exclusive_remote(view, partial(self._run_remote_command, view, argument))

    async def _exclusive_remote(
        self, view: SessionView, action: Callable[[], Awaitable[None]]
    ) -> None:
        """同一时间只做一个远程连接操作；出错时在 view 里提示。"""
        if self._remote_busy:
            return
        self._remote_busy = True
        try:
            await action()
        except Exception as exc:
            _log.exception("远程工作区操作失败")
            view.renderer.error(f"远程工作区操作失败：{exc}")
        finally:
            self._remote_busy = False
        self._pump_interactions()  # 弹窗期间挂起的审批/提问（退出程序时会被取消，走不到这里）

    async def _run_remote_command(self, view: SessionView, argument: str) -> None:
        renderer = view.renderer
        current = remote_active.active()
        action, _, rest = argument.partition(" ")
        rest = rest.strip()
        if action == "status":
            renderer.info(remote_status_text())
            return
        if action in ("off", "cd") and current is None:
            renderer.info("当前没有远程连接；/remote 连接。")
            return
        if current is not None and (conflict := self._remote_conflict()):
            renderer.error(conflict)
            return
        if action == "off":
            await self._leave_remote()
            return
        if action == "cd":
            assert current is not None
            path = (await current.browse(rest))[0] if rest else await self._pick_folder(current)
            if path is not None and path != str(current.root):
                await self._enter_remote(await self._moved(current, path))
            return
        target = current.target if current is not None else None
        if argument:
            target = RemoteTarget.parse_login(argument)
        workspace = await self.push_screen_wait(RemoteConnectScreen(target))
        if workspace is None:
            return
        if workspace.target.path == "~":  # 没指定工作区：现在选；取消则用主目录
            try:
                path = await self._pick_folder(workspace)
                if path is not None and path != str(workspace.root):
                    home, workspace = workspace, await self._moved(workspace, path)
                    close_in_background(home)
            except BaseException:
                close_in_background(workspace)
                raise
        await self._enter_remote(workspace)

    async def _reopen_remote(self, session: Session) -> None:
        """从会话列表打开未连接的远端会话：连上它所在的机器和目录，再切过去。"""
        assert session.remote is not None
        current = remote_active.active()
        if current is not None and (conflict := self._remote_conflict()):
            self.notify(conflict, severity="error", timeout=10)
            return
        if current is not None and current.target.origin == session.remote:
            workspace = await self._moved(current, session.cwd)  # 同一台机器：沿用已有凭据
        else:
            target = RemoteTarget.at(session.remote, session.cwd)
            opened = await self.push_screen_wait(RemoteConnectScreen(target, reconnect=True))
            if opened is None:
                return
            workspace = opened
        if str(workspace.root) != session.cwd:
            close_in_background(workspace)
            raise RemoteError(f"会话目录 {session.cwd} 现在指向 {workspace.root}，未打开")
        await self._enter_remote(workspace, session)

    async def _pick_folder(self, workspace: RemoteWorkspace) -> str | None:
        return await self.push_screen_wait(RemoteFolderScreen(workspace))

    @staticmethod
    async def _moved(workspace: RemoteWorkspace, path: str) -> RemoteWorkspace:
        moved = workspace.moved(path)
        try:
            await moved.start_async()
        except BaseException:
            close_in_background(moved)
            raise
        return moved

    async def _enter_remote(
        self, workspace: RemoteWorkspace, session: Session | None = None
    ) -> None:
        """把已连接的 workspace 设为当前远端，打开其中的 session；没给就开一个新会话。"""
        # 弹窗期间排队的输入可能又跑了起来，切换前再确认一次
        if conflict := self._remote_conflict(workspace.root):
            close_in_background(workspace)
            self._renderer.error(conflict)
            return
        previous = remote_active.active()
        if self._session.remote is None and workspace_for(self._root) is None:
            self._local_session = (self._session.id, self._root)
        remote_active.set_active(workspace)
        _log.info("进入远程工作区 %s", workspace.target.display())
        resumed = session is not None
        if session is None:
            session = self._store.create(workspace.root, remote=workspace.target.origin)
            session.set_names(
                user_name=self._settings.user_name, agent_name=self._settings.agent_name
            )
            self._show_archived = False
        await self._activate_session(session, resumed=resumed)
        await self._drop_remote_views()
        if previous is not None:
            close_in_background(previous)
        self._renderer.info(
            f"已连接：{workspace.describe()}\n工作区：{workspace.root}；"
            "/remote cd 更换目录，/remote off 断开。"
        )

    async def _leave_remote(self) -> None:
        """断开远端；当前显示的是远端会话时回到之前的本机会话。"""
        workspace = remote_active.active()
        assert workspace is not None
        in_remote = workspace_for(self._root) is not None
        remote_active.set_active(None)
        close_in_background(workspace)
        _log.info("断开远程工作区 %s", workspace.target.display())
        if in_remote:
            session_id, root = self._local_session or (None, Path.cwd())
            session: Session | None = None
            if session_id is not None:
                with contextlib.suppress(SessionError):
                    session = self._loaded_session(session_id)
            resumed = session is not None
            if session is None:
                session = self._store.create(root)
            await self._activate_session(session, resumed=resumed)
        await self._drop_remote_views()
        self._renderer.info(f"已断开 {workspace.target.origin}，当前为本机工作区：{self._root}")

    async def _drop_remote_views(self) -> None:
        """丢掉已不属于当前远端的会话界面；会话文件保留，重新连接后可再打开。"""
        for view in list(self._views.values()):
            if view is self._view or view.running or view.session.remote is None:
                continue
            if workspace_problem(view.session) is None:
                continue
            self._views.pop(view.session.id, None)
            await view.renderer.aclose()
            if view.scroll is not None:
                await view.scroll.remove()
        self.refresh_sessions()

    async def _discard_if_blank(self, view: SessionView) -> None:
        """离开一个什么都没输入过的会话时把它删掉，免得会话列表里堆满空会话。

        正在运行、有排队/待审批，或输入框里还留着未发送草稿的会话保留；
        进入远程工作区前所在的本机会话也保留（/remote off 要回到它）。
        """
        session = view.session
        local = self._local_session
        if (
            (local is not None and local[0] == session.id)
            or view.running
            or view.queue
            or view.staged
            or view.approvals
            or view.asks
            or self._drafts.get(session.id, "").strip()
            or not self._store.discard_if_blank(session)
        ):
            return
        self._drafts.pop(session.id, None)
        self._views.pop(session.id, None)
        await view.renderer.aclose()
        if view.scroll is not None:
            await view.scroll.remove()

    async def _check_external(self) -> None:
        """定期检查打开的会话是否被别处写过：当前会话就地刷新并提示，后台会话下次切过去时重载。"""
        for view in list(self._views.values()):
            if view.running or view.queue or view.approvals or view.asks:
                continue  # 本进程正在写：回合开始时已同步过
            try:
                change = view.session.sync_external()
            except SessionError as exc:
                _log.info("同步会话 %s 失败：%s", view.session.id, exc)
                continue
            if change is not None:
                await self._apply_external(view, change)

    async def _apply_external(self, view: SessionView, change: ExternalChange) -> None:
        """会话已按磁盘内容原地更新：重画对话区，并说明是谁、改了什么。"""
        self._clear_suggestions(view)
        text = f"⚠ 此会话在别处有更新，已同步：{change.describe()}"
        _log.info("会话 %s 在别处有更新：%s", view.session.id, change.describe())
        if view is self._view:
            await self._reset_transcript_for_new_session(resumed=True)
            view.renderer.info(text, style="#d29922")
            self.notify(text, severity="warning", timeout=6)
            self.refresh_status()
        elif view.scroll is not None:
            # 后台会话：丢掉旧对话区，切过去时按最新内容重画
            self._views.pop(view.session.id, None)
            await view.renderer.aclose()
            await view.scroll.remove()
        self.refresh_sessions()

    async def _prune_views(self) -> None:
        """空闲会话的对话区只保留最近几个；运行中、待审批、有排队或未读的一律保留。"""
        idle = sorted(
            (
                view
                for view in self._views.values()
                if view is not self._view
                and not view.running
                and not view.approvals
                and not view.asks
                and not view.queue
                and not view.staged
                and not view.unread
            ),
            key=lambda view: view.last_active,
        )
        for view in idle[: max(0, len(idle) - _MAX_IDLE_VIEWS)]:
            self._views.pop(view.session.id, None)
            await view.renderer.aclose()
            if view.scroll is not None:
                await view.scroll.remove()

    def _refresh_hint(self) -> None:
        if self._busy:
            self._set_running_hint()
        else:
            self._set_idle_hint()

    def _set_running_hint(self) -> None:
        self._set_hint(
            f"正在执行…  Enter 暂存到待发送区（点 ↑ 直接插入）· Ctrl+C 中断当前回合"
            f" · {self.key_label('help')} 快捷键"
        )

    def _refresh_attachment_bar(self) -> None:
        with contextlib.suppress(NoMatches):
            view = self._view
            model = view.session.model or self._settings.model
            vision = model_catalog.model_supports_vision(self._settings, model)
            self.query_one(AttachmentBar).refresh_attachments(
                view.pending_attachments, vision=vision
            )

    def _session_uploads_dir(self, view: SessionView) -> Path:
        return xsgent_home() / "uploads" / view.session.id

    def action_open_upload(self) -> None:
        """打开图片/文件上传选择弹窗，选中后挂入当前会话的待发送附件栏。"""
        if isinstance(self.screen, ModalScreen):
            return
        view = self._view
        if len(view.pending_attachments) >= MAX_ATTACHMENTS_PER_MESSAGE:
            self.notify(
                f"单条消息最多附带 {MAX_ATTACHMENTS_PER_MESSAGE} 个附件",
                severity="warning",
            )
            return

        def done(picked: Path | None) -> None:
            if picked is None:
                return
            try:
                att = attachment_from_path(
                    picked,
                    root=view.root,
                    session_uploads_dir=self._session_uploads_dir(view),
                )
            except (OSError, ValueError) as exc:
                self.notify(f"无法添加附件：{exc}", severity="error")
                return
            view.pending_attachments.append(att)
            if view is self._view:
                self._refresh_attachment_bar()
            kind_label = "图片" if att.kind == "image" else "文件"
            self.notify(f"已添加{kind_label}：{att.summary()}")

        self.push_screen(UploadAttachmentScreen(view.root), done)

    def on_attachment_bar_upload_requested(self, event: AttachmentBar.UploadRequested) -> None:
        event.stop()
        self.action_open_upload()

    def on_attachment_bar_remove_requested(self, event: AttachmentBar.RemoveRequested) -> None:
        event.stop()
        view = self._view
        if 0 <= event.index < len(view.pending_attachments):
            view.pending_attachments.pop(event.index)
            self._refresh_attachment_bar()

    def _refresh_staged_bar(self) -> None:
        with contextlib.suppress(NoMatches):
            view = self._view
            self.query_one(StagedBar).refresh_items(
                [(item.id, item.display_text()) for item in view.staged],
                running=view.running,
            )

    def _stage_message(
        self,
        view: SessionView,
        text: str,
        attachments: tuple[Attachment, ...] = (),
        *,
        origin: str = "user",
        note: str = "",
        request_id: str = "",
    ) -> StagedMessage:
        """把消息放进暂存区：不直接插入当前回合，本轮正常结束后自动按顺序提交。"""
        view.staged_seq += 1
        item = StagedMessage(
            id=f"stg_{view.staged_seq}",
            text=text,
            attachments=attachments,
            origin=origin,
            note=note,
            request_id=request_id,
        )
        view.staged.append(item)
        self._persist_staged(view)
        if view is self._view:
            self._refresh_staged_bar()
        self.refresh_sessions()
        return item

    def _pop_staged(
        self,
        view: SessionView,
        item_id: str,
        *,
        keep_claimed: bool = False,
    ) -> StagedMessage | None:
        for index, item in enumerate(view.staged):
            if item.id == item_id:
                popped = view.staged.pop(index)
                if keep_claimed:
                    self._inbox.claim_item(view.session.id, popped.id)
                else:
                    self._inbox.remove(view.session.id, popped.id)
                self._persist_staged(view)
                return popped
        return None

    def on_staged_bar_triggered(self, event: StagedBar.Triggered) -> None:
        """处理暂存区按钮点击：↑ 直接插入/发送，✎ 放回输入框编辑，✕ 删除。"""
        view = self._view
        idle_start = event.action == "inject" and not view.running
        item = self._pop_staged(view, event.item_id, keep_claimed=idle_start)
        if item is None:
            return
        if event.action == "inject":
            if item.attachments and view.running:
                self._enqueue(view, QueuedInput(item.text, item.attachments))
                view.renderer.info(
                    f"带附件的消息暂不支持直接插话，已排队（第 {len(view.queue)} 条）"
                )
            elif view.running and view.asked:
                view.interjections.append(item.text)
                if view.session.branch_engine is not None:
                    view.session.branch_engine.notify_user_input()
                view.renderer.info(f"直接插入（下一次模型请求前送达）：{item.text}")
            elif view.running:
                self._enqueue(view, item.text)
                view.renderer.info(f"当前正在执行命令，已排队等待结束后执行：{item.text}")
            else:
                self._start_input(
                    view,
                    item.text,
                    attachments=item.attachments,
                    request_id=item.request_id,
                    inbox_item_id=item.id,
                )
        elif event.action == "take":
            if item.attachments:
                view.pending_attachments.extend(item.attachments)
                self._refresh_attachment_bar()
            with contextlib.suppress(NoMatches):
                prompt = self.query_one("#prompt", PromptInput)
                prompt._reset_completion()
                prompt.value = (
                    f"{prompt.value.rstrip()}\n\n{item.text}"
                    if prompt.value.strip() and item.text
                    else (item.text or prompt.value)
                )
                prompt.cursor_position = len(prompt.value)
                prompt.focus()
        self._refresh_staged_bar()
        self.refresh_sessions()

    def _disarm_exit_confirm(self) -> None:
        """退出确认窗口过期后撤销待确认状态并恢复空闲提示。"""
        if self._exit_armed_at is None:
            return
        self._exit_armed_at = None
        if not self._busy:
            self._set_idle_hint()

    def _take_interjections(self, view: SessionView) -> list[str]:
        items = list(view.interjections)
        view.interjections.clear()
        return items

    def _turn_finished(self, view: SessionView, *, keep_going: bool = True) -> None:
        """一个回合（或斜杠命令）结束：更新状态，执行排队输入，刷新当前会话的界面。"""
        if view.interjections:
            # 回合结束前没来得及送达的插话：按顺序排到队首，作为下一条输入
            if view.state != "cancelled":
                self._prepend_queue(view, view.interjections)
            view.interjections.clear()
        _log.info(
            "任务结束 session=%s 状态=%s 耗时%.2fs 后台=%s 剩余排队=%d",
            view.session.id,
            view.state,
            time.monotonic() - (view.started_at or time.monotonic()),
            view is not self._view,
            len(view.queue),
        )
        if not keep_going:
            self.exit()
            return
        background = view is not self._view
        next_queued = bool(view.queue and view.state != "cancelled")
        auto_staged_index = self._first_auto_staged_index(view) if view.state == "done" else None
        next_staged = not next_queued and auto_staged_index is not None
        will_continue = next_queued or next_staged
        if background and view.state in ("done", "failed") and not will_continue:
            view.unread = True
            title = view.session.title or view.session.id[-8:]
            verdict = "出错" if view.state == "failed" else "已完成"
            self.notify(f"后台会话「{title}」{verdict}")
        if next_queued:
            nxt, item_id = self._pop_queue(view)
            if isinstance(nxt, QueuedInput):
                self._start_input(
                    view,
                    nxt.text,
                    attachments=nxt.attachments,
                    inbox_item_id=item_id,
                )
            else:
                self._start_input(view, str(nxt), inbox_item_id=item_id)
        elif next_staged and auto_staged_index is not None:
            nxt_staged = view.staged.pop(auto_staged_index)
            self._inbox.claim_item(view.session.id, nxt_staged.id)
            self._persist_staged(view)
            self._start_input(
                view,
                nxt_staged.text,
                attachments=nxt_staged.attachments,
                request_id=nxt_staged.request_id,
                inbox_item_id=nxt_staged.id,
            )
        elif view.asked and view.state == "done":
            self._start_suggestions(view)
        if not background:
            self._exit_armed_at = None
            self._set_prompt_prefix(busy=view.running)
            with contextlib.suppress(NoMatches):
                prompt = self.query_one("#prompt", PromptInput)
                if not (
                    self.query_one("#right").has_focus_within
                    or self.query_one("#sessions").has_focus
                    or self.query_one("#chat").has_focus_within
                ):
                    prompt.focus()
            self._refresh_slash_menu()
            self._refresh_hint()
            self._refresh_staged_bar()
        self.refresh_sessions()
        self.refresh_activity()
        self.refresh_status()

    # ---- 输入与快捷键 -----------------------------------------------------

    async def on_prompt_input_submitted(self, event: PromptInput.Submitted) -> None:
        text = event.value.strip()
        view = self._view
        attachments = tuple(view.pending_attachments)
        if not text and not attachments:
            return
        prompt = self.query_one("#prompt", PromptInput)
        prompt.value = ""
        if text:
            prompt.remember(text)
        if attachments:
            view.pending_attachments.clear()
            self._refresh_attachment_bar()
        self._exit_armed_at = None
        with contextlib.suppress(NoMatches):
            self.query_one(SlashMenu).hide()
        _log.info(
            "提交输入 session=%s %s %d字 附件%d%s",
            view.session.id,
            "命令" if (not attachments and text.startswith("/")) else "提问",
            len(text),
            len(attachments),
            f"（排队第{len(view.queue) + 1}条）" if view.running else "",
        )
        _log.debug("输入全文 session=%s：%s", view.session.id, text)
        if not attachments:
            command, _, argument = text.partition(" ")
            if command == "/remote":
                self.run_worker(self._remote_command(view, argument.strip()), group="remote")
                return
            if command == "/ssh":
                self._ssh_command(view, argument.strip())
                return
            if command == "/download":
                self._download_command(view, argument.strip())
                return
            canonical = commands.resolve(command)
            if canonical == "/config":
                self.action_settings()
                return
            if canonical == "/theme":
                self._theme_command(view, argument.strip())
                return
            if canonical == "/copy":
                self._copy_command(view, argument.strip())
                return
            if view.running and canonical == "/effort":
                from xsgent.app.turns import effort_command

                effort_command(
                    argument.strip(),
                    settings=self._settings,
                    session=view.session,
                    renderer=view.renderer,
                )
                self._update_session_controls()
                return
        if view.running and (attachments or not text.startswith("/")):
            # 运行中发出的普通消息默认放入暂存区：本轮正常结束后自动提交；期间可编辑或点 ↑ 立即插入
            self._stage_message(view, text, attachments=attachments)
            self.notify("已放入暂存区，本轮结束后自动发送（点 ↑ 可立即插入）")
            return
        if view.running:
            # 斜杠命令等：排队，跑完自动执行（和 Claude Code 一样）
            self._enqueue(view, text)
            view.renderer.info(f"已排队（第 {len(view.queue)} 条），当前回合结束后执行：{text}")
            self.refresh_sessions()
            return
        self._start_input(view, text, attachments=attachments)

    def _theme_command(self, view: SessionView, argument: str) -> None:
        """/theme：列出或切换 TUI 配色；名字不对时报错并列出全部可用配色。"""
        names = [theme.name for theme in THEMES]
        if not argument:
            lines = [f"当前配色：{self.theme}（共 {len(names)} 套）："]
            for name in names:
                mark = "（当前）" if name == self.theme else ""
                lines.append(f"  {name}{mark}")
            lines.append("用法：/theme <名字>")
            view.renderer.info("\n".join(lines))
            return
        target = next(
            (name for name in names if name == argument or name.lower() == argument.lower()),
            None,
        )
        if target is None:
            view.renderer.error(f"未知配色：{argument}。可用配色：{'、'.join(names)}")
            return
        self._theme_picked(target)
        self._refresh_slash_menu()
        view.renderer.info(f"配色已切换为 {target}。")

    def _copy_command(self, view: SessionView, argument: str) -> None:
        """/copy [N]：把最近第 N 条助手回答放进剪贴板（与行模式同一套取文本规则）。"""
        text = argument.strip()
        if text:
            try:
                if not text.isdecimal():
                    raise ValueError(text)
                number = int(text)
            except ValueError:
                view.renderer.error("用法：/copy [N]（N 为最近第几条助手回答，默认 1）")
                return
        else:
            number = 1
        if number < 1:
            view.renderer.error("用法：/copy [N]（N 为正整数，默认 1）")
            return
        texts = commands.assistant_texts(view.session)
        if number > len(texts):
            view.renderer.warning(f"没有第 {number} 条助手回答（当前会话共 {len(texts)} 条）。")
            return
        chosen = texts[number - 1]
        self._copy_text(chosen)
        view.renderer.info(f"已复制最近第 {number} 条助手回答（{len(chosen)} 字符）。")

    def _download_command(self, view: SessionView, argument: str) -> None:
        """/download：经 ZMODEM（sz）把工作区里的文件发到本机；终端不支持时超时自动取消。"""
        if argument and self.any_task_running:
            view.renderer.warning("任务结束后再传输文件")
            return

        def send(root: Path, target: str) -> TransferResult:
            try:
                return send_to_terminal(self, root, target)
            except SuspendNotSupported as exc:
                raise OSError(str(exc) or "这个终端里不能暂停界面") from exc

        download_command(
            argument, session=view.session, root=view.root, renderer=view.renderer, send=send
        )

    def _ssh_command(self, view: SessionView, argument: str) -> None:
        """/ssh：打开终端面板；带主机时直接连过去，local 回到当前工作区的终端。"""
        panel = self._panels["terminal"]
        assert isinstance(panel, TerminalPanel)
        try:
            spec = None if argument in ("", "local") else ssh_spec(argument)
        except ValueError as exc:
            view.renderer.error(str(exc))
            return
        if argument:
            panel.show_target(self._root, spec)
        if not panel.display:
            panel.display = True
            self.query_one("#terminal-toggle").add_class("active")
            self._sync_layout()
            self._save_workspace_state()
        self._armed_panel = "terminal"
        self._focus_panel("terminal", panel)

    def _start_input(
        self,
        view: SessionView,
        text: str,
        *,
        attachments: Sequence[Attachment] = (),
        request_id: str = "",
        inbox_item_id: str = "",
    ) -> None:
        """在 view 的会话里开始执行一条输入（提问或斜杠命令），不阻塞界面。"""
        att_tuple = tuple(attachments)
        summary = f"{text} [附件×{len(att_tuple)}]".strip() if att_tuple else text
        _log.info(
            "任务开始 session=%s %s 后台=%s 同时运行=%d",
            view.session.id,
            preview(summary, 40),
            view is not self._view,
            sum(1 for item in self._views.values() if item.running) + 1,
        )
        view.state = "running"
        view.started_at = time.monotonic()
        view.asked = bool(att_tuple) or not text.startswith("/")
        view.active_inbox_item = inbox_item_id
        self._clear_suggestions(view)
        view.worker = self.run_worker(
            self._run_input(view, text, attachments=att_tuple, request_id=request_id),
            name=f"turn:{view.session.id}",
            group=f"turn:{view.session.id}",
            exit_on_error=False,
        )
        if view is self._view:
            self._set_prompt_prefix(busy=True)
            self._set_running_hint()
            self._refresh_slash_menu()
            self._refresh_staged_bar()
        self.refresh_sessions()
        self.refresh_status()

    def action_cycle_permission(self) -> None:
        """Shift+Tab：空闲时在 read-only 与 workspace-write 两档安全预设间切换。

        不会通过快捷键意外切入 danger-full-access（后者需显式执行 /permission danger-full-access）；
        若当前处于 danger-full-access 或 custom，按 Shift+Tab 会安全收回到 workspace-write。
        """
        if self._busy or isinstance(self.screen, ModalScreen):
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
        """打开快捷键与斜杠命令速查弹窗；已打开时关闭。"""
        if isinstance(self.screen, HelpScreen):
            self.screen.dismiss()
            return
        if isinstance(self.screen, ModalScreen):
            return
        self.push_screen(HelpScreen(self._keys))

    def action_interrupt(self) -> None:
        """Ctrl+C：运行中取消回合；空闲有输入清空；空输入连按两次退出。"""
        view = self._view
        if view.running:
            dropped = len(view.queue)
            _log.info("中断 session=%s 丢弃排队=%d", view.session.id, dropped)
            self._clear_queue(view)  # 中断时一并丢弃排队输入，避免中断后又自动跑起来
            view.interjections.clear()
            if view.worker is not None:
                view.session.request_cancel("user_stop", "user")
                view.worker.cancel()
            if dropped:
                self.notify(f"已中断，并丢弃 {dropped} 条排队输入")
            return
        if isinstance(self.screen, (RemoteConnectScreen, RemoteFolderScreen)):
            self.screen.action_cancel()  # 要把“取消”交还给等待结果的 /remote
            return
        if isinstance(self.screen, (HelpScreen, SettingsScreen, RenameScreen)):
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
        if self._exit_armed_at is not None and now - self._exit_armed_at <= _EXIT_CONFIRM_SECONDS:
            self.exit()
            return
        self._exit_armed_at = now
        running = sum(1 for item in self._views.values() if item.running)
        warning = f"后台还有 {running} 个任务，" if running else ""
        self._set_hint(
            Text(
                f"⚠ {warning}再按一次 Ctrl+C 退出 · Ctrl+Q 或 /exit 退出",
                style="bold #d29922",
            )
        )
        self.set_timer(_EXIT_CONFIRM_SECONDS, self._disarm_exit_confirm)

    def action_quit_app(self) -> None:
        self.exit()

    # ---- 回合与命令 -------------------------------------------------------

    async def _execute_turn(
        self,
        view: SessionView,
        question: str,
        *,
        attachments: Sequence[Attachment] = (),
        swarm_workers: int | None = None,
        swarm_budget: int | None = None,
        swarm_context: Any = None,
        read_only_turn: bool = False,
        request_id: str = "",
    ) -> None:
        """在 view 的会话里跑一个 Agent 回合（渲染到它自己的对话区）。"""
        renderer = view.renderer
        # 先同步别处（Web / 命令行 / 另一个 TUI）写入的内容，界面与模型看到的历史保持一致
        change = view.session.sync_external()
        if change is not None:
            await self._apply_external(view, change)
        renderer.user(question, attachments=attachments)
        with contextlib.suppress(NoMatches):
            self.query_one(WelcomeBanner).started = view.session.id
        self.refresh_status()  # 开始对话：顶部状态卡收成一行
        try:
            registry = workspace_registry(
                view.root,
                command_timeout=self._settings.command_timeout_seconds,
                confine_to_root=confines_to_workspace(view.session.permission),
                provider=self._provider_for(view.root),
                web_search=self._settings.web_search,
                additional_roots=self._settings.additional_dirs,
                readonly_roots=(self._session_uploads_dir(view),),
            )
            turn_kwargs = swarm_kwargs(swarm_workers, budget=swarm_budget, context=swarm_context)
            if read_only_turn:
                turn_kwargs["read_only_turn"] = True
            if request_id:
                turn_kwargs["request_id"] = request_id
            await _run_agent_turn(
                self._settings,
                question,
                registry,
                view.session,
                renderer,
                attachments=attachments,
                responders=[partial(self._respond, view)],
                ask_responders=[partial(self._respond_ask, view)],
                extensions=self.extensions_for_view(view),
                take_interjections=partial(self._take_interjections, view),
                **turn_kwargs,
            )
        except LLMError as exc:
            view.state = "failed"
            renderer.error(f"错误：{exc}")
        except AgentError as exc:
            view.state = "failed"
            renderer.error(f"错误：{exc}")
        except SessionBusyError as exc:  # 别处正在这个会话里跑回合
            view.state = "failed"
            renderer.error(str(exc))
        except asyncio.CancelledError:
            renderer.info(renderer.cancel_message(), style="#d29922")
            raise

    async def _run_input(
        self,
        view: SessionView,
        text: str,
        *,
        attachments: Sequence[Attachment] = (),
        request_id: str = "",
    ) -> None:
        """worker 主体：执行一条输入，结束后收尾（排队的下一条由 _turn_finished 启动）。"""
        keep_going = True
        inbox_session_id = view.session.id
        try:
            if not attachments and text.startswith("/"):
                keep_going = await self._execute_slash(view, text)
            else:
                await self._execute_turn(view, text, attachments=attachments, request_id=request_id)
            if view.state == "running":
                view.state = "done"
        except asyncio.CancelledError:
            view.state = "cancelled"
            raise
        except Exception as exc:  # 不能让一个会话的异常弄挂整个界面
            view.state = "failed"
            _log.exception("任务内部错误 session=%s", view.session.id)
            view.renderer.error(f"内部错误：{exc!r}，详情见 ~/.xsgent/logs/xsgent.log")
        finally:
            if view.active_inbox_item:
                self._inbox.complete(inbox_session_id, view.active_inbox_item)
                view.active_inbox_item = ""
            await view.renderer.idle()
            view.worker = None
            self._turn_finished(view, keep_going=keep_going)

    async def _execute_slash(self, view: SessionView, text: str) -> bool:
        """执行斜杠命令；返回 False 表示要退出程序。"""
        previous_session = view.session
        name, _, argument = text.partition(" ")
        extensions = self.extensions_for_view(view)
        extra_commands = extensions.commands if extensions is not None else None
        canonical = commands.resolve(name, extra_commands)
        if canonical == "/goal":
            # 与行模式一致：/goal 设置/恢复时返回要立即运行的提问文本
            question = handle_goal_command(
                argument.strip(),
                session=view.session,
                renderer=view.renderer,
                max_rounds=self._settings.goal_max_rounds,
            )
            self.refresh_status()
            if question is not None:
                await self._execute_turn(view, question)
            return True
        if canonical == "/swarm":
            parsed = swarm_command(argument, view.session, view.renderer)
            if parsed is not None:
                goal, workers, budget, ctx_mode = parsed
                await self._execute_turn(
                    view,
                    goal,
                    swarm_workers=workers,
                    swarm_budget=budget,
                    swarm_context=ctx_mode,
                )
            return True
        if (
            prompt_text := commands.prompt_for(
                canonical, argument.strip(), view.root, extra_commands
            )
        ) is not None:
            # 提示词命令（/plan、/init、/review、/security-review 等）与插件 prompt_template 命令
            await self._execute_turn(view, prompt_text, read_only_turn=(canonical == "/plan"))
            return True
        if canonical not in commands.names(extra_commands) and (
            skill_question := skill_command(
                name,
                argument,
                view.root,
                session=view.session,
                extensions=extensions,
            )
        ):
            await self._execute_turn(view, skill_question)
            return True
        session, keep_going = await handle_slash_command(
            text,
            settings=self._settings,
            session=view.session,
            store=self._store,
            root=view.root,
            renderer=view.renderer,
            provider=self._provider_for(view.root),
            extensions=extensions,
        )
        if canonical == "/name":  # 名称已存为全局默认：之后新建的会话也要用上
            self._settings = persona.with_saved_identity(self._settings)
            self.query_one(PromptInput)._settings = self._settings
        if session is not previous_session:
            # /clear 等命令换了新会话：这个 view 改为承载新会话；旧会话的暂存留在其持久化记录里，
            # 未消费队列迁到新会话，避免旧队列/暂存挂在新会话名下被后续回合误发送。
            old_queue = list(view.queue)
            old_ids = list(view.queued_item_ids)
            view.queue.clear()
            view.queued_item_ids.clear()
            for old_id in old_ids:
                self._inbox.remove(previous_session.id, old_id)
            view.staged.clear()
            view.staged_seq = 0
            view.active_inbox_item = ""
            view.recovered_notice = ""
            self._views.pop(previous_session.id, None)
            view.session = session
            view.resumed = False
            self._views[session.id] = view
            for queued in old_queue:
                self._enqueue(view, queued)
            view.renderer.set_names(user_name=session.user_name, agent_name=session.agent_name)
            await view.renderer.idle()
            if view is self._view:
                self._resumed = False
                await self._reset_transcript_for_new_session()
                self._refresh_staged_bar()
        return keep_going

    async def _reset_transcript_for_new_session(self, *, resumed: bool = False) -> None:
        """切到新会话或 /clear 后清空当前会话的对话区，并刷新顶部的会话状态卡。"""
        scroll = self._view.scroll
        if scroll is None:
            return
        await scroll.remove_children()
        with contextlib.suppress(NoMatches):
            self.query_one(WelcomeBanner).refresh_banner(
                settings=self._settings,
                session=self._session,
                cwd=self._root,
                sandbox_text=sandbox_backend_text(self._provider),
                resumed=resumed,
            )
        if resumed:
            await self._replay()
            print_permission_warning(
                self._session.permission,
                self._renderer,
                self._provider,
                show_backend=False,
                auto_review_enabled=self._settings.auto_review.enabled,
            )
            return
        await self.mount_message(SystemLine(f"已开始新会话：{self._session.id}", kind="info"))
        await self._mount_system_prompt()

    async def _mount_system_prompt(self) -> None:
        """新会话开头挂一条折叠的系统提示词，点击展开看全文；拼装失败不影响会话。"""
        try:
            view = self._view
            # 采集环境信息要跑 git：放到线程里，不卡界面
            preview = await asyncio.to_thread(
                system_prompt_preview,
                self._settings,
                view.session,
                view.root,
                self._provider_for(view.root),
                self.extensions_for_view(view),
            )
        except Exception as exc:  # 预览只是展示，失败只记一条提示
            _log.warning("系统提示词预览失败：%s", exc)
            return
        await self.mount_message(SystemLine(preview, kind="info", folded=True))

    async def _respond(self, view: SessionView, request: ApprovalRequest) -> ApprovalOutcome:
        """审批应答者：当前会话直接弹窗；后台会话先挂起，切到该会话时再弹。

        取消回合或直接关闭弹窗都按拒绝处理（fail-closed）。
        """
        call = view.renderer.last_call
        change = (
            write_file_change(call, view.root)
            if request.tool_name in ("write_file", "edit_file", "multi_edit")
            else None
        )
        immediate = view is self._view and not isinstance(self.screen, ModalScreen)
        _log.info(
            "审批请求 session=%s 工具=%s 原因=%s %s",
            view.session.id,
            request.tool_name,
            preview(request.display_reason or "", 80),
            "立即弹窗" if immediate else "挂起，等用户切到该会话",
        )
        if immediate:
            screen = ApprovalScreen(request, call=call, change=change)
            try:
                outcome = await self.push_screen_wait(screen)
            except asyncio.CancelledError:
                _log.info("审批取消（回合被中断）session=%s", view.session.id)
                if screen is self.screen:
                    self.pop_screen()
                raise
            result = outcome if isinstance(outcome, ApprovalOutcome) else ApprovalOutcome.REJECTED
            _log.info("审批结果 session=%s %s", view.session.id, result.value)
            return result
        pending = _PendingApproval(
            request, call, change, asyncio.get_running_loop().create_future()
        )
        view.approvals.append(pending)
        if view is not self._view:
            title = view.session.title or view.session.id[-8:]
            self.notify(f"后台会话「{title}」等待审批：{request.tool_name}", severity="warning")
        self.refresh_sessions()
        try:
            result = await pending.future
            _log.info("审批结果 session=%s %s", view.session.id, result.value)
            return result
        finally:
            if pending in view.approvals:
                view.approvals.remove(pending)
            self.refresh_sessions()

    async def _respond_ask(self, view: SessionView, request: AskRequest) -> AskResponse:
        """提问应答者：当前会话直接弹窗；后台会话先挂起，切到该会话时再弹。"""
        immediate = view is self._view and not isinstance(self.screen, ModalScreen)
        _log.info(
            "提问请求 session=%s 标题=%s %s",
            view.session.id,
            preview(request.header or request.question, 80),
            "立即弹窗" if immediate else "挂起，等用户切到该会话",
        )
        if immediate:
            screen = AskScreen(request)
            try:
                response = await self.push_screen_wait(screen)
            except asyncio.CancelledError:
                _log.info("提问取消（回合被中断）session=%s", view.session.id)
                if screen is self.screen:
                    self.pop_screen()
                raise
            result = (
                response if isinstance(response, AskResponse) else AskResponse(AskOutcome.SKIPPED)
            )
            _log.info("提问结果 session=%s %s", view.session.id, result.outcome.value)
            return result
        pending = _PendingAsk(request, asyncio.get_running_loop().create_future())
        view.asks.append(pending)
        if view is not self._view:
            title = view.session.title or view.session.id[-8:]
            self.notify(
                f"后台会话「{title}」等待回答：{preview(request.question, 40)}",
                severity="warning",
            )
        self.refresh_sessions()
        try:
            response = await pending.future
            _log.info("提问结果 session=%s %s", view.session.id, response.outcome.value)
            return response
        finally:
            if not pending.future.done():
                pending.future.cancel()
            if pending in view.asks:
                view.asks.remove(pending)
            if pending.screen is not None and pending.screen is self.screen:
                self.pop_screen()
            pending.screen = None
            self.refresh_sessions()

    def _pump_interactions(self) -> None:
        """当前会话有挂起的审批/提问且没有别的弹窗时，按审批优先弹出下一个。"""
        if isinstance(self.screen, ModalScreen):
            return
        pending = next((p for p in self._view.approvals if not p.future.done()), None)
        if pending is not None:

            def done(outcome: ApprovalOutcome | None) -> None:
                if not pending.future.done():
                    pending.future.set_result(
                        outcome
                        if isinstance(outcome, ApprovalOutcome)
                        else ApprovalOutcome.REJECTED
                    )
                self.call_after_refresh(self._pump_interactions)

            self.push_screen(
                ApprovalScreen(pending.request, call=pending.call, change=pending.change), done
            )
            return
        pending_ask = next(
            (p for p in self._view.asks if not p.future.done() and p.screen is None), None
        )
        if pending_ask is None:
            return

        def ask_done(response: AskResponse | None) -> None:
            pending_ask.screen = None
            if not pending_ask.future.done():
                pending_ask.future.set_result(
                    response
                    if isinstance(response, AskResponse)
                    else AskResponse(AskOutcome.SKIPPED)
                )
            self.call_after_refresh(self._pump_interactions)

        ask_screen = AskScreen(pending_ask.request)
        pending_ask.screen = ask_screen
        self.push_screen(ask_screen, ask_done)

    # ---- 会话恢复重放 -----------------------------------------------------

    async def _replay(self) -> None:
        messages = self._session.messages
        scroll = self._view.scroll
        if not messages or scroll is None:
            return
        start = max(0, len(messages) - _REPLAY_LIMIT)
        batch: list[Widget] = []
        if start:
            batch.append(
                SystemLine(
                    f"只显示最近 {len(messages) - start} 条消息（共 {len(messages)} 条历史）。"
                )
            )
        replayed_calls: dict[str, ToolResultBlock] = {}
        for message in messages[start:]:
            batch.extend(
                transcript_widgets(
                    message,
                    replayed_calls,
                    user_name=self._session.user_name,
                    agent_name=self._session.agent_name,
                )
            )
        if not batch:
            return
        await scroll.mount_all(batch)
        if self._transcript_expanded:
            for widget in batch:
                if isinstance(widget, (SystemLine, ToolResultBlock)):
                    widget.set_transcript_expanded(True)
        self.scroll_to_end(scroll, force=True)

    async def _replay_message(
        self,
        message: ChatCompletionMessageParam,
        replayed_calls: dict[str, ToolResultBlock],
    ) -> None:
        for widget in transcript_widgets(
            message,
            replayed_calls,
            user_name=self._session.user_name,
            agent_name=self._session.agent_name,
        ):
            await self.mount_message(widget)

    def on_subagent_panel_open(self, event: SubagentPanel.Open) -> None:
        """点开子代理：弹窗回放它的内部调用，运行中实时追加。"""
        event.stop()
        session, child_id = self._session, event.child_id

        def load() -> Session | None:
            live = session.subagent_sessions.get(child_id)
            if live is not None:
                return live
            return self._store.load(child_id)  # 恢复的历史会话：子会话在磁盘上

        self.push_screen(
            SubagentDetailScreen(
                child_id, record=lambda: session.subagents.get(child_id), load=load
            )
        )
