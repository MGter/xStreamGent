"""会话效率统计（H10.7）：工具输出量、上下文构成与前缀缓存诊断。

全部在内存里按会话累计（随进程结束），由 ``/stats`` 展示；不额外调用模型。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from xsgent.agent.context import estimate_tokens
from xsgent.agent.cost import calculate_cost, format_cost
from xsgent.config import ModelPrice

if TYPE_CHECKING:
    from xsgent.agent.session import Session

_SECTION = re.compile(r"\n\n(?=# )")


@dataclass
class ToolStat:
    calls: int = 0
    errors: int = 0
    output_chars: int = 0
    max_output_chars: int = 0
    seconds: float = 0.0

    def add(self, result: str, seconds: float) -> None:
        self.calls += 1
        self.errors += result.startswith("错误")
        self.output_chars += len(result)
        self.max_output_chars = max(self.max_output_chars, len(result))
        self.seconds += seconds


@dataclass
class SessionStats:
    tools: dict[str, ToolStat] = field(default_factory=dict)
    requests: int = 0  # 模型请求次数
    prompt_hashes: list[tuple[str, str]] = field(default_factory=list)  # 上一次的分段哈希
    cache_breaks: list[str] = field(default_factory=list)  # 前缀变化记录（最近的在后）
    deduplicated_reads: int = 0

    def record_tool(self, name: str, result: str, seconds: float) -> None:
        self.tools.setdefault(name, ToolStat()).add(result, seconds)
        if result.startswith("（未重复读取）"):
            self.deduplicated_reads += 1

    def record_prompt(self, system_prompt: str, tools: list[Any]) -> str | None:
        """记录一次请求的系统提示词与工具 schema；前缀变了返回变化说明。"""
        self.requests += 1
        sections = prompt_sections(system_prompt)
        sections.append(("tools", _digest(json.dumps(tools, sort_keys=True, default=str))))
        previous, self.prompt_hashes = self.prompt_hashes, sections
        if not previous:
            return None
        changed = [
            title
            for index, (title, digest) in enumerate(sections)
            if index >= len(previous) or previous[index] != (title, digest)
        ]
        if len(previous) > len(sections):
            changed.append("（末尾段被移除）")
        if not changed:
            return None
        first = changed[0]
        note = f"第 {self.requests} 次请求：从「{first}」开始前缀变化（{', '.join(changed)}）"
        self.cache_breaks.append(note)
        del self.cache_breaks[:-20]
        return note


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def prompt_sections(system_prompt: str) -> list[tuple[str, str]]:
    """按 ``# 标题`` 把系统提示词切段，返回 (标题, 哈希)。"""
    result: list[tuple[str, str]] = []
    for index, part in enumerate(_SECTION.split(system_prompt)):
        title = part.lstrip("# ").splitlines()[0][:40] if index else "base"
        result.append((title, _digest(part)))
    return result


def stats_for(session: Session) -> SessionStats:
    if not isinstance(session.stats, SessionStats):
        session.stats = SessionStats()
    return session.stats


def _bar(part: int, total: int, width: int = 20) -> str:
    filled = round(width * part / total) if total else 0
    return "█" * filled + "·" * (width - filled)


def format_stats(
    session: Session,
    system_prompt: str,
    tool_schemas: list[Any],
    *,
    price: ModelPrice | None = None,
) -> str:
    """生成 /stats 文本；配置了价格时附带估算费用。"""
    stats = stats_for(session)
    usage = session.usage
    lines = ["会话效率统计", ""]
    hit = usage.cache_hit_rate
    lines.append(
        f"用量：输入 {usage.prompt_tokens:,}（缓存命中 {usage.cached_tokens:,}"
        + (f"，{hit:.0%}" if hit is not None else "")
        + f"）· 输出 {usage.completion_tokens:,}"
        + (f"（推理 {usage.reasoning_tokens:,}）" if usage.reasoning_tokens else "")
        + f" · 本进程请求 {stats.requests} 次"
    )
    if price is not None:
        cost = calculate_cost(usage, price)
        lines.append(
            f"估算费用：{format_cost(cost)}（输入 {cost.input_cost:.6f}、"
            f"缓存 {cost.cached_input_cost:.6f}、输出 {cost.output_cost:.6f}）"
        )
    lines.append("")
    lines.append("上下文构成（估算 tokens）：")
    parts: list[tuple[str, int]] = []
    for part in _SECTION.split(system_prompt):
        title = part.lstrip("# ").splitlines()[0][:30] if parts else "系统提示词·基础"
        parts.append((f"系统提示词·{title}" if parts else title, estimate_tokens(part)))
    parts.append(("工具定义", estimate_tokens(json.dumps(tool_schemas, ensure_ascii=False))))
    by_role: dict[str, int] = {}
    for message in session.messages:
        role = str(message.get("role"))
        content = message.get("content")
        text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        calls = message.get("tool_calls")
        if calls:
            text += json.dumps(calls, ensure_ascii=False, default=str)
        by_role[role] = by_role.get(role, 0) + estimate_tokens(text or "")
    names = {"user": "用户消息", "assistant": "助手消息", "tool": "工具结果"}
    parts.extend((names.get(role, role), tokens) for role, tokens in by_role.items())
    total = sum(tokens for _, tokens in parts) or 1
    width = max(len(name) for name, _ in parts)
    for name, tokens in parts:
        lines.append(
            f"  {name:<{width}}  {_bar(tokens, total)} {tokens:>7,}  {tokens / total:5.1%}"
        )
    lines.append(f"  {'合计':<{width}}  {'':20} {total:>7,}")

    if stats.tools:
        lines.append("")
        lines.append("工具（本进程）：调用 · 出错 · 输出字符 · ≈tokens · 最大一次 · 平均耗时")
        ranked = sorted(stats.tools.items(), key=lambda item: -item[1].output_chars)
        for name, tool in ranked:
            avg = tool.seconds / tool.calls if tool.calls else 0
            lines.append(
                f"  {name:<18} {tool.calls:>4} · {tool.errors:>3} · {tool.output_chars:>9,} · "
                f"{tool.output_chars // 3:>7,} · {tool.max_output_chars:>8,} · "
                f"{avg:5.2f}s"
            )
        if stats.deduplicated_reads:
            lines.append(f"  重复读取去重：{stats.deduplicated_reads} 次")
    lines.append("")
    if stats.cache_breaks:
        lines.append("前缀缓存诊断（系统提示词/工具定义的变化会让之后的缓存失效）：")
        lines.extend(f"  {note}" for note in stats.cache_breaks[-8:])
    else:
        lines.append("前缀缓存诊断：本进程内系统提示词与工具定义保持稳定。")
    return "\n".join(lines)
