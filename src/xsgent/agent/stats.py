"""会话效率与性能统计：用量构成、tok/s 吞吐、缓存命中可视化与前缀缓存诊断。

全部由会话持久化的 ``usage_history`` / ``usage`` / ``subagent_usage`` 与本进程 ``SessionStats``
统一归约，产出结构化指标快照（供 Web SVG 面板与 TUI 统计面板复用）。

展示渲染（``sparkline`` / ``stacked_bar`` / ``format_stats``）已迁至
``xsgent.app.view.stats_view``；本模块暂留同名兼容实现以保持既有测试兼容。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from xsgent.agent.context import estimate_tokens
from xsgent.agent.cost import CostBreakdown, calculate_cost, format_cost
from xsgent.agent.magpie_prices import magpie_prices
from xsgent.agent.telemetry import ToolStatus
from xsgent.config import ModelPrice
from xsgent.llm import TokenUsage, UsageSample

if TYPE_CHECKING:
    from xsgent.agent.session import Session

_SECTION = re.compile(r"\n\n(?=# )")
_SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


@dataclass
class ToolStat:
    calls: int = 0
    errors: int = 0
    output_chars: int = 0
    max_output_chars: int = 0
    seconds: float = 0.0

    def add(self, result: str, seconds: float, *, status: ToolStatus | None = None) -> None:
        self.calls += 1
        self.errors += (
            status not in (ToolStatus.OK, ToolStatus.DEDUP_HIT, ToolStatus.CANCELLED)
            if status is not None
            else result.startswith("错误")
        )
        self.output_chars += len(result)
        self.max_output_chars = max(self.max_output_chars, len(result))
        self.seconds += seconds


@dataclass
class SessionStats:
    tools: dict[str, ToolStat] = field(default_factory=dict)
    requests: int = 0  # 本进程模型请求次数
    prompt_hashes: list[tuple[str, str]] = field(default_factory=list)  # 上一次的分段哈希
    cache_breaks: list[str] = field(default_factory=list)  # 前缀变化记录（最近的在后）
    deduplicated_reads: int = 0

    def record_tool(
        self, name: str, result: str, seconds: float, *, status: ToolStatus | None = None
    ) -> None:
        self.tools.setdefault(name, ToolStat()).add(result, seconds, status=status)
        if status is ToolStatus.DEDUP_HIT or (
            status is None and result.startswith("（未重复读取）")
        ):
            self.deduplicated_reads += 1

    def record_prompt(self, system_prompt: str, tools: list[Any]) -> tuple[str | None, list[str]]:
        """记录一次请求的系统提示词与工具 schema；返回变化说明和变化段，由唯一持有者计算一次。"""
        self.requests += 1
        sections = prompt_sections(system_prompt)
        sections.append(("tools", _digest(json.dumps(tools, sort_keys=True, default=str))))
        previous, self.prompt_hashes = self.prompt_hashes, sections
        if not previous:
            return None, []
        changed = [
            title
            for index, (title, digest) in enumerate(sections)
            if index >= len(previous) or previous[index] != (title, digest)
        ]
        if len(previous) > len(sections):
            changed.append("（末尾段被移除）")
        if not changed:
            return None, []
        first = changed[0]
        note = f"第 {self.requests} 次请求：从「{first}」开始前缀变化（{', '.join(changed)}）"
        self.cache_breaks.append(note)
        del self.cache_breaks[:-20]
        return note, changed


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
    filled = max(0, min(width, filled))
    return "█" * filled + "·" * (width - filled)


def sparkline(
    values: Sequence[float | None],
    *,
    max_width: int = 24,
    fixed_range: tuple[float, float] | None = None,
) -> str:
    """把数值序列渲染成 Unicode 迷你走势图（``▁▂▃▄▅▆▇█``）；缺失值显示为 ``·``。"""
    if not values:
        return ""
    window = list(values[-max_width:])
    valid = [v for v in window if v is not None and math.isfinite(v)]
    if not valid:
        return "·" * len(window)
    if fixed_range is not None:
        lo, hi = fixed_range
    else:
        lo = min(valid)
        hi = max(valid)
    span = hi - lo
    chars: list[str] = []
    for value in window:
        if value is None or not math.isfinite(value):
            chars.append("·")
            continue
        if span <= 1e-9:
            idx = len(_SPARK_BLOCKS) // 2 if value > 0 else 0
        else:
            ratio = (value - lo) / span
            idx = round(max(0.0, min(1.0, ratio)) * (len(_SPARK_BLOCKS) - 1))
        chars.append(_SPARK_BLOCKS[idx])
    return "".join(chars)


def stacked_bar(segments: Sequence[tuple[int, str]], *, width: int = 28) -> str:
    """把多段计数渲染成定宽堆叠条（最大余数法保证总宽度恒等于 ``width``）。"""
    cleaned = [(max(0, count), glyph) for count, glyph in segments]
    total = sum(count for count, _ in cleaned)
    if total <= 0:
        return "·" * width
    raw = [width * count / total for count, _ in cleaned]
    floors = [int(x) for x in raw]
    remainder = width - sum(floors)
    order = sorted(range(len(cleaned)), key=lambda i: raw[i] - floors[i], reverse=True)
    for idx in order[:remainder]:
        if cleaned[idx][0] > 0:
            floors[idx] += 1
    out = "".join(glyph * count for (_, glyph), count in zip(cleaned, floors, strict=True))
    return out + "·" * max(0, width - len(out))


def _percentile(values: Sequence[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * pct
    low = math.floor(pos)
    high = math.ceil(pos)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def _round1(value: float | None) -> float | None:
    return round(value, 1) if value is not None else None


def _context_parts(
    session: Session,
    system_prompt: str | None,
    tool_schemas: list[Any] | None,
) -> list[dict[str, Any]]:
    parts: list[tuple[str, int]] = []
    if system_prompt:
        for part in _SECTION.split(system_prompt):
            title = part.lstrip("# ").splitlines()[0][:30] if parts else "系统提示词·基础"
            parts.append((f"系统提示词·{title}" if parts else title, estimate_tokens(part)))
    if tool_schemas is not None:
        parts.append(("工具定义", estimate_tokens(json.dumps(tool_schemas, ensure_ascii=False))))
    by_role: dict[str, int] = {}
    for message in session.messages:
        role = str(message.get("role"))
        content = message.get("content")
        extra_tokens = 0
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            from xsgent.attachments import IMAGE_ESTIMATED_TOKENS, extract_message_parts

            text, images = extract_message_parts(content)
            extra_tokens = len(images) * IMAGE_ESTIMATED_TOKENS
        else:
            text = json.dumps(content, ensure_ascii=False)
        calls = message.get("tool_calls")
        if calls:
            text += json.dumps(calls, ensure_ascii=False, default=str)
        by_role[role] = by_role.get(role, 0) + estimate_tokens(text or "") + extra_tokens
    names = {"user": "用户消息", "assistant": "助手消息", "tool": "工具结果"}
    parts.extend((names.get(role, role), tokens) for role, tokens in by_role.items())
    total = sum(tokens for _, tokens in parts) or 1
    return [
        {"name": name, "tokens": tokens, "ratio": round(tokens / total, 4)}
        for name, tokens in parts
    ]


def is_main_usage_sample(sample: Any) -> bool:
    """判断一条用量采样是否属于主对话/子代理主链（排除标题、建议、压缩等辅助小请求）。"""
    purpose = str(getattr(sample, "purpose", "") or "").strip()
    return purpose in ("", "main", "subagent")


def build_metrics_snapshot(
    session: Session,
    *,
    max_context_tokens: int | None = None,
    system_prompt: str | None = None,
    tool_schemas: list[Any] | None = None,
    price: ModelPrice | None = None,
    pricing: Sequence[ModelPrice] = (),
    series_limit: int = 40,
) -> dict[str, Any]:
    """把会话的用量、tok/s 吞吐、缓存命中、上下文与工具统计聚合成三端共用的结构化快照。"""
    stats = stats_for(session)
    usage = session.usage
    sub_usage = session.subagent_usage
    history: list[UsageSample] = list(getattr(session, "usage_history", ()) or ())

    prompt_tokens = max(usage.prompt_tokens, 0)
    cached_tokens = min(max(usage.cached_tokens, 0), prompt_tokens)
    uncached_tokens = prompt_tokens - cached_tokens
    completion_tokens = max(usage.completion_tokens, 0)
    reasoning_tokens = min(max(usage.reasoning_tokens, 0), completion_tokens)
    visible_tokens = completion_tokens - reasoning_tokens
    total_tokens = max(usage.total_tokens, prompt_tokens + completion_tokens)

    sub_prompt = max(sub_usage.prompt_tokens, 0)
    sub_cached = min(max(sub_usage.cached_tokens, 0), sub_prompt)
    sub_completion = max(sub_usage.completion_tokens, 0)
    sub_total = max(sub_usage.total_tokens, sub_prompt + sub_completion)

    cache_rate = usage.cache_hit_rate
    all_usage = usage + sub_usage
    all_cache_rate = all_usage.cache_hit_rate

    # 速度与延迟（来自 usage_history 中带有效耗时的调用）
    rates: list[float] = []
    ttfts: list[float] = []
    weighted_completion = 0
    weighted_gen_ms = 0
    total_llm_ms = 0
    for sample in history:
        if sample.duration_ms is not None and sample.duration_ms > 0:
            total_llm_ms += sample.duration_ms
        if sample.ttft_ms is not None:
            ttfts.append(float(sample.ttft_ms))
        rate = sample.tok_per_s
        if rate is not None:
            rates.append(rate)
            win = (
                sample.generation_ms
                if sample.generation_ms is not None and sample.generation_ms >= 50
                else sample.duration_ms
            )
            if win is not None and win >= 50:
                weighted_completion += sample.completion_tokens
                weighted_gen_ms += win

    avg_tok_per_s = (
        weighted_completion / (weighted_gen_ms / 1000.0) if weighted_gen_ms > 0 else None
    )
    latest_tok_per_s = rates[-1] if rates else None
    peak_tok_per_s = max(rates) if rates else None
    p50_tok_per_s = _percentile(rates, 0.5)
    latest_ttft_ms = int(ttfts[-1]) if ttfts else None
    avg_ttft_ms = round(sum(ttfts) / len(ttfts)) if ttfts else None
    p95_ttft_ms = round(_percentile(ttfts, 0.95) or 0) if ttfts else None

    # 上下文构成与窗口占用（仅采用主链采样，避免标题/建议/压缩等辅助小请求覆盖主会话窗口）
    main_history = [s for s in history if is_main_usage_sample(s)]
    aux_history = [s for s in history if not is_main_usage_sample(s)]
    context_parts = _context_parts(session, system_prompt, tool_schemas)
    estimated_context = sum(item["tokens"] for item in context_parts)
    last_prompt = next(
        (s.prompt_tokens for s in reversed(main_history) if s.prompt_tokens > 0),
        0,
    )
    current_context = last_prompt if last_prompt > 0 else estimated_context
    context_ratio = (
        round(current_context / max_context_tokens, 4)
        if max_context_tokens and max_context_tokens > 0
        else None
    )

    # 费用与缓存节省估算
    cost_payload: dict[str, Any] | None = None
    prices = {**magpie_prices(), **{p.model: p for p in pricing}}
    if price:
        prices[price.model] = price
    groups: dict[str, TokenUsage] = {}
    for sample in history:
        name = sample.model or "unknown"
        groups[name] = groups.get(name, TokenUsage()) + TokenUsage(
            prompt_tokens=sample.prompt_tokens,
            completion_tokens=sample.completion_tokens,
            cached_tokens=sample.cached_tokens,
            total_tokens=sample.total_tokens,
            reasoning_tokens=sample.reasoning_tokens,
            cache_write_tokens=sample.cache_write_tokens,
            cache_write_5m_tokens=sample.cache_write_5m_tokens,
            cache_write_1h_tokens=sample.cache_write_1h_tokens,
            cache_write_observed_prompt_tokens=sample.cache_write_observed_prompt_tokens,
        )
    if not history and price:
        groups[price.model] = usage
    model_rows = []
    bills: list[CostBreakdown] = []
    saved = 0.0
    for name, tokens in groups.items():
        rate = prices.get(name)
        bill = calculate_cost(tokens, rate) if rate else None
        if bill and rate and bill.cache_write_cost_known:
            bills.append(bill)
            saved += max(
                0.0,
                tokens.prompt_tokens / 1_000_000 * rate.input_per_million
                - bill.input_cost
                - bill.cached_input_cost
                - bill.cache_write_cost,
            )
        model_rows.append(
            {
                "model": name,
                "price": rate.model_dump() if rate else None,
                "formatted": format_cost(bill) if bill else None,
                "tokens": tokens.total_tokens,
            }
        )
    if bills and len({b.currency for b in bills}) == 1:
        breakdown = CostBreakdown(
            sum(b.input_cost for b in bills),
            sum(b.cached_input_cost for b in bills),
            sum(b.output_cost for b in bills),
            sum(b.total_cost for b in bills),
            bills[0].currency,
            sum(b.cache_write_cost for b in bills),
        )
        cost_payload = {
            "total": breakdown.total_cost,
            "formatted": ("已定价部分 " if len(bills) < len(groups) else "")
            + format_cost(breakdown),
            "input": breakdown.input_cost,
            "cached": breakdown.cached_input_cost,
            "cacheWrite": breakdown.cache_write_cost,
            "output": breakdown.output_cost,
            "saved": saved,
            "currency": breakdown.currency,
        }

    # 逐次请求序列（供折线/柱状图与明细表渲染）
    start_idx = max(0, len(history) - series_limit)
    series: list[dict[str, Any]] = []
    for offset, sample in enumerate(history[start_idx:], start=start_idx + 1):
        series.append(
            {
                "index": offset,
                "prompt": sample.prompt_tokens,
                "cached": sample.cached_tokens,
                "uncached": sample.uncached_tokens,
                "completion": sample.completion_tokens,
                "reasoning": sample.reasoning_tokens,
                "total": sample.total_tokens,
                "cacheRate": round(sample.cache_hit_rate, 4)
                if sample.cache_hit_rate is not None
                else None,
                "tokPerSec": _round1(sample.tok_per_s),
                "ttftMs": sample.ttft_ms,
                "durationMs": sample.duration_ms,
                "generationMs": sample.generation_ms,
                "model": sample.model,
                "cost": format_cost(
                    calculate_cost(
                        TokenUsage(
                            prompt_tokens=sample.prompt_tokens,
                            completion_tokens=sample.completion_tokens,
                            cached_tokens=sample.cached_tokens,
                            cache_write_tokens=sample.cache_write_tokens,
                            cache_write_5m_tokens=sample.cache_write_5m_tokens,
                            cache_write_1h_tokens=sample.cache_write_1h_tokens,
                        ),
                        prices[sample.model],
                    )
                )
                if sample.model and sample.model in prices
                else None,
                "purpose": sample.purpose,
                "at": sample.at,
            }
        )

    # 工具统计 Top 列表
    ranked_tools = sorted(stats.tools.items(), key=lambda item: -item[1].output_chars)
    tools_payload = [
        {
            "name": name,
            "calls": tool.calls,
            "errors": tool.errors,
            "outputChars": tool.output_chars,
            "estTokens": tool.output_chars // 3,
            "maxOutputChars": tool.max_output_chars,
            "avgSeconds": round(tool.seconds / tool.calls, 2) if tool.calls else 0.0,
            "totalSeconds": round(tool.seconds, 2),
        }
        for name, tool in ranked_tools
    ]

    return {
        "usage": {
            "prompt": prompt_tokens,
            "cached": cached_tokens,
            "uncached": uncached_tokens,
            "completion": completion_tokens,
            "reasoning": reasoning_tokens,
            "visible": visible_tokens,
            "total": total_tokens,
            "subagentPrompt": sub_prompt,
            "subagentCached": sub_cached,
            "subagentCompletion": sub_completion,
            "subagentTotal": sub_total,
            "grandTotal": total_tokens + sub_total,
        },
        "cache": {
            "hitRate": round(cache_rate, 4) if cache_rate is not None else None,
            "allHitRate": round(all_cache_rate, 4) if all_cache_rate is not None else None,
            "coverage": usage.cache_coverage,
            "observedHitRate": usage.observed_cache_hit_rate,
            "observedPromptTokens": usage.observed_cache_prompt_tokens,
            "cachedTokens": cached_tokens,
            "uncachedTokens": uncached_tokens,
            "mainPromptTokens": sum(max(0, s.prompt_tokens) for s in main_history),
            "mainObservedPromptTokens": sum(s.observed_cache_prompt_tokens for s in main_history),
            "mainCachedTokens": sum(
                min(max(0, s.cached_tokens), max(0, s.prompt_tokens)) for s in main_history
            ),
            "breaks": list(stats.cache_breaks[-8:]),
            "breakCount": len(stats.cache_breaks),
        },
        "speed": {
            "latestTokPerSec": _round1(latest_tok_per_s),
            "avgTokPerSec": _round1(avg_tok_per_s),
            "p50TokPerSec": _round1(p50_tok_per_s),
            "peakTokPerSec": _round1(peak_tok_per_s),
            "latestTtftMs": latest_ttft_ms,
            "avgTtftMs": avg_ttft_ms,
            "p95TtftMs": p95_ttft_ms,
            "totalLlmMs": total_llm_ms,
            "requestCount": max(len(history), stats.requests),
            "mainRequestCount": len(main_history),
            "auxRequestCount": len(aux_history),
            "processRequests": stats.requests,
            "timedCount": len(rates),
        },
        "context": {
            "current": current_context,
            "estimated": estimated_context,
            "lastPrompt": last_prompt,
            "max": max_context_tokens,
            "ratio": context_ratio,
            "compactions": session.compaction_count,
            "parts": context_parts,
        },
        "cost": cost_payload,
        "models": model_rows,
        "tools": tools_payload,
        "deduplicatedReads": stats.deduplicated_reads,
        "series": series,
    }


def format_stats(
    session: Session,
    system_prompt: str,
    tool_schemas: list[Any],
    *,
    price: ModelPrice | None = None,
    max_context_tokens: int | None = None,
) -> str:
    """生成带字符可视化图表的 /stats 报告（用量、tok/s、缓存、上下文、工具与前缀诊断）。"""
    stats = stats_for(session)
    usage = session.usage
    snap = build_metrics_snapshot(
        session,
        max_context_tokens=max_context_tokens,
        system_prompt=system_prompt,
        tool_schemas=tool_schemas,
        price=price,
    )
    u = snap["usage"]
    c = snap["cache"]
    s = snap["speed"]
    ctx = snap["context"]

    lines = ["会话效率统计", ""]
    hit = usage.cache_hit_rate
    lines.append(
        f"用量：输入 {usage.prompt_tokens:,}（缓存命中 {usage.cached_tokens:,}"
        + (f"，{hit:.0%}" if hit is not None else "")
        + f"）· 输出 {usage.completion_tokens:,}"
        + (f"（推理 {usage.reasoning_tokens:,}）" if usage.reasoning_tokens else "")
        + f" · 本进程请求 {stats.requests} 次"
        + (f"（历史共 {s['requestCount']} 次）" if s["requestCount"] > stats.requests else "")
    )
    if u["subagentTotal"] > 0:
        lines.append(
            f"子代理累计：{u['subagentTotal']:,} tokens"
            f"（输入 {u['subagentPrompt']:,} / 缓存 {u['subagentCached']:,}"
            f" / 输出 {u['subagentCompletion']:,}）· 总计 {u['grandTotal']:,}"
        )
    if u["total"] > 0:
        bar = stacked_bar(
            [
                (u["cached"], "█"),
                (u["uncached"], "▓"),
                (u["reasoning"], "▒"),
                (u["visible"], "░"),
            ],
            width=28,
        )
        lines.append(f"  构成 [{bar}]  █缓存 ▓新输入 ▒推理 ░正文")

    # 缓存命中率仪表 + 趋势
    if c["hitRate"] is not None:
        cache_bar = _bar(u["cached"], u["prompt"], width=20)
        cache_rates = [row["cacheRate"] for row in snap["series"]]
        trend = sparkline(cache_rates, max_width=24, fixed_range=(0.0, 1.0))
        trend_text = f"  走势 {trend}" if len(snap["series"]) >= 2 else ""
        lines.append(
            f"缓存：[{cache_bar}] {c['hitRate']:5.1%}  "
            f"命中 {u['cached']:,} / 未命中 {u['uncached']:,}{trend_text}"
        )

    # 吞吐速率 tok/s + TTFT + 走势
    if s["avgTokPerSec"] is not None:
        speed_series = [row["tokPerSec"] for row in snap["series"]]
        speed_spark = sparkline(speed_series, max_width=24)
        ttft_part = f" · 平均 TTFT {s['avgTtftMs']}ms" if s["avgTtftMs"] is not None else ""
        spark_part = f"  走势 {speed_spark}" if len(speed_series) >= 2 else ""
        lines.append(
            f"速率：最近 {s['latestTokPerSec']} tok/s · 均值 {s['avgTokPerSec']} tok/s"
            f" · 峰值 {s['peakTokPerSec']} tok/s{ttft_part}{spark_part}"
        )
    elif s["requestCount"] > 0:
        lines.append("速率：暂无计时采样（仅旧历史事件，新回合起自动采集 tok/s 与 TTFT）。")

    if ctx["max"] and ctx["ratio"] is not None:
        ctx_bar = _bar(min(ctx["current"], ctx["max"]), ctx["max"], width=20)
        lines.append(
            f"窗口：[{ctx_bar}] {ctx['current']:,} / {ctx['max']:,} ({ctx['ratio']:.1%})"
            + (f" · 已压缩 {ctx['compactions']} 次" if ctx["compactions"] else "")
        )

    if snap["cost"] is not None:
        bill = snap["cost"]
        cost = CostBreakdown(
            bill["input"], bill["cached"], bill["output"], bill["total"], bill["currency"]
        )
        saved_note = (
            f"，缓存节省 ${snap['cost']['saved']:.6f}"
            if snap["cost"]["saved"] > 0 and cost.currency.upper() == "USD"
            else (
                f"，缓存节省 {cost.currency} {snap['cost']['saved']:.6f}"
                if snap["cost"]["saved"] > 0
                else ""
            )
        )
        lines.append(
            f"估算费用：{bill['formatted']}（输入 {cost.input_cost:.6f}、"
            f"缓存 {cost.cached_input_cost:.6f}、输出 {cost.output_cost:.6f}{saved_note}）"
        )

    lines.append("")
    lines.append("上下文构成（估算 tokens）：")
    parts: list[tuple[str, int]] = [(item["name"], int(item["tokens"])) for item in ctx["parts"]]
    total = sum(tokens for _, tokens in parts) or 1
    width = max(len(name) for name, _ in parts) if parts else 4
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
