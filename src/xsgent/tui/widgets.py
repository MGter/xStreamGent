"""TUI 控件：欢迎面板、消息块、工具轨迹、斜杠命令浮层、目标/活动状态栏与无框输入框。"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

from pygments.lexers import get_lexer_for_filename
from pygments.util import ClassNotFound
from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.syntax import Syntax
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Vertical
from textual.events import Click
from textual.suggester import Suggester
from textual.widgets import Input, Markdown, Static

from xsgent import __version__
from xsgent.agent.approval import format_tool_call
from xsgent.agent.session import Session
from xsgent.cli import SLASH_COMMANDS, _slash_candidates
from xsgent.config import Settings, model_display
from xsgent.llm import TokenUsage, ToolCall
from xsgent.render import format_count, tool_result_preview_parts
from xsgent.status import (
    StatusPhase,
    StatusSnapshot,
    format_elapsed,
    phase_label,
    spinner_glyph,
)
from xsgent.tui.formatting import diff_line_style, looks_like_diff
from xsgent.tui.theme import goal_badge, permission_badge, shorten_path

# TUI 里 diff 结果放宽预览：显示前 12 行 / 1200 字符，才能看到实际增删行
DIFF_PREVIEW_LINES = 12
DIFF_PREVIEW_CHARS = 1200
# 点击展开长工具结果时的预览上限，避免超大输出卡死界面
EXPANDED_PREVIEW_LINES = 80
EXPANDED_PREVIEW_CHARS = 6000
# 斜杠补全浮层一次最多展示的候选项数
SLASH_MENU_MAX_ROWS = 8

# 斜杠命令说明表（供输入 / 时的命令浮层与快捷键面板复用）
SLASH_COMMAND_DESCRIPTIONS: dict[str, tuple[str, str]] = {
    "/model": ("[序号|名称|default]", "查看或切换当前会话模型"),
    "/permission": ("[预设]", "查看或切换沙箱与审批预设"),
    "/goal": ("[条件|pause|resume|clear]", "设置或管理长任务自动推进目标"),
    "/compact": ("[关注点]", "把较早对话历史压缩成交接摘要"),
    "/session": ("", "查看当前会话 ID、时间与累计用量"),
    "/tools": ("", "列出可用工具及当前权限下的策略"),
    "/name": ("[user|agent <名称>]", "查看或修改用户与助手显示名称"),
    "/clear": ("", "开启新会话（继承权限、名称与模型）"),
    "/help": ("", "在对话区输出完整命令说明"),
    "/exit": ("", "退出 xSgent"),
}

_PERMISSION_DESCRIPTIONS: dict[str, str] = {
    "read-only": "只读沙箱：禁止写文件，命令写入由内核拦截",
    "workspace-write": "工作区可写：默认安全模式，越界需升权审批",
    "danger-full-access": "完全访问：跳过沙箱与审批（仅限受信任环境）",
}

_GOAL_SUBCOMMAND_DESCRIPTIONS: dict[str, str] = {
    "clear": "清除当前长任务目标",
    "pause": "暂停目标自动评估与续跑",
    "resume": "恢复已暂停的目标并立即推进",
    "budget": "设置本目标的 Token 预算上限",
}

_NAME_TARGET_DESCRIPTIONS: dict[str, str] = {
    "user": "设置用户的聊天显示名称",
    "agent": "设置助手的聊天显示名称",
}


class WelcomeBanner(Static):
    """启动欢迎卡片：聚合版本、模型、权限、沙箱、工作目录、会话与快捷提示。"""

    can_focus = False

    def __init__(
        self,
        *,
        settings: Settings,
        session: Session,
        cwd: Path,
        sandbox_text: str,
        resumed: bool = False,
    ) -> None:
        super().__init__("", classes="welcome-banner")
        self.border_title = f" ✦ xSgent v{__version__} "
        self.refresh_banner(
            settings=settings,
            session=session,
            cwd=cwd,
            sandbox_text=sandbox_text,
            resumed=resumed,
        )

    def refresh_banner(
        self,
        *,
        settings: Settings,
        session: Session,
        cwd: Path,
        sandbox_text: str,
        resumed: bool = False,
    ) -> None:
        model = session.model or settings.model
        perm_glyph, perm_style = permission_badge(session.permission)
        body = Text()
        headline = "已恢复工作区会话" if resumed else "欢迎使用 xSgent"
        body.append(headline, style="bold")
        body.append("  ·  本地命令行 Coding Agent\n", style="dim")

        body.append("模型  ", style="dim")
        body.append(f"{model_display(settings, model)}\n", style="bold")

        body.append("权限  ", style="dim")
        body.append(f"{perm_glyph} {session.permission.describe()}", style=perm_style)
        body.append(f"  ·  沙箱 {sandbox_text}\n", style="dim")

        body.append("目录  ", style="dim")
        body.append(f"{shorten_path(cwd, max_chars=72)}\n", style="#6cb6ff")

        body.append("会话  ", style="dim")
        body.append(session.id, style="")
        if resumed:
            body.append(f"（{len(session.messages)} 条历史消息）", style="dim")
        if session.title:
            body.append(f"  ·  {session.title}", style="bold")
        body.append("\n")

        body.append(
            "提示  输入 / 浏览命令 · Shift+Tab 切换读写权限 · F1 快捷键帮助 · 双击 Ctrl+C 退出",
            style="dim",
        )
        self.update(body)


class UserMessage(Static):
    """用户提问块：左侧暖色竖线 + 浅底色高亮，多轮对话中一眼定位提问边界。"""

    can_focus = False

    def __init__(self, name: str, message: str) -> None:
        lines = message.splitlines() or [message]
        body = Text()
        body.append("❯ ", style="bold #e5a93c")
        if name and name != "user":
            body.append(f"{name} › ", style="bold #6cb6ff")
        body.append(lines[0])
        for continuation in lines[1:]:
            body.append(f"\n  {continuation}")
        super().__init__(body, classes="message user")


class AssistantMessage(Vertical):
    """助手消息块：品牌星标名称行 + 左缩进对齐的可流式 Markdown 正文。"""

    can_focus = False

    def __init__(self, agent_name: str) -> None:
        super().__init__(classes="message assistant")
        self.agent_name = agent_name
        self.markdown = Markdown()

    def compose(self) -> ComposeResult:
        yield Static(
            Text.assemble(("✦ ", "bold #d97757"), (self.agent_name, "bold #d97757")),
            classes="assistant-name",
        )
        yield self.markdown


class ToolCallLine(Static):
    """工具调用行：状态圆点（运行中 ◐ → 成功 ● 绿 / 失败 ● 红）+ 工具名 + 参数摘要 + 耗时。"""

    can_focus = False

    def __init__(
        self,
        call: ToolCall,
        *,
        status: str = "done",
        elapsed: float | None = None,
    ) -> None:
        self._call = call
        self._status = status
        self._elapsed = elapsed
        super().__init__(self._render_line(), classes="message tool-call")

    def mark_finished(
        self, *, is_error: bool = False, elapsed: float | None = None
    ) -> None:
        """工具返回结果后把圆点状态更新为成功/失败并附上耗时。"""
        self._status = "error" if is_error else "success"
        if elapsed is not None:
            self._elapsed = elapsed
        self.update(self._render_line())

    def _render_line(self) -> Text:
        rendered = format_tool_call(self._call)
        name = self._call.name
        args = rendered[len(name) :].lstrip() if rendered.startswith(name) else ""
        if self._status == "running":
            dot, dot_style = "◐ ", "bold #e5a93c"
        elif self._status == "error":
            dot, dot_style = "● ", "bold #f85149"
        elif self._status == "success":
            dot, dot_style = "● ", "bold #3fb950"
        else:
            dot, dot_style = "● ", "bold #6cb6ff"

        line = Text()
        line.append(dot, style=dot_style)
        line.append(name, style="bold")
        if args:
            line.append("  ")
            line.append(args, style="dim")
        if self._elapsed is not None and self._elapsed >= 0.05:
            line.append(
                f"  · {format_elapsed(self._elapsed, precise=True)}",
                style="dim",
            )
        return line


def _read_file_lexer(call: ToolCall | None) -> str | None:
    """read_file 调用按文件后缀挑 Pygments lexer；猜不到返回 None。"""
    if call is None or call.name != "read_file":
        return None
    try:
        args = json.loads(call.arguments or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(args, dict):
        return None
    raw_path = args.get("path")
    if not isinstance(raw_path, str) or not raw_path:
        return None
    try:
        lexer = get_lexer_for_filename(Path(raw_path).name)
    except ClassNotFound:
        return None
    if lexer.aliases:
        return str(lexer.aliases[0])
    return lexer.name


class ToolResultBlock(Static):
    """工具结果预览：采用 Claude Code 风格 `⎿` / `│` 导轨，支持点击展开/收起长结果。

    - 普通结果默认折叠为 3 行 / 300 字符；
    - unified diff 结果默认展开前 12 行，并按 +（绿）/ -（红）/ @@（青）着色；
    - read_file 结果按文件后缀识别语言，用 rich.syntax.Syntax 透明背景语法高亮。
    """

    can_focus = False

    def __init__(
        self,
        result: str,
        call: ToolCall | None = None,
        *,
        dark: bool = True,
    ) -> None:
        self._result = result
        self._call = call
        self._dark = dark
        self._expanded = False
        self._collapsible = False
        content = self._build_content()
        classes = "message tool-result collapsible" if self._collapsible else "message tool-result"
        super().__init__(content, classes=classes)

    def on_click(self, event: Click) -> None:
        """被截断的工具输出支持鼠标点击在折叠预览与展开视图之间切换。"""
        if not self._collapsible:
            return
        event.stop()
        self._expanded = not self._expanded
        self.update(self._build_content())

    def _build_content(self) -> RenderableType:
        result = self._result
        is_error = result.startswith("错误：")
        is_diff = not is_error and looks_like_diff(result)
        if self._expanded:
            max_lines = EXPANDED_PREVIEW_LINES
            max_chars = EXPANDED_PREVIEW_CHARS
        elif is_diff:
            max_lines = DIFF_PREVIEW_LINES
            max_chars = DIFF_PREVIEW_CHARS
        else:
            max_lines = 3
            max_chars = 300

        if not self._expanded and is_diff:
            preview, suffix = tool_result_preview_parts(
                result, max_lines=max_lines, max_chars=max_chars
            )
        elif not self._expanded:
            preview, suffix = tool_result_preview_parts(result)
        else:
            preview, suffix = tool_result_preview_parts(
                result, max_lines=max_lines, max_chars=max_chars
            )

        note = suffix.lstrip("\n")
        if note:
            self._collapsible = True
        if self._collapsible:
            if self._expanded:
                note = f"{note}  [点击收起]" if note else "…（已展开）  [点击收起]"
            elif note:
                note = f"{note}  [点击展开]"

        lexer = None if (is_error or is_diff) else _read_file_lexer(self._call)
        if lexer is not None:
            children: list[RenderableType] = [
                Syntax(
                    preview,
                    lexer,
                    theme="monokai" if self._dark else "friendly",
                    line_numbers=False,
                    word_wrap=True,
                    background_color="default",
                ),
            ]
            if note:
                children.append(Text(f"⎿ {note}", style="dim"))
            return Group(*children)

        if is_diff:
            body = Text()
            for index, line in enumerate(preview.splitlines() or [""]):
                body.append("⎿ " if index == 0 else "\n│ ", style="dim")
                body.append(line, style=diff_line_style(line) or "dim")
            if note:
                body.append(f"\n  {note}", style="dim")
            return body

        rail_style = "red" if is_error else "dim"
        text_style = "red" if is_error else "dim"
        lines = preview.splitlines() or ["（空输出）"]
        body = Text()
        body.append("⎿ ", style=rail_style)
        body.append(lines[0], style=text_style)
        for continuation in lines[1:]:
            body.append("\n│ ", style=rail_style)
            body.append(continuation, style=text_style)
        if note:
            body.append(f"\n  {note}", style=rail_style)
        return body


class UsageFooter(Static):
    """单行回合元数据脚注：耗时、本次输入/输出/合计、累计 Token 与当前模型。"""

    can_focus = False

    def __init__(
        self,
        turn_usage: TokenUsage,
        total_usage: TokenUsage,
        *,
        model: str = "",
        permission: str = "",
        elapsed: float | None = None,
    ) -> None:
        self._turn_usage = turn_usage
        self._total_usage = total_usage
        self._model = model
        self._permission = permission
        self._elapsed = elapsed
        super().__init__(self._build_line(), classes="message usage")

    def set_elapsed(self, elapsed: float) -> None:
        """回合收尾时补上本轮主动耗时。"""
        self._elapsed = elapsed
        self.update(self._build_line())

    def _build_line(self) -> Text:
        segments: list[str] = []
        if self._elapsed is not None and self._elapsed > 0:
            segments.append(f"耗时 {format_elapsed(self._elapsed, precise=True)}")
        segments.append(
            f"本次 ↑{format_count(self._turn_usage.prompt_tokens)} "
            f"↓{format_count(self._turn_usage.completion_tokens)} "
            f"({format_count(self._turn_usage.total_tokens)})"
        )
        segments.append(f"累计 {format_count(self._total_usage.total_tokens)}")
        if self._model:
            segments.append(self._model)
        if self._permission:
            segments.append(self._permission)
        body = Text()
        body.append("✻ ", style="dim")
        body.append(" · ".join(segments), style="dim")
        return body


class SystemLine(Static):
    """系统事件、命令输出、警告与错误行；kind 决定图标与左侧强调样式。"""

    can_focus = False

    PREFIXES: ClassVar[dict[str, str]] = {
        "info": "◈ ",
        "notice": "! ",
        "warning": "⚠ ",
        "error": "✗ ",
    }
    STYLES: ClassVar[dict[str, str]] = {
        "info": "dim",
        "notice": "#d29922",
        "warning": "bold #f85149",
        "error": "bold #f85149",
    }

    def __init__(
        self, message: str, *, kind: str = "info", style: str | None = None
    ) -> None:
        text_style = style if style is not None else self.STYLES.get(kind, "dim")
        prefix = self.PREFIXES.get(kind, "◈ ")
        super().__init__(
            Text(prefix + message, style=text_style),
            classes=f"message system {kind}",
        )


class GoalBar(Static):
    """输入区上方的常驻 /goal 目标条（无目标时自动隐藏）。"""

    can_focus = False

    def __init__(self) -> None:
        super().__init__("", id="goal-bar")
        self.display = False

    def refresh_goal(self, session: Session, *, max_rounds: int) -> None:
        goal = session.goal
        if goal is None:
            self.display = False
            self.update("")
            return
        glyph, badge_style = goal_badge(goal.status)
        used = format_count(session.goal_tokens_used)
        budget_part = (
            f"/{format_count(goal.token_budget)}"
            if goal.token_budget is not None
            else ""
        )
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(f"{glyph} 目标 ({goal.status.value})", style=badge_style)
        line.append(
            f" · {goal.rounds}/{max_rounds} 轮 · 用量 {used}{budget_part} · ",
            style="dim",
        )
        line.append(goal.objective, style="")
        self.update(line)
        self.display = True


class ActivityBar(Static):
    """输入区上方的实时任务状态行：spinner + 阶段文案 + 阶段/本轮耗时（空闲隐藏）。"""

    can_focus = False

    def __init__(self) -> None:
        super().__init__("", id="activity-bar")
        self.display = False

    def refresh_snapshot(self, snapshot: StatusSnapshot, *, frame: int) -> None:
        if not snapshot.active or snapshot.phase is StatusPhase.IDLE:
            if self.display:
                self.display = False
                self.update("")
            return

        line = Text(no_wrap=True, overflow="ellipsis")
        label = phase_label(snapshot.phase, snapshot.detail)
        if snapshot.phase is StatusPhase.AWAITING_APPROVAL:
            line.append("⏸ ", style="bold #d29922")
            line.append(label, style="bold #d29922")
            line.append(
                f" · 本轮 {format_elapsed(snapshot.turn_elapsed)} · 等待确认（计时已暂停）",
                style="dim",
            )
        else:
            glyph = spinner_glyph(frame, unicode=True)
            line.append(f"{glyph} ", style="bold #e5a93c")
            line.append(label, style="bold #d97757")
            line.append(
                f" {format_elapsed(snapshot.phase_elapsed)}"
                f" · 本轮 {format_elapsed(snapshot.turn_elapsed)}"
                " · Ctrl+C 中断",
                style="dim",
            )
        self.update(line)
        self.display = True


def build_slash_menu_items(
    line: str,
    settings: Settings | None,
    session: Session | None = None,
) -> list[tuple[str, str, str]]:
    """根据当前输入构造补全浮层条目：(完整替换值, 左列显示词, 右列说明)。"""
    if not line.startswith("/"):
        return []

    if " " not in line:
        items: list[tuple[str, str, str]] = []
        for cmd in SLASH_COMMANDS:
            if cmd.startswith(line):
                usage, desc = SLASH_COMMAND_DESCRIPTIONS.get(cmd, ("", ""))
                display = f"{cmd} {usage}".strip() if not line[1:] else cmd
                items.append((cmd, display, desc))
        return items

    command, _, rest = line.partition(" ")
    tokens = rest.split()
    if line.endswith(" "):
        token_prefix = ""
        prior_tokens = tokens
    else:
        token_prefix = tokens[-1] if tokens else ""
        prior_tokens = tokens[:-1]
    if prior_tokens:
        return []

    replace_prefix = line[: len(line) - len(token_prefix)]
    candidates = [
        cand
        for cand in _slash_candidates(replace_prefix, settings)
        if cand.startswith(token_prefix)
    ]
    if not candidates:
        return []

    current_model = (
        (session.model or settings.model)
        if (session is not None and settings is not None)
        else (settings.model if settings is not None else "")
    )
    current_perm = session.permission.preset_name if session is not None else ""
    options_by_id = (
        {opt.model: opt for opt in settings.model_picker}
        if settings is not None
        else {}
    )

    result: list[tuple[str, str, str]] = []
    for cand in candidates:
        full_value = replace_prefix + cand
        desc = ""
        if command == "/permission":
            desc = _PERMISSION_DESCRIPTIONS.get(cand, "")
            if cand == current_perm:
                desc = f"{desc}（当前）" if desc else "当前预设"
        elif command == "/model":
            if cand == "default":
                default_name = settings.model if settings is not None else "默认"
                desc = f"清除会话覆盖，回到全局默认（{default_name}）"
            elif cand in options_by_id:
                opt = options_by_id[cand]
                label = opt.label if opt.label != opt.model else ""
                parts = [p for p in (label, opt.description) if p]
                desc = " · ".join(parts) if parts else "配置的模型选项"
            if cand == current_model:
                desc = f"{desc}（当前）" if desc else "当前模型"
        elif command == "/goal":
            desc = _GOAL_SUBCOMMAND_DESCRIPTIONS.get(cand, "")
        elif command == "/name":
            desc = _NAME_TARGET_DESCRIPTIONS.get(cand, "")
        result.append((full_value, cand, desc))
    return result


class SlashMenu(Static):
    """输入 `/` 时停靠在输入框上方的命令与参数候选浮层。"""

    can_focus = False

    def __init__(self) -> None:
        super().__init__("", id="slash-menu")
        self.display = False

    def update_for_input(
        self,
        line: str,
        *,
        settings: Settings | None,
        session: Session | None,
        active_value: str | None = None,
        busy: bool = False,
    ) -> None:
        if busy or not line.startswith("/"):
            self.hide()
            return
        items = build_slash_menu_items(line, settings, session)
        if not items or (len(items) == 1 and items[0][0] == line):
            self.hide()
            return

        active_idx = 0
        if active_value is not None:
            for idx, (full_val, _, _) in enumerate(items):
                if full_val == active_value:
                    active_idx = idx
                    break
        else:
            for idx, (full_val, _, _) in enumerate(items):
                if full_val == line:
                    active_idx = idx
                    break

        total = len(items)
        if total <= SLASH_MENU_MAX_ROWS:
            start = 0
        else:
            start = min(
                max(0, active_idx - SLASH_MENU_MAX_ROWS // 2),
                total - SLASH_MENU_MAX_ROWS,
            )
        window = items[start : start + SLASH_MENU_MAX_ROWS]
        col_width = max(cell_len(display) for _, display, _ in window) + 3

        body = Text()
        for offset, (_, display, desc) in enumerate(window):
            idx = start + offset
            if offset > 0:
                body.append("\n")
            is_active = idx == active_idx
            marker = "▸ " if is_active else "  "
            padded = display + " " * max(1, col_width - cell_len(display))
            body.append(marker, style="bold #e5a93c" if is_active else "dim")
            body.append(
                padded,
                style="bold #e5a93c" if is_active else "bold #6cb6ff",
            )
            if desc:
                body.append(desc, style="" if is_active else "dim")
        if total > SLASH_MENU_MAX_ROWS:
            body.append(
                f"\n  … 共 {total} 项候选（按 Tab 循环选择，Enter 执行）",
                style="dim",
            )
        self.update(body)
        self.display = True

    def hide(self) -> None:
        if self.display:
            self.display = False
            self.update("")


class SlashSuggester(Suggester):
    """输入以 / 开头的命令词时，给出第一个匹配的斜杠命令幽灵提示。"""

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
    """带上下键历史、Tab 循环补全与候选通知的无框输入框。"""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("tab", "complete", "补全", show=False, priority=True),
        Binding("up", "history_previous", "上一条历史", show=False),
        Binding("down", "history_next", "下一条历史", show=False),
    ]

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        on_completion_state: Callable[[str | None], None] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(suggester=SlashSuggester(), **kwargs)
        self._settings = settings
        self._on_completion_state = on_completion_state
        self.history: list[str] = []
        self._history_index: int | None = None
        self._draft = ""
        self._completion_prefix = ""
        self._completion_candidates: list[str] = []
        self._completion_index = 0
        self._completion_last: str | None = None

    @property
    def active_completion(self) -> str | None:
        """当前正在 Tab 循环选中的完整文本（未处于循环补全时为 None）。"""
        return self._completion_last

    def _reset_completion(self) -> None:
        """清空 Tab 补全的候选与循环状态。"""
        self._completion_prefix = ""
        self._completion_candidates = []
        self._completion_index = 0
        self._completion_last = None
        if self._on_completion_state is not None:
            self._on_completion_state(None)

    def action_complete(self) -> None:
        """Tab：接受幽灵建议，或补全 / 循环当前斜杠命令与参数候选。"""
        if self.disabled:
            return
        if self.cursor_at_end and self._suggestion:
            self.action_cursor_right()
            self._reset_completion()
            return
        line = self.value
        if self._completion_last is not None and line == self._completion_last:
            if not self._completion_candidates:
                return
            self._completion_index = (
                self._completion_index + 1
            ) % len(self._completion_candidates)
        else:
            if not line.startswith("/"):
                self._reset_completion()
                return
            if " " in line:
                _, _, token = line.rpartition(" ")
                prefix = line[: len(line) - len(token)]
                all_candidates = _slash_candidates(prefix, self._settings)
                candidates = [
                    candidate
                    for candidate in all_candidates
                    if candidate.startswith(token)
                ]
            else:
                prefix = ""
                candidates = [
                    command
                    for command in SLASH_COMMANDS
                    if command.startswith(line)
                ]
            if not candidates:
                self._reset_completion()
                return
            self._completion_prefix = prefix
            self._completion_candidates = candidates
            self._completion_index = 0
        value = (
            self._completion_prefix
            + self._completion_candidates[self._completion_index]
        )
        self.value = value
        self.cursor_position = len(value)
        self._completion_last = value
        if self._on_completion_state is not None:
            self._on_completion_state(value)

    def remember(self, text: str) -> None:
        """把一条已提交输入放进历史，并重置浏览位置。"""
        if text and (not self.history or self.history[-1] != text):
            self.history.append(text)
        self._history_index = None
        self._draft = ""
        self._reset_completion()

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
        self._reset_completion()
        self.value = value
        self.cursor_position = len(value)
