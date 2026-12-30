"""Token 用量折合费用：能算一次多轮对话的账。

价格来自配置文件 ``[pricing.<模型名>]``（每百万 Token），未配置时不猜价格。
缓存命中的输入 Token 是输入 Token 的子集：优先按 ``cached_input_per_million`` 计价，
没有配置时沿用普通输入价。
"""

from __future__ import annotations

from dataclasses import dataclass

from xsgent.config import ModelPrice
from xsgent.llm import TokenUsage


@dataclass(frozen=True)
class CostBreakdown:
    """一次或累计用量的费用明细（普通输入、缓存读、缓存写互斥计费）。"""

    input_cost: float  # 未命中缓存且未写入缓存的普通输入
    cached_input_cost: float  # 命中缓存读取的部分
    output_cost: float  # 输出
    total_cost: float
    currency: str
    cache_write_cost: float = 0.0  # 写入前缀缓存的部分
    cache_write_cost_known: bool = True  # 当存在缓存写入但未配置写价时为 False（绝不按 0 误算）


def _cache_write_cost(usage: TokenUsage, price: ModelPrice, cache_write: int) -> tuple[float, bool]:
    if cache_write <= 0:
        return 0.0, True

    w5 = min(max(usage.cache_write_5m_tokens or 0, 0), cache_write)
    w1 = min(max(usage.cache_write_1h_tokens or 0, 0), max(0, cache_write - w5))
    rem = max(0, cache_write - w5 - w1)

    total = 0.0
    known = True

    if w5 > 0:
        rate_5m = (
            price.cache_write_5m_per_million
            if price.cache_write_5m_per_million is not None
            else price.cache_write_per_million
        )
        if rate_5m is None:
            known = False
            rate_5m = price.input_per_million
        total += w5 / 1_000_000 * rate_5m

    if w1 > 0:
        rate_1h = (
            price.cache_write_1h_per_million
            if price.cache_write_1h_per_million is not None
            else price.cache_write_per_million
        )
        if rate_1h is None:
            known = False
            rate_1h = price.input_per_million
        total += w1 / 1_000_000 * rate_1h

    if rem > 0:
        rate_rem = price.cache_write_per_million
        if rate_rem is None:
            known = False
            rate_rem = price.input_per_million
        total += rem / 1_000_000 * rate_rem

    return total, known


def calculate_cost(usage: TokenUsage, price: ModelPrice) -> CostBreakdown:
    """按价格配置折算费用；普通输入、缓存读与缓存写互斥计费，忽略负数字段。"""
    prompt = max(usage.prompt_tokens, 0)
    cached = min(max(usage.cached_tokens, 0), prompt)
    raw_write = max(usage.cache_write_tokens, 0) if usage.cache_write_tokens is not None else 0
    cache_write = min(raw_write, max(0, prompt - cached))
    uncached = max(0, prompt - cached - cache_write)
    completion = max(usage.completion_tokens, 0)
    cached_rate = (
        price.cached_input_per_million
        if price.cached_input_per_million is not None
        else price.input_per_million
    )
    input_cost = uncached / 1_000_000 * price.input_per_million
    cached_cost = cached / 1_000_000 * cached_rate
    write_cost, write_known = _cache_write_cost(usage, price, cache_write)
    output_cost = completion / 1_000_000 * price.output_per_million
    return CostBreakdown(
        input_cost=input_cost,
        cached_input_cost=cached_cost,
        output_cost=output_cost,
        total_cost=input_cost + cached_cost + write_cost + output_cost,
        currency=price.currency,
        cache_write_cost=write_cost,
        cache_write_cost_known=write_known and usage.cache_write_price_known(price),
    )


def cost_to_dict(cost: CostBreakdown) -> dict[str, float | str]:
    """转成便于 JSON 输出的普通字典。"""
    return {
        "input_cost": cost.input_cost,
        "cached_input_cost": cost.cached_input_cost,
        "cache_write_cost": cost.cache_write_cost,
        "output_cost": cost.output_cost,
        "total_cost": cost.total_cost,
        "currency": cost.currency,
    }


def format_cost(cost: CostBreakdown) -> str:
    """给终端看的金额，例如 ``$0.012345``。"""
    symbol = "$" if cost.currency.upper() == "USD" else f"{cost.currency} "
    return (
        f"{symbol}{cost.total_cost:.6f}"
        if cost.cache_write_cost_known
        else "费用未知（缓存写入未完整计价）"
    )
