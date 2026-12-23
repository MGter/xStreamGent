"""终端渲染：给用户、模型、工具和用量各自一个清晰的视觉身份。

模型文本必须流式输出，所以这里不做整段 Markdown 重排，也不画需要预先知道
高度的边框；只用带样式的角色标签、缩进和留白区分来源。所有内容都通过
rich 的 Text 输出，终端不支持颜色时会自动退化成纯文本标签。

助手文本按“完整块”做 Markdown 排版：空行分隔的普通块、代码围栏在收齐后
立即渲染；还没收齐的残余文本在工具调用、用量输出或回合结束时补渲染。这样
既能用上 Markdown 的标题/列表/代码高亮，又不会在流式过程中把半截语法印出来。
"""

from __future__ import annotations

import os
import sys
import time
from typing import Protocol

from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.text import Text

from xsgent.agent.approval import format_tool_call
from xsgent.config import DEFAULT_AGENT_NAME, DEFAULT_USER_NAME
from xsgent.llm import TokenUsage, ToolCall
from xsgent.status import (
    StatusActivity,
    StatusPhase,
    StatusTracker,
    format_elapsed,
    format_status_line,
    format_tokens,
    status_glyph,
    status_label,
)

# 工具结果默认只展开前 3 行；完整结果仍然回传给模型
TOOL_RESULT_PREVIEW_LINES = 3
# 预览最多保留的字符数（防止单行超长内容刷屏）
TOOL_RESULT_PREVIEW_CHARS = 300


class ChatRenderer(Protocol):
    """聊天输出接口：行模式 TerminalRenderer 与 TUI 渲染器都实现同一组方法。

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

    def info(self, message: str, *, style: str = "dim") -> None: ...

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


def default_status_enabled(console: Console) -> bool:
    """状态行默认开关：真实终端且非 dumb / 未被 XSGENT_STATUS=off 关闭。"""
    if not console.is_terminal:
        return False
    if os.environ.get("TERM", "").strip().lower() == "dumb":
        return False
    disabled = os.environ.get("XSGENT_STATUS", "").strip().lower()
    return disabled not in {"off", "0", "false", "no"}


def _supports_unicode_spinner(console: Console) -> bool:
    """终端编码能表示 braille 字符时用 Unicode spinner，否则退化 ASCII。"""
    encoding = getattr(console.file, "encoding", None) or getattr(sys.stdout, "encoding", None)
    if not encoding:
        return True
    try:
        "⠋".encode(encoding)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


class StatusDisplay(Protocol):
    """瞬态状态行的生命周期接口；非 TTY 或测试可注入空实现。"""

    def start(self) -> None: ...

    def pause(self) -> None: ...

    def resume(self) -> None: ...

    def stop(self) -> None: ...


class StatusLine:
    """Rich 可渲染对象：每次刷新读取最新快照并现算耗时与 spinner 帧。"""

    def __init__(self, tracker: StatusTracker, *, unicode: bool = True) -> None:
        self._tracker = tracker
        self._unicode = unicode

    def __rich__(self) -> Text:
        now = time.monotonic()
        snapshot = self._tracker.snapshot(now)
        frame = int(now * 10)  # 10Hz 刷新，正好每帧换一个 glyph
        plain = format_status_line(snapshot, frame=frame, unicode=self._unicode)
        if not plain:
            return Text("")
        glyph = status_glyph(snapshot, frame, unicode=self._unicode)
        label = status_label(snapshot)
        prefix = f"{glyph} {label}"
        rest = plain[len(prefix) :] if plain.startswith(prefix) else plain
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(prefix, style="bold cyan")
        line.append(rest, style="dim")
        return line


class TerminalStatusDisplay:
    """行模式状态行：Rich Live 单行瞬态输出，审批时暂停、结束时清除。"""

    def __init__(self, console: Console, tracker: StatusTracker, *, enabled: bool) -> None:
        self._console = console
        self._tracker = tracker
        self._enabled = enabled
        self._unicode = _supports_unicode_spinner(console)
        self._live: Live | None = None
        self._paused = False

    def start(self) -> None:
        if not self._enabled:
            return
        self._paused = False
        self._start_live()

    def pause(self) -> None:
        if not self._enabled:
            return
        self._paused = True
        self._stop_live()

    def resume(self) -> None:
        if not self._enabled or not self._paused:
            return
        self._paused = False
        self._start_live()

    def stop(self) -> None:
        self._paused = False
        self._stop_live()

    def _start_live(self) -> None:
        if self._live is not None or not self._console.is_terminal:
            return
        live = Live(
            StatusLine(self._tracker, unicode=self._unicode),
            console=self._console,
            transient=True,
            refresh_per_second=10,
            auto_refresh=True,
        )
        self._live = live
        live.start(refresh=True)

    def _stop_live(self) -> None:
        live, self._live = self._live, None
        if live is not None:
            live.stop()


def format_count(value: int) -> str:
    """把计数转成带 K/M/B/T/P 递进单位的短文本，例如 17165 -> 17.2K。"""
    if value < 1000:
        return str(value)
    scaled = float(value)
    units = ("K", "M", "B", "T", "P")
    for index, unit in enumerate(units):
        scaled /= 1000.0
        rounded = round(scaled, 1)
        if rounded < 1000.0 or index == len(units) - 1:
            text = f"{rounded:.1f}".rstrip("0").rstrip(".")
            return f"{text}{unit}"
    return str(value)


def tool_result_preview_parts(
    result: str,
    *,
    max_lines: int = TOOL_RESULT_PREVIEW_LINES,
    max_chars: int = TOOL_RESULT_PREVIEW_CHARS,
) -> tuple[str, str]:
    """把工具结果切成 (预览正文, 省略提示后缀)。

    后缀为空串表示没有省略；否则可能是直接接在末尾的“后续省略”提示，
    或以换行开头的“还有 N 行”提示。调用方按自己的排版决定怎么接。
    """
    lines = result.splitlines() or [""]
    hidden_lines = max(0, len(lines) - max_lines)
    preview = "\n".join(lines[:max_lines])
    truncated_chars = len(preview) > max_chars
    if truncated_chars:
        preview = preview[:max_chars]
    if truncated_chars and hidden_lines:
        suffix = f"…（后续省略，另有 {hidden_lines} 行未显示）"
    elif truncated_chars:
        suffix = "…（后续省略）"
    elif hidden_lines:
        suffix = f"\n…（还有 {hidden_lines} 行未显示，完整结果已传给模型）"
    else:
        suffix = ""
    return preview, suffix


def format_tool_result_preview(result: str) -> str:
    """工具结果预览：默认最多 3 行，超出部分只统计行数。"""
    preview, suffix = tool_result_preview_parts(result)
    return preview + suffix


def _fence_marker(line: str) -> str | None:
    """识别 Markdown 代码围栏的开头（``` 或 ~~~，至少 3 个）。"""
    stripped = line.strip()
    for char in ("`", "~"):
        run = len(stripped) - len(stripped.lstrip(char))
        if run >= 3:
            return char * run
    return None


def _closes_fence(line: str, marker: str) -> bool:
    """判断这一行是否闭合了给定围栏（只由同种围栏字符组成，长度不少于开头）。"""
    stripped = line.strip()
    return len(stripped) >= len(marker) and all(ch == marker[0] for ch in stripped)


def _split_complete_blocks(text: str) -> tuple[list[str], str]:
    """把缓冲区切成已经收齐的 Markdown 块，返回 (完整块列表, 残余文本)。

    普通块以空行分隔；代码围栏在闭合后立即成块，不要求后面有空行。
    """
    blocks: list[str] = []
    current: list[str] = []
    fence: str | None = None
    for line in text.splitlines(keepends=True):
        if fence is None:
            marker = _fence_marker(line)
            if marker is not None:
                fence = marker
                current.append(line)
                continue
            if not line.strip():
                if current:
                    blocks.append("".join(current))
                    current = []
                continue
            current.append(line)
        else:
            current.append(line)
            if _closes_fence(line, fence):
                blocks.append("".join(current))
                current = []
                fence = None
    return blocks, "".join(current)


class TerminalRenderer:
    """按“块”渲染一轮对话：用户提问、模型回答、工具调用与结果、用量。

    模型回答可能分多次到达（中间夹着工具调用），每次开始输出文本时打印
    一个 `● <助手名称>` 标签；工具调用和结果缩进在模型文本之下，用量用暗色脚注。
    """

    def __init__(
        self,
        console: Console,
        *,
        user_name: str = DEFAULT_USER_NAME,
        agent_name: str = DEFAULT_AGENT_NAME,
        status_enabled: bool | None = None,
        status_display: StatusDisplay | None = None,
        status_tracker: StatusTracker | None = None,
    ) -> None:
        self._console = console
        self.user_name = user_name
        self.agent_name = agent_name
        self._model = ""  # 当前模型名，用于用量脚注
        self._permission = ""  # 当前权限预设/状态，用于用量脚注
        self._at_line_start = True  # 当前光标是否位于一行开头
        self._section = ""  # 上一个输出块的类型，用于决定是否空行
        self._has_output = False  # 本次运行是否已经输出过内容
        self._last_blank = False  # 上一行是否已经是空行，避免连续空行
        self._assistant_open = False  # 模型文本是否正在流式输出中
        self._text_buffer = ""  # 还没凑成完整 Markdown 块的模型文本
        # ---- 任务活动状态 ----
        self._status_enabled = (
            default_status_enabled(console) if status_enabled is None else status_enabled
        )
        self._tracker = status_tracker if status_tracker is not None else StatusTracker()
        self._status_display: StatusDisplay = (
            status_display
            if status_display is not None
            else TerminalStatusDisplay(console, self._tracker, enabled=self._status_enabled)
        )
        self._status_running = False  # start_status 之后、stop_status 之前
        self._status_paused = False  # 是否正因等待审批而暂停
        self._last_elapsed: float | None = None  # 最近结束的回合主动耗时

    def set_names(self, *, user_name: str | None = None, agent_name: str | None = None) -> None:
        """更新聊天双方的显示名称。"""
        if user_name is not None:
            self.user_name = user_name
        if agent_name is not None:
            self.agent_name = agent_name

    def set_context(self, *, model: str | None = None, permission: str | None = None) -> None:
        """设置用量脚注里附带的模型名和权限状态。"""
        if model is not None:
            self._model = model
        if permission is not None:
            self._permission = permission

    # ---- 基础排版 ---------------------------------------------------------

    def _write(self, text: Text | str, *, end: str = "\n") -> None:
        """打印一段内容并更新行状态。"""
        self._console.print(text, end=end, highlight=False, markup=False)
        # end 为空表示流式片段：是否到行首要看这一段内容本身的结尾。
        self._at_line_start = (
            end.endswith("\n") if end else isinstance(text, str) and text.endswith("\n")
        )
        if text:
            self._has_output = True
            if not (isinstance(text, str) and text == ""):
                self._last_blank = False

    def _ensure_newline(self) -> None:
        """流式文本可能停在行中间，开始新块前先补一个换行。"""
        if not self._at_line_start:
            self._console.print()
            self._at_line_start = True

    def _blank_line(self) -> None:
        """在已经输出过内容时补一个空行；连续调用不会叠加。"""
        self._ensure_newline()
        if self._has_output and not self._last_blank:
            self._console.print()
            self._last_blank = True

    def _begin_block(self, section: str, *, separate: bool = True) -> None:
        """开始一个新块：收尾上一段并可选地空一行。"""
        self._ensure_newline()
        if separate and self._section != section:
            self._blank_line()
        self._section = section

    # ---- 任务活动状态 -----------------------------------------------------

    def start_status(self) -> None:
        """开始一轮任务的瞬态状态行（由 _run_agent_turn 在回合开始前调用）。"""
        self._last_elapsed = None
        self._status_running = True
        self._status_paused = False
        self._tracker.begin_turn()
        self._status_display.start()

    def status(self, phase: StatusPhase, detail: str = "") -> None:
        """接收 Agent 阶段事件：更新快照；审批等待期间暂停状态行。"""
        if not self._status_running:
            return
        self._tracker.enter(phase, detail)
        self._sync_pause(phase is StatusPhase.AWAITING_APPROVAL)

    def _sync_pause(self, waiting: bool) -> None:
        """按是否等待审批暂停/恢复状态行（重复调用只触发一次）。"""
        if waiting:
            if not self._status_paused:
                self._status_paused = True
                self._status_display.pause()
        elif self._status_paused:
            self._status_paused = False
            self._status_display.resume()

    def activity(self, activity: StatusActivity, detail: str = "") -> None:
        """接收细分活动事件：更新快照文案与动画；等待审批时暂停状态行。"""
        if not self._status_running:
            return
        self._tracker.enter_activity(activity, detail)
        self._sync_pause(activity is StatusActivity.AWAITING_APPROVAL)

    def step_start(self, tokens_up: int = 0, *, estimated: bool = True) -> None:
        """新的模型调用开始：重置本步计时并写入估算上行 token。"""
        if not self._status_running:
            return
        self._tracker.reset_step(tokens_up, estimated=estimated)

    def step_update(self, tokens_down: int, *, estimated: bool = True) -> None:
        """流式输出期间更新本步已收到的下行 token 估算与实时速率。"""
        if not self._status_running:
            return
        self._tracker.update_tokens_down(tokens_down, estimated=estimated)

    def reset_stream(self) -> None:
        """新一轮模型请求前重置实时速率窗口。"""
        if self._status_running:
            self._tracker.reset_stream()

    def record_stream_tokens(self, tokens_down: int) -> None:
        """流式接收输出时更新实时速率。"""
        if self._status_running:
            self._tracker.record_stream_tokens(tokens_down)

    def step_usage(self, usage: TokenUsage, elapsed: float) -> None:
        """模型调用结束后输出一行小字：耗时、上下行 token，有缓存/思考时附注。

        同时把状态快照里的 token 从估算值换成真实值。
        """
        if self._status_running:
            self._tracker.set_step_usage(usage.prompt_tokens, usage.completion_tokens)
        self._flush_markdown()
        self._assistant_open = False
        self._begin_block("step_usage", separate=False)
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
        self._write(Text(f"  · {text}", style="dim"))

    def stop_status(self, *, completed: bool = True, show_elapsed: bool = True) -> None:
        """收掉状态行并冻结耗时；成功结束时可选打印暗色耗时脚注。"""
        if not self._status_running:
            return
        elapsed = self._tracker.finish()
        self._last_elapsed = elapsed
        self._status_running = False
        self._status_paused = False
        self._status_display.stop()
        if show_elapsed and completed and self._status_enabled:
            self._write(
                Text(
                    f"  · 耗时  {format_elapsed(elapsed, precise=True)}",
                    style="dim",
                )
            )

    def cancel_message(self, *, include_round: bool = True) -> str:
        """取消时的提示；启用状态行且有本轮耗时时附上耗时。"""
        base = "已取消本轮" if include_round else "已取消"
        if self._status_enabled and self._last_elapsed is not None:
            elapsed = format_elapsed(self._last_elapsed, precise=True)
            return f"{base}（耗时 {elapsed}）。"
        return f"{base}。"

    # ---- 启动横幅与空闲提示 -----------------------------------------------

    def banner(self, headline: str, details: str) -> None:
        """启动横幅：两行紧凑信息（版本/模型/权限/沙箱与目录、会话与标题）。"""
        self._flush_markdown()
        self._begin_block("banner")
        self._write(
            Text.assemble(
                ("▌ ", "bold cyan"),
                ("xSgent ", "bold cyan"),
                (headline, "dim"),
            )
        )
        self._write(Text.assemble(("▌ ", "bold cyan"), (details, "")))

    def idle_status(self, message: str) -> None:
        """空闲提示行：仅启用状态行时打印模型、权限与快捷键。"""
        if not self._status_enabled or not message:
            return
        self._ensure_newline()
        self._console.print(Text(f"  · {message}", style="dim"), highlight=False, markup=False)
        self._at_line_start = True
        self._has_output = True
        self._last_blank = False

    # ---- Markdown 缓冲 ----------------------------------------------------

    def _print_markdown_block(self, text: str) -> None:
        """渲染一个完整的 Markdown 块；首次输出时补助手标签。"""
        if not text.strip():
            return
        if not self._assistant_open:
            self._begin_block("assistant")
            self._write(Text(f"● {self.agent_name}", style="bold green"))
            self._assistant_open = True
            self._section = "assistant"
        self._ensure_newline()
        self._console.print(Markdown(text.strip("\n"), justify="left"))
        self._at_line_start = True
        self._has_output = True
        self._last_blank = False

    def _flush_ready_blocks(self) -> None:
        """把缓冲区里已经完整的 Markdown 块打印出来。"""
        if not self._text_buffer:
            return
        blocks, remaining = _split_complete_blocks(self._text_buffer)
        if not blocks:
            return
        self._text_buffer = remaining
        for block in blocks:
            self._print_markdown_block(block)

    def _flush_markdown(self) -> None:
        """把缓冲区剩余文本作为最后一个块渲染（工具调用/回合结束前调用）。"""
        if not self._text_buffer:
            return
        text = self._text_buffer
        self._text_buffer = ""
        self._print_markdown_block(text)

    # ---- 各个角色 ---------------------------------------------------------

    def user(self, message: str) -> None:
        """在单次任务模式里回显用户问题，让输出自带上下文。"""
        self._flush_markdown()
        self._begin_block("user")
        # 行首的“用户名称 ›”是提问者，正文用普通字重，避免整屏都像警告。
        self._write(Text.assemble((f"{self.user_name} › ", "bold cyan"), (message, "")))

    def text(self, chunk: str) -> None:
        """接收模型文本增量：缓冲到完整 Markdown 块后立即排版输出。"""
        if not chunk:
            return
        self._text_buffer += chunk
        self._flush_ready_blocks()

    def tool_call(self, call: ToolCall) -> None:
        """展示模型请求的工具调用：缩进、工具名加粗、参数变暗。"""
        self._flush_markdown()
        self._assistant_open = False
        self._begin_block("tool")
        rendered = format_tool_call(call)
        # format_tool_call 以工具名开头；拆开是为了只加粗工具名。
        name = call.name
        args = rendered[len(name) :].lstrip() if rendered.startswith(name) else ""
        line = Text.assemble(
            ("  ▸ ", "bold cyan"),
            ("工具调用", "bold cyan"),
            ("  ", ""),
            (name, "bold"),
        )
        if args:
            line.append(" ")
            line.append(args, style="dim")
        self._write(line)

    def tool_result(self, call: ToolCall, result: str) -> None:
        """展示工具结果预览，缩进续行，错误用红色。"""
        self._flush_markdown()
        self._assistant_open = False
        self._begin_block("result", separate=False)
        preview = format_tool_result_preview(result)
        is_error = preview.startswith("错误：")
        style = "red" if is_error else "dim"
        lines = preview.splitlines() or [""]
        first = Text.assemble(
            ("  ↳ ", style),
            ("工具结果", style),
            ("  ", ""),
            (lines[0], style),
        )
        self._write(first)
        for continuation in lines[1:]:
            # 14 列 = 2 空格 + “↳ ” + “工具结果”（4 个汉字占 8 列）+ 2 空格
            self._write(Text(" " * 14 + continuation, style=style))

    def usage(self, turn_usage: TokenUsage, total_usage: TokenUsage) -> None:
        """用暗色脚注展示当前模型/权限以及本次和累计 Token 用量。"""
        self._flush_markdown()
        self._assistant_open = False
        self._begin_block("usage", separate=False)
        context_parts: list[str] = []
        if self._model:
            context_parts.append(f"模型 {self._model}")
        if self._permission:
            context_parts.append(f"权限 {self._permission}")
        if context_parts:
            self._write(Text(f"  · {' · '.join(context_parts)}", style="dim"))
        turn_line = (
            f"  · 用量  本次  输入 {format_count(turn_usage.prompt_tokens)} / "
            f"输出 {format_count(turn_usage.completion_tokens)} / "
            f"合计 {format_count(turn_usage.total_tokens)}"
        )
        if turn_usage.cached_tokens > 0 and turn_usage.cache_hit_rate is not None:
            turn_line += f"（缓存 {turn_usage.cache_hit_rate:.0%}）"
        self._write(Text(turn_line, style="dim"))
        total_line = (
            f"{' ' * 10}累计  输入 {format_count(total_usage.prompt_tokens)} / "
            f"输出 {format_count(total_usage.completion_tokens)} / "
            f"合计 {format_count(total_usage.total_tokens)}"
        )
        if total_usage.cached_tokens > 0 and total_usage.cache_hit_rate is not None:
            total_line += f"（缓存 {total_usage.cache_hit_rate:.0%}）"
        self._write(Text(total_line, style="dim"))

    def notice(self, message: str) -> None:
        """上下文裁剪等提示：黄色，和模型正文区分开。"""
        self._flush_markdown()
        self._assistant_open = False
        self._begin_block("notice")
        self._write(
            Text.assemble(
                ("  ! ", "bold yellow"),
                ("提示", "bold yellow"),
                ("  ", ""),
                (message, "yellow"),
            )
        )

    def warning(self, message: str) -> None:
        """启动时的权限警告等需要用户注意的信息。"""
        self._flush_markdown()
        self._begin_block("warning")
        self._write(
            Text.assemble(
                ("  ! ", "bold red"),
                ("权限", "bold red"),
                ("  ", ""),
                (message, "red"),
            )
        )

    def error(self, message: str) -> None:
        """请求失败、循环错误等：红色，仍留在聊天循环里。"""
        self._flush_markdown()
        self._assistant_open = False
        self._begin_block("error")
        self._write(Text(f"  ✗ {message}", style="bold red"))

    def info(self, message: str, *, style: str = "dim") -> None:
        """会话信息、斜杠命令输出等辅助文本，默认用暗色。"""
        self._flush_markdown()
        self._begin_block("info")
        self._write(Text(message, style=style))

    # ---- 回合结束 ---------------------------------------------------------

    def finish(self, *, completed: bool = True) -> None:
        """结束本轮：渲染残余 Markdown、收掉状态行并留一个空行。"""
        self._flush_markdown()
        self._assistant_open = False
        self._ensure_newline()
        self.stop_status(completed=completed, show_elapsed=True)
        self._blank_line()
