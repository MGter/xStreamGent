"""各前端共用的无界面展示工具：计数、路径缩短、子代理状态、lexer 推断、用量行与后台断开。"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pygments.lexers import get_lexer_for_filename
from pygments.util import ClassNotFound

from xsgent.llm import TokenUsage, ToolCall
from xsgent.status import StatusPhase, format_elapsed, format_rate, phase_label

if TYPE_CHECKING:
    from xsgent.remote.client import RemoteWorkspace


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


def shorten_path(path: Path, *, max_chars: int = 44) -> str:
    """把工作目录格式化为紧凑可读路径（优先折叠 $HOME 为 ~，分隔符跟随平台）。"""
    try:
        home = Path.home().resolve()
        resolved = path.resolve()
        if resolved == home:
            text = "~"
        elif resolved.is_relative_to(home):
            text = f"~{os.sep}{resolved.relative_to(home)}"
        else:
            text = str(path)
    except OSError:
        text = str(path)

    if len(text) <= max_chars or max_chars < 8:
        return text
    tail = text[-(max_chars - 2) :]
    cut = tail.find(os.sep)
    if cut > 0 and len(tail) - cut >= 6:
        return f"…{tail[cut:]}"
    return f"…{tail}"


_SUBAGENT_STATES: dict[str, tuple[str, str]] = {
    "starting": ("已派发", "#d29922"),
    "queued": ("排队中", "dim"),
    "running": ("运行中", "#d29922"),
    "awaiting_review": ("待验收", "#58a6ff"),
    "idle": ("已完成·驻留", "#58a6ff"),
    "completed": ("已完成", "#3fb950"),
    "closed": ("已关闭", "dim"),
    "pruned": ("已止损", "#f0883e"),
    "blocked": ("已阻塞", "#f85149"),
    "timeout": ("超时", "#f85149"),
    "failed": ("失败", "#f85149"),
    "cancelled": ("已取消", "dim"),
}


def subagent_state(row: dict[str, Any]) -> tuple[str, str]:
    """子代理记录的展示状态：(文字, 颜色)；运行中带实时阶段。"""
    label, color = _SUBAGENT_STATES.get(str(row.get("status")), ("结束未记录", "dim"))
    if isinstance(row.get("phase"), StatusPhase) and row.get("status") == "running":
        label = phase_label(row["phase"], row.get("detail", ""))
    return label, color


def read_file_lexer(call: ToolCall | None) -> str | None:
    """read_file / read_symbol 调用按文件后缀挑 Pygments lexer；猜不到返回 None。"""
    if call is None or call.name not in ("read_file", "read_symbol"):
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


def usage_line(
    turn_usage: TokenUsage,
    total_usage: TokenUsage,
    *,
    model: str = "",
    permission: str = "",
    elapsed: float | None = None,
    tok_per_s: float | None = None,
) -> str:
    """回合脚注文本：耗时、速率、缓存命中、本次与累计用量、模型、权限（TUI 与 Web 共用）。"""
    segments: list[str] = []
    if elapsed is not None and elapsed > 0:
        segments.append(f"耗时 {format_elapsed(elapsed, precise=True)}")
    if tok_per_s is not None and tok_per_s > 0:
        segments.append(format_rate(tok_per_s))
    turn_text = (
        f"本次 ↑{format_count(turn_usage.prompt_tokens)} "
        f"↓{format_count(turn_usage.completion_tokens)} "
        f"({format_count(turn_usage.total_tokens)})"
    )
    if turn_usage.cached_tokens > 0 and turn_usage.cache_hit_rate is not None:
        turn_text += f" · 缓存 {turn_usage.cache_hit_rate:.0%}"
    segments.append(turn_text)
    segments.append(f"累计 {format_count(total_usage.total_tokens)}")
    segments.extend(part for part in (model, permission) if part)
    return " · ".join(segments)


def close_in_background(workspace: RemoteWorkspace) -> None:
    """断开连接最多要等十几秒：放到后台线程，不卡界面。"""
    threading.Thread(target=workspace.close, name="xsgent-remote-close", daemon=True).start()


def clean_user_replay_text(text: str) -> tuple[str, bool]:
    """剥离回合中插话写入会话历史的 LLM 内部前缀；返回 (展示文本, 是否系统通知)。"""
    stripped = text.lstrip()
    if stripped.startswith("[系统通知]"):
        body = stripped.removeprefix("[系统通知]").lstrip()
        body = body.removeprefix("[系统权限变更]").strip()
        return body, True
    if stripped.startswith("[用户在你工作时补充]"):
        body = stripped.removeprefix("[用户在你工作时补充]").lstrip()
        if body.startswith("[系统权限变更]") or body.startswith("我已把本会话权限切换为 "):
            return body.removeprefix("[系统权限变更]").strip(), True
        return body, False
    return text, False
