"""会话效率统计的展示渲染（L3 应用服务层）。

从 ``xsgent.agent.stats`` 迁出的字符图表与 ``/stats`` 报告文案；
内核只保留数据结构与 ``build_metrics_snapshot``，展示逻辑集中在此供各前端复用。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from xsgent.agent.cost import CostBreakdown
from xsgent.agent.stats import build_metrics_snapshot, stats_for
from xsgent.config import ModelPrice

if TYPE_CHECKING:
    from xsgent.agent.session import Session

_SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


def bar(part: int, total: int, width: int = 20) -> str:
    """渲染定宽占比条（``█`` 与 ``·``）。"""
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
        token_bar = stacked_bar(
            [
                (u["cached"], "█"),
                (u["uncached"], "▓"),
                (u["reasoning"], "▒"),
                (u["visible"], "░"),
            ],
            width=28,
        )
        lines.append(f"  构成 [{token_bar}]  █缓存 ▓新输入 ▒推理 ░正文")

    # 缓存命中率仪表 + 趋势
    if c["hitRate"] is not None:
        cache_bar = bar(u["cached"], u["prompt"], width=20)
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
        ctx_bar = bar(min(ctx["current"], ctx["max"]), ctx["max"], width=20)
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
    parts: list[tuple[str, int]] = [
        (item["name"], int(item["tokens"])) for item in ctx["parts"]
    ]
    total = sum(tokens for _, tokens in parts) or 1
    width = max(len(name) for name, _ in parts) if parts else 4
    for name, tokens in parts:
        lines.append(
            f"  {name:<{width}}  {bar(tokens, total)} {tokens:>7,}  {tokens / total:5.1%}"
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
