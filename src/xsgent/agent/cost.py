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
    """一次或累计用量的费用明细。"""

    input_cost: float  # 未命中缓存的输入
    cached_input_cost: float  # 命中缓存的部分
    output_cost: float  # 输出
    total_cost: float
    currency: str


def calculate_cost(usage: TokenUsage, price: ModelPrice) -> CostBreakdown:
    """按价格配置折算费用；忽略负数字段（异常数据不产生负费用）。"""
    prompt = max(usage.prompt_tokens, 0)
    cached = min(max(usage.cached_tokens, 0), prompt)
    uncached = prompt - cached
    completion = max(usage.completion_tokens, 0)
    cached_rate = (
        price.cached_input_per_million
        if price.cached_input_per_million is not None
        else price.input_per_million
    )
    input_cost = uncached / 1_000_000 * price.input_per_million
    cached_cost = cached / 1_000_000 * cached_rate
    output_cost = completion / 1_000_000 * price.output_per_million
    return CostBreakdown(
        input_cost=input_cost,
        cached_input_cost=cached_cost,
        output_cost=output_cost,
        total_cost=input_cost + cached_cost + output_cost,
        currency=price.currency,
    )


def cost_to_dict(cost: CostBreakdown) -> dict[str, float | str]:
    """转成便于 JSON 输出的普通字典。"""
    return {
        "input_cost": cost.input_cost,
        "cached_input_cost": cost.cached_input_cost,
        "output_cost": cost.output_cost,
        "total_cost": cost.total_cost,
        "currency": cost.currency,
    }


def format_cost(cost: CostBreakdown) -> str:
    """给终端看的金额，例如 ``$0.012345``。"""
    symbol = "$" if cost.currency.upper() == "USD" else f"{cost.currency} "
    return f"{symbol}{cost.total_cost:.6f}"
