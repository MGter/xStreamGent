"""TUI 控件：欢迎面板、消息块、工具轨迹、斜杠命令浮层、目标/活动状态栏与无框输入框。"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar, cast

from rich.cells import cell_len
from rich.console import Group, RenderableType
from rich.syntax import Syntax
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Click, MouseDown, MouseMove, MouseUp
from textual.message import Message
from textual.widget import Widget
from textual.widgets import Markdown, OptionList, Static, TextArea

from xsgent import __version__
from xsgent.agent.ask_tool import (
    ASK_TOOL_NAME,
    parse_ask_selected_label,
    summarize_ask_result,
)
from xsgent.agent.session import Session, is_checkpoint_message
from xsgent.agent.stats import build_metrics_snapshot
from xsgent.app import commands
from xsgent.app.commands import CompletionContext
from xsgent.app.view.display import (
    clean_user_replay_text,
)
from xsgent.app.view.display import (
    read_file_lexer as read_file_lexer,
)
from xsgent.app.view.display import (
    subagent_state as subagent_state,
)
from xsgent.app.view.display import (
    usage_line as usage_line,
)
from xsgent.app.view.slash_menu import (
    SLASH_COMMAND_DESCRIPTIONS as SLASH_COMMAND_DESCRIPTIONS,
)
from xsgent.app.view.slash_menu import (
    build_slash_menu_items as build_slash_menu_items,
)
from xsgent.app.view.slash_menu import (
    slash_suggestion as slash_suggestion,
)
from xsgent.app.view.stats_view import sparkline
from xsgent.attachments import Attachment, extract_message_parts, format_size
from xsgent.config import DEFAULT_USER_NAME, ModelPrice, Settings, model_display
from xsgent.llm import TokenUsage, ToolCall
from xsgent.render import format_count
from xsgent.status import (
    StatusPhase,
    StatusSnapshot,
    format_elapsed,
    format_rate,
    format_tokens,
    snapshot_shows_tokens,
    status_glyph,
    status_label,
)
from xsgent.tui.formatting import (
    ChangeView,
    call_brief,
    change_view,
    diff_line_style,
    looks_like_diff,
    opens_by_default,
    split_numbered_lines,
)
from xsgent.tui.theme import goal_badge, permission_badge, shorten_path

if TYPE_CHECKING:  # openai 导入较慢，只在类型检查时需要
    from openai.types.chat import ChatCompletionMessageParam

# 斜杠补全浮层一次最多展示的候选项数
SLASH_MENU_MAX_ROWS = 8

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
        self.started = ""  # 刚开始第一轮的会话：消息还没写进历史，也按“有对话”显示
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
        body = Text(no_wrap=True, overflow="ellipsis")
        # 有了对话就收成一行，把空间让给消息；模型、权限、用量在底部状态栏
        compact = bool(session.messages) or session.id == self.started
        self.set_class(compact, "compact")
        if compact:
            project = cwd.name or str(cwd)
            body.append("● ", style="#66a3ff")
            body.append(project, style="dim")
            body.append(" / ", style="dim")
            body.append(session.title or "新会话", style="bold")
            body.append(
                f"  {session.id} · {len(session.messages)} 条消息 · "
                f"{shorten_path(cwd, max_chars=36)}",
                style="dim",
            )
            self.update(body)
            return

        model = session.model or settings.model
        perm_glyph, perm_style = permission_badge(session.permission)
        named = session.user_name != DEFAULT_USER_NAME
        if resumed:
            headline = f"欢迎回来，{session.user_name}" if named else "已恢复工作区会话"
        else:
            headline = f"你好，{session.user_name}" if named else "欢迎使用 xSgent"
        body.append(f"{headline}\n\n", style="bold")

        body.append("目录  ", style="dim")
        body.append(f"{shorten_path(cwd, max_chars=72)}\n", style="#6cb6ff")
        body.append("模型  ", style="dim")
        body.append(f"{model_display(settings, model)}\n")
        body.append("权限  ", style="dim")
        body.append(f"{perm_glyph} {session.permission.describe()}", style=perm_style)
        body.append(f"  沙箱 {sandbox_text}\n", style="dim")
        body.append("会话  ", style="dim")
        body.append(session.id, style="dim")
        self.update(body)


class UserMessage(Static):
    """用户提问块：与助手消息同样的“图标 名称”行 + 附件标签 + 缩进正文，浅底色区分提问边界。"""

    can_focus = False

    def __init__(
        self,
        name: str,
        message: str,
        *,
        attachments: tuple[Attachment, ...] | list[Attachment] = (),
        image_count: int = 0,
    ) -> None:
        self.text = message  # 原文：右键菜单复制/引用/分支用
        # 对应的会话消息对象（回放时填入）；实时渲染的为 None，分支时按原文匹配
        self.message: ChatCompletionMessageParam | None = None
        # 与助手消息同一版式：图标 + 名称一行，正文另起并缩进两格
        body = Text()
        body.append("● ", style="bold #6cb6ff")
        body.append(name or "user", style="bold #6cb6ff")
        if attachments:
            for item in attachments:
                icon = "🖼" if item.kind == "image" else "📄"
                size_text = f" ({format_size(item.size)})" if item.size > 0 else ""
                body.append(f"\n  {icon} {item.name}{size_text}", style="dim #6cb6ff")
        elif image_count > 0:
            body.append(f"\n  🖼 [{image_count} 张图片]", style="dim #6cb6ff")
        lines = message.splitlines() if message else ([] if (attachments or image_count) else [""])
        for line in lines:
            body.append(f"\n  {line}")
        super().__init__(body, classes="message user")


class AssistantMessage(Vertical):
    """助手消息块：品牌星标名称行 + 左缩进对齐的可流式 Markdown 正文。"""

    can_focus = False

    def __init__(self, agent_name: str, text: str = "") -> None:
        super().__init__(classes="message assistant")
        self.agent_name = agent_name
        self.text = text  # 流式写入时累积的原文：右键菜单复制/引用/分支用
        self.message: ChatCompletionMessageParam | None = None
        self.markdown = Markdown(text)

    def compose(self) -> ComposeResult:
        yield Static(
            Text.assemble(
                ("✦ ", "bold #d97757"),
                (self.agent_name, "bold #d97757"),
                ("  ⋯", "dim"),  # 点名称行弹出操作菜单（复制/引用/分支）
            ),
            classes="assistant-name",
        )
        yield self.markdown


class SubagentRow(Static):
    """子代理面板里的一行：点击或 Enter 打开内部调用详情。"""

    can_focus = True
    DEFAULT_CSS = """
    SubagentRow { height: auto; margin-top: 1; padding: 0 1; }
    SubagentRow:hover { background: $surface; }
    SubagentRow:focus { background: $boost; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("enter", "open", "查看"),
        Binding("up", "move(-1)", "上一个", show=False),
        Binding("down", "move(1)", "下一个", show=False),
    ]

    def __init__(self, child_id: str) -> None:
        super().__init__(markup=False)
        self.child_id = child_id

    def show(self, row: dict[str, Any]) -> None:
        label, color = subagent_state(row)
        text = Text()
        text.append(f"● {label}  ", style=color)
        text.append(str(row.get("label", "")))
        if row.get("stale"):
            reason = str(row.get("stale_reason") or "").strip()
            badge = f"  [stale: {reason[:24]}]" if reason else "  [stale]"
            text.append(badge, style="#f0883e")
        text.append(f"\n{row.get('description', '')}", style="not bold")
        meta_parts: list[str] = []
        if row.get("model"):
            meta_parts.append(str(row["model"]))
        if row.get("reasoning_effort"):
            meta_parts.append(str(row["reasoning_effort"]))
        raw_wt = row.get("worktree")
        wt_info = raw_wt if isinstance(raw_wt, dict) else {}
        wt_id = row.get("worktree_id") or wt_info.get("id")
        if wt_id:
            wt_state = row.get("worktree_state")
            meta_parts.append(f"wt:{wt_id}({wt_state})" if wt_state else f"wt:{wt_id}")
        if row.get("task_id"):
            meta_parts.append(f"task:{row['task_id']}")
        sig_out = int(row.get("signals_emitted") or 0)
        sig_in = int(row.get("signals_received") or 0)
        if sig_out or sig_in:
            meta_parts.append(f"↑{sig_out} ↓{sig_in}")
        if row.get("status") == "running" and isinstance(row.get("started_mono"), int | float):
            meta_parts.append(f"{max(0, int(time.monotonic() - float(row['started_mono'])))}s")
        usage = row.get("usage")
        if isinstance(usage, dict):
            meta_parts.append(f"{usage.get('total_tokens', 0)} tokens")
        if meta_parts:
            text.append(f"\n{' · '.join(meta_parts)}", style="dim")
        if row.get("error"):
            text.append(f"\n{row['error']}", style="#f85149")
        if self.content != text:
            self.update(text)

    def on_click(self, event: Click) -> None:
        event.stop()
        self.action_open()

    def action_open(self) -> None:
        self.post_message(SubagentPanel.Open(self.child_id))

    def action_move(self, step: int) -> None:
        rows = list(self.parent.query_children(SubagentRow)) if self.parent else []
        index = rows.index(self) + step if self in rows else 0
        if 0 <= index < len(rows):
            rows[index].focus()
            rows[index].scroll_visible()


class SubagentPanel(VerticalScroll):
    DEFAULT_CSS = """
    SubagentPanel {
        display: none; width: 1fr; height: 1fr; border: round $panel; padding: 0 1;
        border-title-color: $text-muted;
    }
    SubagentPanel:focus { border: round $primary; }
    SubagentPanel:focus-within { border: round $primary; }
    SubagentPanel > #agents-summary { height: auto; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        ("escape", "close", "关闭"),
        Binding("down", "first", "选择", show=False),
        Binding("enter", "first", "选择", show=False),
    ]

    class Open(Message):
        """请求打开某个子代理的内部调用详情。"""

        def __init__(self, child_id: str) -> None:
            super().__init__()
            self.child_id = child_id

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._rows: dict[str, SubagentRow] = {}

    def compose(self) -> ComposeResult:
        yield Static(markup=False, id="agents-summary")

    async def action_close(self) -> None:
        await self.run_action("app.explore('agents')")

    def action_first(self) -> None:
        rows = list(self.query_children(SubagentRow))
        if rows:
            rows[0].focus()

    def show_session(self, session: Session) -> None:
        records = session.subagents
        running = sum(row.get("status") == "running" for row in records.values())
        text = Text(f"子代理 · {running} 运行中 / 共 {len(records)}", style="bold")
        if records:
            text.append("   点击或 Enter 查看内部调用", style="dim not bold")
        else:
            text.append("\n\n当前会话暂无子代理任务", style="dim")
        summary = self.query_one("#agents-summary", Static)
        if summary.content != text:
            summary.update(text)
        for child_id in [key for key in self._rows if key not in records]:
            self._rows.pop(child_id).remove()
        for child_id, row in records.items():  # 新记录插到标题下方：最新的在最上
            widget = self._rows.get(child_id)
            if widget is None:
                widget = self._rows[child_id] = SubagentRow(child_id)
                widget.show(row)
                self.mount(widget, after=summary)
            else:
                widget.show(row)


def _bar_segments(segments: list[tuple[int, str, str]], *, width: int = 26) -> Text:
    """把多段数值拼成带颜色的定宽堆叠条（最大余数法）。"""
    total = sum(max(0, count) for count, _, _ in segments)
    bar = Text()
    if total <= 0:
        bar.append("·" * width, style="dim")
        return bar
    cleaned = [(max(0, count), glyph, style) for count, glyph, style in segments]
    raw = [width * count / total for count, _, _ in cleaned]
    floors = [int(x) for x in raw]
    remainder = width - sum(floors)
    order = sorted(range(len(cleaned)), key=lambda i: raw[i] - floors[i], reverse=True)
    for idx in order[:remainder]:
        if cleaned[idx][0] > 0:
            floors[idx] += 1
    filled = 0
    for (_, glyph, style), count in zip(cleaned, floors, strict=True):
        if count > 0:
            bar.append(glyph * count, style=style)
            filled += count
    if filled < width:
        bar.append("·" * (width - filled), style="dim")
    return bar


def _cache_color(rate: float | None) -> str:
    if rate is None:
        return "dim"
    if rate >= 0.7:
        return "#3fb950"
    if rate >= 0.4:
        return "#d29922"
    return "#f85149"


class MetricsPanel(VerticalScroll):
    """右侧可视化统计面板：用量构成、tok/s 吞吐走势、缓存命中率仪表与逐次调用明细。"""

    DEFAULT_CSS = """
    MetricsPanel {
        display: none; width: 1fr; height: 1fr; border: round $panel; padding: 0 1;
        border-title-color: $text-muted;
    }
    MetricsPanel:focus { border: round $primary; }
    MetricsPanel:focus-within { border: round $primary; }
    MetricsPanel > #metrics-body { height: auto; }
    """
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("escape", "close", "关闭", show=False),
    ]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._last_signature: tuple[Any, ...] = ()

    def compose(self) -> ComposeResult:
        yield Static(markup=False, id="metrics-body")

    async def action_close(self) -> None:
        await self.run_action("app.explore('metrics')")

    def show_session(
        self,
        session: Session,
        *,
        max_context_tokens: int | None = None,
        price: ModelPrice | None = None,
        live_tok_per_s: float = 0.0,
    ) -> None:
        """刷新统计面板内容（数据未变化时跳过重绘）。"""
        sig = (
            session.id,
            session.usage,
            session.subagent_usage,
            len(session.usage_history),
            session.compaction_count,
            max_context_tokens,
            round(live_tok_per_s, 1),
        )
        if sig == self._last_signature:
            return
        self._last_signature = sig
        snap = build_metrics_snapshot(
            session,
            max_context_tokens=max_context_tokens,
            price=price,
        )
        body = self._render_metrics(snap, live_tok_per_s=live_tok_per_s)
        self.query_one("#metrics-body", Static).update(body)

    @staticmethod
    def _render_metrics(snap: dict[str, Any], *, live_tok_per_s: float = 0.0) -> Text:
        u = snap["usage"]
        c = snap["cache"]
        s = snap["speed"]
        ctx = snap["context"]
        series = snap["series"]

        text = Text()
        text.append("用量 · tok/s · 缓存可视化", style="bold")
        text.append(f"  （{s['requestCount']} 次请求）", style="dim")

        # 1. 用量构成堆叠条
        text.append("\n\n用量总览  ", style="bold #6cb6ff")
        text.append(f"{format_count(u['total'])} tokens", style="bold")
        if u["subagentTotal"] > 0:
            text.append(
                f" + 子代理 {format_count(u['subagentTotal'])} = {format_count(u['grandTotal'])}",
                style="dim",
            )
        text.append("\n  [")
        text.append_text(
            _bar_segments(
                [
                    (u["cached"], "█", "#3fb950"),
                    (u["uncached"], "▓", "#6cb6ff"),
                    (u["reasoning"], "▒", "#bc8cff"),
                    (u["visible"], "░", "#d97757"),
                ],
                width=26,
            )
        )
        text.append("]\n  ")
        text.append("█", style="#3fb950")
        text.append(f" 缓存 {format_count(u['cached'])}  ", style="dim")
        text.append("▓", style="#6cb6ff")
        text.append(f" 新输入 {format_count(u['uncached'])}  ", style="dim")
        if u["reasoning"] > 0:
            text.append("▒", style="#bc8cff")
            text.append(f" 思考 {format_count(u['reasoning'])}  ", style="dim")
        text.append("░", style="#d97757")
        text.append(f" 输出 {format_count(u['visible'])}", style="dim")
        if snap["cost"] is not None:
            cost_info = snap["cost"]
            text.append(f"\n  费用 {cost_info['formatted']}", style="#e5a93c")
            if cost_info["saved"] > 0:
                text.append(f"（缓存省 ${cost_info['saved']:.5f}）", style="#3fb950")

        # 2. 缓存命中仪表与走势
        rate = c["hitRate"]
        color = _cache_color(rate)
        text.append("\n\n缓存命中  ", style="bold #3fb950")
        text.append(f"{rate:.1%}" if rate is not None else "—", style=f"bold {color}")
        text.append("\n  [")
        text.append_text(
            _bar_segments(
                [(u["cached"], "█", color), (u["uncached"], "·", "dim")],
                width=26,
            )
        )
        text.append("]")
        cache_series = [row["cacheRate"] for row in series]
        if len(cache_series) >= 2:
            text.append("\n  走势 ", style="dim")
            text.append(
                sparkline(cache_series, max_width=24, fixed_range=(0.0, 1.0)),
                style=color,
            )

        # 3. 速率 tok/s 与 TTFT
        text.append("\n\n生成速率  ", style="bold #d97757")
        if live_tok_per_s > 0:
            text.append(f"⚡ {format_rate(live_tok_per_s)}（实时）", style="bold #e5a93c")
        elif s["latestTokPerSec"] is not None:
            text.append(format_rate(s["latestTokPerSec"]), style="bold #d97757")
        else:
            text.append("—", style="dim")
        if s["avgTokPerSec"] is not None:
            text.append(
                f"\n  均值 {format_rate(s['avgTokPerSec'])}"
                f" · 峰值 {format_rate(s['peakTokPerSec'])}",
                style="dim",
            )
            if s["avgTtftMs"] is not None:
                text.append(f"\n  平均首字 {s['avgTtftMs']}ms", style="dim")
                if s["p95TtftMs"] is not None:
                    text.append(f" · P95 {s['p95TtftMs']}ms", style="dim")
            speed_series = [row["tokPerSec"] for row in series]
            if len(speed_series) >= 2:
                text.append("\n  走势 ", style="dim")
                text.append(sparkline(speed_series, max_width=24), style="#d97757")
        else:
            text.append("\n  发送一轮对话后自动记录 tok/s 与首字延迟", style="dim")

        # 4. 上下文窗口占用
        if ctx["max"] and ctx["ratio"] is not None:
            ratio = ctx["ratio"]
            ctx_color = "#f85149" if ratio >= 0.8 else "#d29922" if ratio >= 0.6 else "#6cb6ff"
            text.append("\n\n上下文窗口  ", style="bold #6cb6ff")
            text.append(f"{ratio:.1%}", style=f"bold {ctx_color}")
            text.append(
                f"（{format_count(ctx['current'])} / {format_count(ctx['max'])}）",
                style="dim",
            )
            text.append("\n  [")
            used_clamped = min(ctx["current"], ctx["max"])
            text.append_text(
                _bar_segments(
                    [(used_clamped, "█", ctx_color), (ctx["max"] - used_clamped, "·", "dim")],
                    width=26,
                )
            )
            text.append("]")
            if ctx["compactions"]:
                text.append(f"  已压缩 {ctx['compactions']} 次", style="dim")

        # 5. 最近请求明细
        if series:
            text.append("\n\n最近请求  ", style="bold")
            text.append("#  输入(缓存)   输出    速率", style="dim")
            for row in series[-8:]:
                cr = f"{row['cacheRate']:.0%}" if row["cacheRate"] is not None else "—"
                spd = format_rate(row["tokPerSec"]) if row["tokPerSec"] is not None else "—"
                text.append(
                    f"\n  #{row['index']:<2} {format_count(row['prompt']):>5}({cr:>3}) "
                    f"↓{format_count(row['completion']):>5}  {spd}",
                    style="dim",
                )

        # 6. 前缀缓存诊断
        if c["breaks"]:
            text.append("\n\n缓存变动：", style="bold #d29922")
            for note in c["breaks"][-3:]:
                text.append(f"\n  • {note}", style="dim")
        return text


def transcript_widgets(
    message: ChatCompletionMessageParam,
    pending_calls: dict[str, ToolResultBlock],
    *,
    user_name: str,
    agent_name: str,
    running: bool = False,
) -> list[Widget]:
    """把一条历史消息转成对话区控件；工具结果回填到 pending_calls 里对应的调用行。

    running=True 时还没拿到结果的工具调用显示为执行中（实时查看子代理用）。
    """
    data = cast(dict[str, Any], message)
    role = data.get("role")
    content = data.get("content")
    text = content if isinstance(content, str) else ""
    widgets: list[Widget] = []
    if role == "user":
        if is_checkpoint_message(message):
            widgets.append(SystemLine("（更早的对话已压缩为检查点摘要）"))
        else:
            plain, images = extract_message_parts(content)
            if plain or images:
                display_text, is_sys_note = clean_user_replay_text(plain)
                if is_sys_note and not images:
                    widgets.append(SystemLine(display_text))
                else:
                    user_widget = UserMessage(user_name, display_text, image_count=len(images))
                    user_widget.message = message
                    widgets.append(user_widget)
    elif role == "assistant":
        if text:
            assistant_widget = AssistantMessage(agent_name, text)
            assistant_widget.message = message
            widgets.append(assistant_widget)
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
            line = ToolResultBlock(call, status="running" if running else "done")
            if call.id:
                pending_calls[call.id] = line
            widgets.append(line)
    elif role == "tool":
        matched = pending_calls.pop(str(data.get("tool_call_id", "")), None)
        if matched is not None:
            matched.mark_finished(text)
        else:
            line = ToolResultBlock(None)
            line.mark_finished(text)
            widgets.append(line)
    return widgets


class ToolResultBlock(Static):
    """每次调用只占一行，结果原地更新，详情按需渲染。"""

    def __init__(self, call: ToolCall | None, *, status: str = "done") -> None:
        self._call = call
        self._result: str | None = None
        self._expanded = False
        self._full = False  # 是否显示完整改动（Ctrl+O 全展开时不受默认行数上限限制）
        self._status = status
        self._elapsed: float | None = None
        self._change: ChangeView | None = None
        super().__init__(self._summary(), classes="message tool-call")

    @property
    def expandable(self) -> bool:
        """是否有被折叠的详情可以展开。"""
        if self._result is None:
            return False
        if self._call is not None and self._call.name == ASK_TOOL_NAME:
            return True  # 提问行展开后能看完整题面、选项与回答
        if self._change is not None:
            return True
        return len(self._result.splitlines()) > 1

    @property
    def is_expanded(self) -> bool:
        return self._expanded and self._result is not None

    def set_transcript_expanded(self, expanded: bool) -> None:
        """Ctrl+O 全展开/全收起时由 App 调用。"""
        if not self.expandable:
            return
        self._expanded = expanded
        self._full = expanded
        self.set_class(self._expanded, "expanded")
        self._refresh_view()

    def mark_finished(self, result: str, *, elapsed: float | None = None) -> None:
        self._result = result
        self._status = "error" if result.startswith("错误：") else "success"
        self._elapsed = elapsed
        self._change = change_view(self._call, result)
        # 改文件的调用默认展开增删；对话处于 Ctrl+O 全展开状态时新结果也直接展开
        try:
            force = bool(getattr(self.app, "transcript_expanded", False))
        except Exception:  # 还没挂载（回放历史时）没有 app
            force = False
        self._expanded = self._change is not None or force
        self._full = force
        self.set_class(self._expanded, "expanded")
        self._refresh_view()

    def _refresh_view(self) -> None:
        if self._expanded and self._result is not None:
            self.update(Group(self._summary(), self._details(self._result)))
        else:
            self.update(self._summary())

    def _expand_key(self) -> str:
        """当前「展开/收起」快捷键的显示名（可在设置里改键）。"""
        try:
            label = getattr(self.app, "key_label", None)
            return str(label("expand")) if callable(label) else "Ctrl+O"
        except Exception:
            return "Ctrl+O"

    def _hidden_lines(self) -> int:
        if self._result is None:
            return 0
        if self._change is not None:
            return self._change.hidden_lines if self._change.truncated else 0
        return max(0, len(self._result.splitlines()) - 1)

    def _summary(self) -> Text:
        if self._call is not None and self._call.name == ASK_TOOL_NAME:
            return self._ask_summary()
        colors = {"running": "#d29922", "error": "#f85149", "success": "#3fb950"}
        color = colors.get(self._status, "#6cb6ff")
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append("◐ " if self._status == "running" else "● ", style=color)
        name = self._call.name if self._call else "工具结果"
        line.append(name, style="bold")
        hidden = self._hidden_lines()
        if self._call and (args := call_brief(self._call, max_chars=60)):
            line.append(f" {args}")
        if self._elapsed is not None and self._elapsed >= 0.05:
            line.append(f"  {format_elapsed(self._elapsed, precise=True)}", style="dim")
        if self._change is not None:
            line.append(f"  +{self._change.added}", style="#3fb950")
            line.append(f" -{self._change.removed}", style="#f85149")
            if self._change.new_file:
                line.append(" 新文件", style="dim")
        # 收起时先写还有多少行、按什么键展开，再写结果首行：窄屏截断时提示仍然看得到
        if self._expanded and self._change is None:
            line.append("  [点击收起]", style="dim")
        if hidden > 0 and not self._full:
            line.append(f"  … +{hidden} 行 ({self._expand_key()} 展开)", style="dim")
        if self._result is not None and self._change is None and not self._expanded:
            first = self._result[:200].strip().splitlines()
            style = color if self._status == "error" else "dim"
            line.append("  · " + (first[0] if first else "（空输出）"), style=style)
        return line

    def on_click(self, event: Click) -> None:
        if self._result is None:
            return
        event.stop()
        self._expanded = not self._expanded
        self._full = self._expanded
        self.set_class(self._expanded, "expanded")
        self._refresh_view()

    def _details(self, result: str) -> RenderableType:
        if self._call is not None and self._call.name == ASK_TOOL_NAME:
            return self._ask_details(result)
        if self._change is not None:
            return change_text(self._change, full=self._full, expand_key=self._expand_key())
        is_error = result.startswith("错误：")
        is_diff = not is_error and looks_like_diff(result)
        lexer = None if (is_error or is_diff) else read_file_lexer(self._call)
        if lexer is not None:
            # read_file 输出自带行号：拆出来交给 Syntax 自己画行号，避免行号被当成代码着色
            numbered = split_numbered_lines(result)
            header, code, start = numbered if numbered is not None else ("", result, 1)
            syntax = Syntax(
                code,
                lexer,
                theme="monokai" if self.app.current_theme.dark else "friendly",
                line_numbers=numbered is not None,
                start_line=start,
                word_wrap=True,
                background_color="default",
            )
            return Group(Text(header, style="dim"), syntax) if header else syntax

        if is_diff:
            body = Text()
            for index, line in enumerate(result.splitlines() or [""]):
                body.append("⎿ " if index == 0 else "\n│ ", style="dim")
                body.append(line, style=diff_line_style(line) or "dim")
            return body

        rail_style = "#f85149" if is_error else "dim"
        text_style = "#f85149" if is_error else "dim"
        lines = result.splitlines() or ["（空输出）"]
        body = Text()
        body.append("⎿ ", style=rail_style)
        body.append(lines[0], style=text_style)
        for continuation in lines[1:]:
            body.append("\n│ ", style=rail_style)
            body.append(continuation, style=text_style)
        return body

    def _ask_args(self) -> dict[str, Any]:
        """解析 ask_user 调用参数；失败时返回空字典。"""
        if self._call is None:
            return {}
        try:
            parsed = json.loads(self._call.arguments or "{}")
        except (json.JSONDecodeError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _ask_answer_summary(result: str | None) -> str:
        """把 ask_user 的工具结果压成短回答摘要。"""
        return summarize_ask_result(result)

    def _ask_summary(self) -> Text:
        """提问行：❓ 题目标题 → 回答摘要，展开后看完整选项与回答。"""
        args = self._ask_args()
        header = str(args.get("header") or "").strip()
        question = str(args.get("question") or "").strip()
        title = header or question or "提问"
        colors = {"running": "#d29922", "error": "#f85149", "success": "#3fb950"}
        color = colors.get(self._status, "#6cb6ff")
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append("◐ " if self._status == "running" else "❓ ", style=color)
        line.append("提问", style="bold")
        line.append(f" · {title}")
        if self._result is not None:
            answer = self._ask_answer_summary(self._result)
            if answer:
                style = color if self._status == "error" else "dim"
                line.append(f" → {answer}", style=style)
        elif self._status == "running":
            line.append(" · 等待回答", style="dim")
        if self._elapsed is not None and self._elapsed >= 0.05:
            line.append(f"  {format_elapsed(self._elapsed, precise=True)}", style="dim")
        if self._result is not None:
            line.append("  [点击收起]" if self._expanded else "  [点击展开]", style="dim")
        return line

    def _ask_details(self, result: str) -> RenderableType:
        """提问行展开态：完整题面、选项（标注推荐与最终选中项，未选项 dim）与最终回答。"""
        args = self._ask_args()
        body = Text()
        header = str(args.get("header") or "").strip()
        question = str(args.get("question") or "").strip()
        if header:
            body.append(f"❓ {header}\n", style="bold #6cb6ff")
        body.append(question or "（无题面）", style="bold")
        options = args.get("options")
        selected_label = parse_ask_selected_label(result)
        has_selected = bool(
            selected_label
            and isinstance(options, list)
            and any(
                isinstance(opt, dict) and str(opt.get("label") or "").strip() == selected_label
                for opt in options
            )
        )
        if isinstance(options, list) and options:
            body.append("\n选项：", style="dim")
            for index, option in enumerate(options, start=1):
                if not isinstance(option, dict):
                    continue
                label = str(option.get("label") or "").strip()
                recommended = option.get("recommended") is True
                description = str(option.get("description") or "").strip()
                chosen = has_selected and label == selected_label
                if chosen:
                    body.append(f"\n  ✓ {index}. {label}", style="bold #3fb950")
                elif has_selected:
                    body.append(f"\n    {index}. {label}", style="dim")
                else:
                    body.append(f"\n  {index}. {label}", style="bold" if recommended else "")
                if recommended:
                    body.append(
                        "  ✦ 推荐",
                        style="dim" if (has_selected and not chosen) else "bold #d29922",
                    )
                if description:
                    body.append(f" — {description}", style="dim")
        body.append("\n回答：", style="dim")
        lines = result.splitlines() or ["（空）"]
        error = result.startswith("错误：")
        body.append(lines[0], style="#f85149" if error else "")
        for extra in lines[1:]:
            body.append(f"\n  {extra}", style="dim")
        return body


def change_text(change: ChangeView, *, full: bool = False, expand_key: str = "Ctrl+O") -> Text:
    """改文件的增删：按 diff 着色，左侧竖线与其他工具结果一致。"""
    lines = change.full_lines if full and change.full_lines else change.lines
    body = Text()
    for index, line in enumerate(lines or ("（无改动）",)):
        body.append("⎿ " if index == 0 else "\n│ ", style="dim")
        body.append(line, style=diff_line_style(line) or "dim")
    if change.truncated and not full:
        if change.hidden_lines > 0:
            body.append(f"\n│ … 还有 {change.hidden_lines} 行（{expand_key} 展开）", style="dim")
        else:
            body.append("\n│ …（只显示开头；完整改动见调用参数或 Git 面板）", style="dim")
    return body


class UsageFooter(Static):
    """单行回合元数据脚注：耗时、速率、本次输入/输出/缓存/合计、累计 Token 与当前模型。"""

    can_focus = False

    def __init__(
        self,
        turn_usage: TokenUsage,
        total_usage: TokenUsage,
        *,
        model: str = "",
        permission: str = "",
        elapsed: float | None = None,
        tok_per_s: float | None = None,
    ) -> None:
        self._turn_usage = turn_usage
        self._total_usage = total_usage
        self._model = model
        self._permission = permission
        self._elapsed = elapsed
        self._tok_per_s = tok_per_s
        super().__init__(self._build_line(), classes="message usage")

    def set_elapsed(self, elapsed: float) -> None:
        """回合收尾时补上本轮主动耗时。"""
        self._elapsed = elapsed
        self.update(self._build_line())

    def _build_line(self) -> Text:
        line = usage_line(
            self._turn_usage,
            self._total_usage,
            model=self._model,
            permission=self._permission,
            elapsed=self._elapsed,
            tok_per_s=self._tok_per_s,
        )
        return Text(f"✻ {line}", style="dim")


class TranscriptScroll(VerticalScroll):
    """对话区：停在底部时跟随新内容；往上翻看后停止跟随，由“回到最新”条带回来（同 Claude Code）。"""

    class FollowChanged(Message):
        def __init__(self, scroll: TranscriptScroll, following: bool) -> None:
            super().__init__()
            self.scroll = scroll
            self.following = following

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.following = True

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        # 只有滚动位置变了才重新判断：内容变长而位置不动时保持原来的跟随状态
        following = new_value >= self.max_scroll_y - 1
        if following != self.following:
            self.following = following
            self.post_message(self.FollowChanged(self, following))


class JumpToLatest(Static):
    """往上翻看时出现在对话区底部的一行：点击回到最新内容。"""

    DEFAULT_CSS = """
    JumpToLatest {
        display: none;
        width: 1fr;
        height: 1;
        content-align: center middle;
        background: $boost;
        color: $accent;
        text-style: bold;
    }
    JumpToLatest:hover { background: $primary 30%; }
    """

    def __init__(self) -> None:
        super().__init__(id="jump-latest", markup=False)
        self.unseen = 0

    def show(self, *, visible: bool, unseen: int | None = None) -> None:
        if unseen is not None:
            self.unseen = unseen
        self.display = visible
        more = f" · {self.unseen} 条新内容" if self.unseen else ""
        self.update(f"↓ 回到最新{more}（点击，或 Ctrl+End）")

    def on_click(self, event: Click) -> None:
        event.stop()
        self.post_message(self.Pressed())

    class Pressed(Message):
        pass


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
        self,
        message: str,
        *,
        kind: str = "info",
        style: str | None = None,
        folded: bool = False,
    ) -> None:
        text_style = style if style is not None else self.STYLES.get(kind, "dim")
        prefix = self.PREFIXES.get(kind, "◈ ")
        self._message = message
        multiline = "\n" in message
        default_open = opens_by_default(message, folded=folded)
        show_fold_hint = multiline and not default_open
        first, _, rest = message.partition("\n")
        if show_fold_hint:
            details_text = Text("▾ " + prefix + first, style=text_style)
            details_text.append("  [点击收起]", style="dim")
            details_text.append("\n" + rest, style=text_style)
            summary_text = Text(
                "▸ " + prefix + first,
                style=text_style,
                no_wrap=True,
                overflow="ellipsis",
            )
            summary_text.append("  [点击展开]", style="dim")
            self._details = details_text
            self._summary = summary_text
        else:
            self._details = Text("▾ " + prefix + message, style=text_style)
            self._summary = Text(
                "▸ " + prefix + first,
                style=text_style,
                no_wrap=True,
                overflow="ellipsis",
            )
        self._expanded = multiline and default_open
        super().__init__(
            self._details if self._expanded else self._summary,
            classes=f"message system {kind}" + (" expanded" if self._expanded else ""),
        )

    @property
    def expandable(self) -> bool:
        return "\n" in self._message

    @property
    def is_expanded(self) -> bool:
        return not self.expandable or self._expanded

    def set_transcript_expanded(self, expanded: bool) -> None:
        """Ctrl+O 全展开/全收起时由 App 调用。"""
        if not self.expandable:
            return
        self._expanded = expanded
        self.set_class(expanded, "expanded")
        self.update(self._details if expanded else self._summary)

    def on_click(self, event: Click) -> None:
        event.stop()
        self._expanded = not self._expanded
        self.set_class(self._expanded, "expanded")
        self.update(self._details if self._expanded else self._summary)


class ResizeHandle(Static):
    """btop 风格的可拖动分隔线。"""

    DEFAULT_CSS = """
    ResizeHandle {
        width: 1; height: 1fr; background: $background; color: $text-muted;
        content-align: center middle;
    }
    ResizeHandle:hover { background: $primary; color: $background; }
    """

    def __init__(
        self, target: str, *, side: str = "left", minimum: int = 18, id: str | None = None
    ) -> None:
        super().__init__("⋮", markup=False, id=id)
        self.target = target
        self.side = side
        self.minimum = minimum
        self._dragging = False

    def on_mouse_down(self, event: MouseDown) -> None:
        self._dragging = True
        self.capture_mouse()
        event.stop()

    def on_mouse_move(self, event: MouseMove) -> None:
        if not self._dragging:
            return
        self.resize_to(event.screen_x)
        event.stop()

    def on_mouse_up(self, event: MouseUp) -> None:
        self._dragging = False
        self.release_mouse()
        save = getattr(self.app, "_save_workspace_state", None)
        if callable(save):
            save()
        event.stop()

    def resize_to(self, screen_x: int) -> None:
        """按容器边界计算尺寸，保持右侧面板贴住最右边。"""
        main = self.app.query_one("#main")
        session = self.app.query_one("#session-pane")
        chat = self.app.query_one("#center")
        right = self.app.query_one("#right")
        target = self.app.query_one(self.target)
        container = main.region
        handles = [
            child for child in main.children if isinstance(child, ResizeHandle) and child.display
        ]
        reserved = len(handles)
        chat_min = 24
        right_min = 20
        if self.side == "left":
            other = chat_min if chat.display else 0
            if right.display:
                other += right.region.width if chat.display else right_min
            max_width = max(self.minimum, container.width - other - reserved)
            width = max(self.minimum, min(screen_x - container.x, max_width))
            target.styles.width = width
            key = "session-pane"
        else:
            other = chat_min if chat.display else 0
            if session.display:
                other += session.region.width
            max_width = max(self.minimum, container.width - other - reserved)
            width = max(self.minimum, min(container.right - (screen_x + 1), max_width))
            target.styles.width = width
            key = "right"
        cast(Any, self.app)._panel_widths[key] = width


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
        budget_part = f"/{format_count(goal.token_budget)}" if goal.token_budget is not None else ""
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(f"{glyph} 目标 ({goal.status.value})", style=badge_style)
        line.append(
            f" · {goal.rounds}/{max_rounds} 轮 · 用量 {used}{budget_part} · ",
            style="dim",
        )
        line.append(goal.objective, style="")
        self.update(line)
        self.display = True


class SuggestionBar(Static):
    """输入区上方的下一问建议（每行一条）；点击填入输入框，空输入时 Tab 依次填入。"""

    can_focus = False

    class Picked(Message):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    def __init__(self) -> None:
        super().__init__("", id="suggestion-bar")
        self.suggestions: list[str] = []
        self.display = False

    def show_pending(self) -> None:
        self.suggestions = []
        self.update(Text("✦ 正在生成下一问建议…", style="dim italic"))
        self.display = True

    def set_suggestions(self, suggestions: list[str], *, active: str | None = None) -> None:
        self.suggestions = list(suggestions)
        if not self.suggestions:
            self.clear_suggestions()
            return
        lines: list[Text] = []
        for index, text in enumerate(self.suggestions):
            line = Text(no_wrap=True, overflow="ellipsis")
            selected = text == active
            line.append("✦ " if index == 0 else "  ", style="#e5a93c")
            line.append(f"{index + 1}. ", style="bold #e5a93c" if selected else "dim")
            line.append(text, style="bold" if selected else "")
            if index == 0:
                line.append("  · Tab 填入 / 点击选择", style="dim")
            lines.append(line)
        self.update(Text("\n").join(lines))
        self.display = True

    def clear_suggestions(self) -> None:
        self.suggestions = []
        self.update("")
        self.display = False

    def on_click(self, event: Click) -> None:
        index = event.y
        if 0 <= index < len(self.suggestions):
            event.stop()
            self.post_message(self.Picked(self.suggestions[index]))


class _StagedAction(Static):
    """暂存条右侧的单个可点击按钮（↑ 直接插入 / ✎ 放回编辑 / ✕ 删除）。"""

    can_focus = False

    def __init__(self, label: str, item_id: str, action: str, tooltip: str, classes: str) -> None:
        super().__init__(label, classes=f"staged-action {classes}", markup=False)
        self._item_id = item_id
        self._action = action
        self.tooltip = tooltip

    def on_click(self, event: Click) -> None:
        event.stop()
        bar = self.parent
        while bar is not None and not isinstance(bar, StagedBar):
            bar = bar.parent
        if bar is not None:
            bar.post_message(StagedBar.Triggered(self._item_id, self._action))


class _AttachChip(Static):
    """单个待发送附件标签，避免动态重建时出现 Textual DuplicateIds。"""

    def __init__(self, index: int, label: str, *, tooltip: str = "") -> None:
        super().__init__(label, markup=False, classes="attach-chip")
        self.attachment_index = index
        if tooltip:
            self.tooltip = tooltip


class AttachmentBar(Horizontal):
    """聊天输入框上方的附件栏：常驻 [↑ 上传] 按钮与待发送的图片/文件标签。"""

    can_focus = False

    DEFAULT_CSS = """
    AttachmentBar {
        height: auto;
        min-height: 1;
        margin: 0 2;
        padding: 0;
        align: left middle;
    }
    AttachmentBar #composer-upload-btn {
        width: auto;
        height: 1;
        padding: 0 1;
        background: $boost;
        color: $primary;
        text-style: bold;
    }
    AttachmentBar #composer-upload-btn:hover {
        background: $primary;
        color: $background;
    }
    AttachmentBar .attach-chip {
        width: auto;
        height: 1;
        padding: 0 1;
        margin-left: 1;
        background: $surface;
        color: $foreground;
    }
    AttachmentBar .attach-chip:hover {
        background: $boost;
        color: $error;
    }
    AttachmentBar .attach-vision-warn {
        width: auto;
        height: 1;
        margin-left: 1;
        color: $warning;
    }
    """

    class UploadRequested(Message):
        """用户点击了输入框上方的上传按钮。"""

    class RemoveRequested(Message):
        """用户点击某个待发送附件标签以移除它。"""

        def __init__(self, index: int) -> None:
            super().__init__()
            self.index = index

    def __init__(self) -> None:
        super().__init__(id="attachment-bar")
        self._signature: tuple[tuple[str, ...], bool | None] | None = None

    def compose(self) -> ComposeResult:
        btn = Static("↑ 上传图片/文件", markup=False, id="composer-upload-btn")
        btn.tooltip = "选择或输入本机图片/文件路径附加到下一条消息"
        yield btn

    def refresh_attachments(
        self,
        attachments: list[Attachment],
        *,
        vision: bool | None = None,
    ) -> None:
        names = tuple(item.summary() for item in attachments)
        sig = (names, vision)
        if sig == self._signature:
            return
        self._signature = sig
        for child in list(self.children):
            if child.id != "composer-upload-btn":
                child.remove()
        for index, item in enumerate(attachments):
            icon = "🖼" if item.kind == "image" else "📄"
            chip = _AttachChip(
                index,
                f"{icon} {item.name} ×",
                tooltip=f"{item.summary()}（点击移除）",
            )
            self.mount(chip)
        has_image = any(item.kind == "image" for item in attachments)
        if has_image and vision is False:
            self.mount(
                Static(
                    "⚠ 当前模型不支持识图，发送时将降级为文字占位",
                    markup=False,
                    classes="attach-vision-warn",
                )
            )

    def on_click(self, event: Click) -> None:
        widget = event.widget
        if widget is None:
            return
        if widget.id == "composer-upload-btn":
            event.stop()
            self.post_message(self.UploadRequested())
        elif isinstance(widget, _AttachChip):
            event.stop()
            self.post_message(self.RemoveRequested(widget.attachment_index))


class StagedBar(Vertical):
    """输入区上方的暂存区：运行中发送的消息暂存于此，本轮正常结束后自动提交。"""

    can_focus = False

    DEFAULT_CSS = """
    StagedBar {
        height: auto;
        max-height: 7;
        margin: 0 2;
        padding: 0 1;
        background: $surface;
        border: round $panel;
    }
    StagedBar .staged-header {
        height: 1;
        color: $text-muted;
    }
    StagedBar .staged-row {
        height: 1;
    }
    StagedBar .staged-text {
        width: 1fr;
        height: 1;
    }
    StagedBar .staged-action {
        width: auto;
        height: 1;
        padding: 0 1;
        margin-left: 1;
        color: $text-muted;
    }
    StagedBar .staged-action:hover {
        background: $boost;
        color: $foreground;
    }
    StagedBar .staged-action.inject {
        color: $primary;
        text-style: bold;
    }
    StagedBar .staged-action.remove:hover {
        color: $error;
    }
    """

    class Triggered(Message):
        def __init__(self, item_id: str, action: str) -> None:
            super().__init__()
            self.item_id = item_id
            self.action = action

    def __init__(self) -> None:
        super().__init__(id="staged-bar")
        self._signature: tuple[bool, tuple[tuple[str, str], ...]] | None = None
        self.display = False

    def refresh_items(self, items: list[tuple[str, str]], *, running: bool) -> None:
        """按 (id, text) 列表刷新暂存区；内容未变化时跳过重建。"""
        signature = (running, tuple(items))
        if signature == self._signature:
            return
        self._signature = signature
        self.remove_children()
        if not items:
            self.display = False
            return
        self.display = True
        hint = "本轮结束后自动发送 · 点 ↑ 立即插入" if running else "可编辑、删除或点 ↑ 立即发送"
        header = Text(no_wrap=True, overflow="ellipsis")
        header.append(f"▣ 暂存区 ({len(items)})", style="bold #e5a93c")
        header.append(f"  {hint}", style="dim")
        self.mount(Static(header, classes="staged-header"))
        inject_tip = "直接插入当前回合（下一次模型请求前送达）" if running else "立即发送为新回合"
        for index, (item_id, text) in enumerate(items, start=1):
            preview_line = " ".join(text.splitlines()).strip()
            line = Text(no_wrap=True, overflow="ellipsis")
            line.append(f"{index}. ", style="dim")
            line.append(preview_line)
            row = Horizontal(
                Static(line, classes="staged-text"),
                _StagedAction("↑", item_id, "inject", inject_tip, "inject"),
                _StagedAction("✎", item_id, "take", "放回输入框编辑或补充", "take"),
                _StagedAction("✕", item_id, "remove", "移出暂存区", "remove"),
                classes="staged-row",
            )
            self.mount(row)


class PanelCloseButton(Static):
    """面板右上角的 ✕：点击关闭对应面板（位置由 App._place_close_buttons 维护）。"""

    can_focus = False

    def __init__(self, panel: str) -> None:
        super().__init__(" ✕ ", classes="panel-close", markup=False)
        self.panel = panel
        self.placed: tuple[int, int] | None = None  # 上次放置的屏幕坐标
        self.tooltip = "关闭此面板"

    def on_click(self, event: Click) -> None:
        event.stop()
        close = getattr(self.app, "close_panel", None)
        if callable(close):
            close(self.panel)


class ActivityBar(Static):
    """输入区上方的实时任务状态行：活动动画 + 活动文案 + 本步耗时与 token（空闲隐藏）。"""

    can_focus = False

    def __init__(self) -> None:
        super().__init__("", id="activity-bar")
        self.display = False

    def refresh_snapshot(
        self,
        snapshot: StatusSnapshot,
        *,
        frame: int,
        animate: bool = True,
        unicode: bool = True,
    ) -> None:
        """按状态快照刷新活动行；`animate=False` 或无 Unicode 时退回静态符号。"""
        if not snapshot.active or snapshot.phase is StatusPhase.IDLE:
            if self.display:
                self.display = False
                self.update("")
            return

        line = Text(no_wrap=True, overflow="ellipsis")
        glyph = status_glyph(snapshot, frame, unicode=unicode, animate=animate)
        label = status_label(snapshot)
        if snapshot.paused or snapshot.phase in (
            StatusPhase.AWAITING_APPROVAL,
            StatusPhase.AWAITING_USER,
        ):
            line.append(f"{glyph} ", style="bold #d29922")
            line.append(label, style="bold #d29922")
            line.append(
                f" · 本轮 {format_elapsed(snapshot.turn_elapsed)} · 等待确认（计时已暂停）",
                style="dim",
            )
        else:
            line.append(f"{glyph} ", style="bold #e5a93c")
            line.append(label, style="bold #d97757")
            parts = [format_elapsed(snapshot.step_elapsed)]
            if snapshot_shows_tokens(snapshot):
                if snapshot.tokens_up > 0 or snapshot.tokens_down > 0:
                    parts.append(
                        f"↑ {format_tokens(snapshot.tokens_up)}"
                        f" ↓ {format_tokens(snapshot.tokens_down)}"
                    )
                if snapshot.live_tok_per_s > 0:
                    parts.append(format_rate(snapshot.live_tok_per_s))
            parts.append(f"本轮 {format_elapsed(snapshot.turn_elapsed)}")
            parts.append("Ctrl+C 中断")
            line.append(" " + " · ".join(parts), style="dim")
        self.update(line)
        self.display = True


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
        context: CompletionContext | None = None,
    ) -> None:
        if busy or not line.startswith("/"):
            self.hide()
            return
        items = build_slash_menu_items(line, settings, session, context=context)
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


def _teach_newline_sequences() -> None:
    """让 Textual 认出两种它不认识的换行键序列。

    多数终端的 Alt+Enter 发 ``ESC \\r``，Textual 把它当成普通回车，写到一半的内容就被发出去了；
    xterm 开了 modifyOtherKeys 时 Shift+Enter 发 ``CSI 27;2;13~``，被认成没人绑定的 ``shift+\\r``。
    这里把它们登记成 ``alt+enter`` / ``shift+enter``。表是 Textual 的内部结构：换了版本对不上
    就算了，Ctrl+J 与行尾 ``\\`` 两种换行方式不依赖它。
    """
    try:
        from textual._ansi_sequences import ANSI_SEQUENCES_KEYS
    except ImportError:
        return
    extra = {"\x1b\r": "alt+enter", "\x1b\n": "alt+enter", "\x1b[27;2;13~": "shift+enter"}
    for sequence, key in extra.items():
        # 表里的值是“带 value 属性的键”组成的元组（Textual 自己用的是 Keys 枚举）
        cast(Any, ANSI_SEQUENCES_KEYS)[sequence] = (SimpleNamespace(value=key),)


_teach_newline_sequences()


class PromptInput(TextArea):
    """多行输入框：Enter 发送，粘贴多行原样保留。

    换行：Ctrl+J，或行尾写一个 ``\\`` 再按 Enter（这两种所有终端都行）；终端能区分时
    Shift+Enter、Alt+Enter 也可以（kitty 键盘协议、xterm 的 modifyOtherKeys）。

    高度随内容增长，最多 5 行（app.py 中 #prompt 的 max-height），超出在框内滚动。
    保留单行输入框时代的接口（value、cursor_position、Submitted）；上下键在第一行/最后一行时浏览历史，否则在行间移动光标。
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("tab", "complete", "补全", show=False, priority=True),
        Binding("escape", "leave", "离开输入框", show=False),
        Binding("up", "history_previous", "上一条历史", show=False),
        Binding("down", "history_next", "下一条历史", show=False),
        Binding("shift+enter,alt+enter,ctrl+j", "newline", "换行", show=False, priority=True),
    ]

    class Submitted(Message):
        """按 Enter 提交；value 为完整输入（可含换行）。"""

        def __init__(self, prompt: PromptInput, value: str) -> None:
            super().__init__()
            self.input = prompt
            self.value = value

        @property
        def control(self) -> PromptInput:
            return self.input

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        on_completion_state: Callable[[str | None], None] | None = None,
        context_provider: Callable[[], CompletionContext | None] | None = None,
        placeholder: str = "",
        id: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            "",
            soft_wrap=True,
            show_line_numbers=False,
            highlight_cursor_line=False,
            compact=True,
            placeholder=placeholder,
            id=id,
            **kwargs,
        )
        self._settings = settings
        self._on_completion_state = on_completion_state
        self._context_provider = context_provider
        self._completion_context: CompletionContext | None = None
        self.input_history: list[str] = []  # 已提交输入（TextArea.history 是撤销记录，不能占用）
        self._history_index: int | None = None
        self._draft = ""
        self._completion_prefix = ""
        self._completion_candidates: list[str] = []
        self._completion_index = 0
        self._completion_last: str | None = None
        self.suggestions: list[str] = []  # 下一问建议：空输入时 Tab 循环填入

    # ---- 兼容单行 Input 的接口 ------------------------------------------------

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, text: str) -> None:
        self.text = text
        self.move_cursor(self.document.end)

    @property
    def cursor_position(self) -> int:
        """光标在全文中的字符偏移（换行算一个字符）。"""
        row, column = self.cursor_location
        lines = self.text.split("\n")
        return sum(len(line) + 1 for line in lines[:row]) + column

    @cursor_position.setter
    def cursor_position(self, offset: int) -> None:
        offset = max(0, min(offset, len(self.text)))
        before = self.text[:offset]
        row = before.count("\n")
        column = offset - (before.rfind("\n") + 1)
        self.move_cursor((row, column))

    def update_suggestion(self) -> None:
        """光标在末尾时给出斜杠命令的幽灵提示（按 → 接受）。"""
        if not self.text.startswith("/") or self.cursor_location != self.document.end:
            self.suggestion = ""
            return
        command = slash_suggestion(self.text, self._current_completion_context())
        self.suggestion = command[len(self.text) :] if command else ""

    def action_cursor_right(self, select: bool = False) -> None:
        if not select and self.selection.is_empty and self.cursor_location == self.document.end:
            self.update_suggestion()
            if self.suggestion and not self.read_only and not self.disabled:
                self.insert(self.suggestion + " ")
                return
        super().action_cursor_right(select)

    async def _on_key(self, event: events.Key) -> None:
        if event.key in ("shift+\r", "alt+\r", "shift+\n"):  # xterm modifyOtherKeys 的写法
            event.stop()
            event.prevent_default()
            self.action_newline()
            return
        if event.key == "enter":  # Enter 发送；换行用 Ctrl+J、行尾 \\，或 Shift/Alt+Enter
            event.stop()
            event.prevent_default()
            if not self.disabled and not self._continue_line():
                self.post_message(self.Submitted(self, self.text))
            return
        await super()._on_key(event)

    def _continue_line(self) -> bool:
        """光标前紧挨着单个 ``\\`` 时，Enter 去掉它并换行而不发送（与 shell 的续行一样）。"""
        row, column = self.cursor_location
        before = self.document.get_line(row)[:column]
        if (len(before) - len(before.rstrip("\\"))) % 2 == 0:
            return False  # 没有反斜杠，或是成对的（想输入的就是反斜杠本身）
        self.delete((row, column - 1), (row, column))
        self.insert("\n")
        return True

    class Left(Message):
        """按了 Esc：请求离开输入框。"""

    def action_leave(self) -> None:
        self.post_message(self.Left())

    def action_newline(self) -> None:
        if not self.disabled:
            self.insert("\n")

    def set_context(self, context: CompletionContext | None) -> None:
        """直接指定 Tab 补全用的会话/工作区上下文（未提供 provider 时生效）。"""
        self._completion_context = context

    def _current_completion_context(self) -> CompletionContext | None:
        context = (
            self._context_provider()
            if self._context_provider is not None
            else self._completion_context
        )
        if context is None:
            return (
                CompletionContext(settings=self._settings) if self._settings is not None else None
            )
        if self._settings is not None and context.settings is not self._settings:
            return replace(context, settings=self._settings)
        return context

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
        """Tab：补全 / 循环当前斜杠命令与参数候选。

        上次 Tab 之后没改过输入 → 切到下一个候选；改过（如补了空格）→ 按新输入重新补全。
        幽灵提示就是候选里的第一个，不单独“接受”，否则会打断循环。
        """
        if self.disabled:
            return
        line = self.value
        if self._completion_last is not None and line == self._completion_last:
            if not self._completion_candidates:
                return
            self._completion_index = (self._completion_index + 1) % len(self._completion_candidates)
        else:
            if not line and self.suggestions:
                # 空输入：Tab 依次填入下一问建议
                self._completion_prefix = ""
                self._completion_candidates = list(self.suggestions)
                self._completion_index = 0
                value = self._completion_candidates[0]
                self.value = value
                self.cursor_position = len(value)
                self._completion_last = value
                if self._on_completion_state is not None:
                    self._on_completion_state(value)
                return
            if not line.startswith("/"):
                self._reset_completion()
                return
            prefix = line[: len(line) - len(line.rsplit(" ", 1)[-1])] if " " in line else ""
            completion_ctx = self._current_completion_context() or CompletionContext(
                settings=self._settings
            )
            candidates = commands.candidates(line, completion_ctx)
            if not candidates:
                self._reset_completion()
                return
            self._completion_prefix = prefix
            # 只在选定命令首词时插入分隔符，循环状态保留实际填入的文本。
            self._completion_candidates = candidates if prefix else [c + " " for c in candidates]
            self._completion_index = 0
        value = self._completion_prefix + self._completion_candidates[self._completion_index]
        self.value = value
        self.cursor_position = len(value)
        self._completion_last = value
        if self._on_completion_state is not None:
            self._on_completion_state(value)

    def remember(self, text: str) -> None:
        """把一条已提交输入放进历史，并重置浏览位置。"""
        if text and (not self.input_history or self.input_history[-1] != text):
            self.input_history.append(text)
        self._history_index = None
        self._draft = ""
        self._reset_completion()

    def action_history_previous(self) -> None:
        if self.cursor_location[0] > 0:  # 多行输入时先在行间移动
            self.action_cursor_up()
            return
        if not self.input_history:
            return
        if self._history_index is None:
            self._draft = self.value
            self._history_index = len(self.input_history) - 1
        elif self._history_index > 0:
            self._history_index -= 1
        self._set_value_from_history(self.input_history[self._history_index])

    def action_history_next(self) -> None:
        if self.cursor_location[0] < self.document.line_count - 1:
            self.action_cursor_down()
            return
        if self._history_index is None:
            return
        if self._history_index < len(self.input_history) - 1:
            self._history_index += 1
            self._set_value_from_history(self.input_history[self._history_index])
        else:
            self._history_index = None
            self._set_value_from_history(self._draft)

    def _set_value_from_history(self, value: str) -> None:
        self._reset_completion()
        self.value = value
        self.cursor_position = len(value)


WORKSPACE_OPTION_PREFIX = "workspace:"


class SessionList(OptionList):
    """会话列表：按工作区分组时，标题行左键折叠、右键展开；右键不切换会话。"""

    class WorkspaceToggled(Message):
        def __init__(self, cwd: str, *, collapsed: bool) -> None:
            super().__init__()
            self.cwd = cwd
            self.collapsed = collapsed

    async def _on_click(self, event: Click) -> None:
        index = event.style.meta.get("option")
        option = self.get_option_at_index(index) if index is not None else None
        if option is not None and (option.id or "").startswith(WORKSPACE_OPTION_PREFIX):
            event.prevent_default()  # 不走 OptionList 的“点击即选中”
            self.highlighted = index
            cwd = (option.id or "").removeprefix(WORKSPACE_OPTION_PREFIX)
            self.post_message(self.WorkspaceToggled(cwd, collapsed=event.button != 3))
        elif event.button != 1:
            event.prevent_default()
