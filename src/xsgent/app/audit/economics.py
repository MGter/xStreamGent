"""Token、费用、定价覆盖率与单位成功任务成本核算。"""

from __future__ import annotations

from typing import Any

from xsgent.agent.cost import calculate_cost, cost_to_dict
from xsgent.agent.magpie_prices import magpie_prices
from xsgent.app.audit.metrics import metric_envelope
from xsgent.config import ModelPrice
from xsgent.llm import TokenUsage


def empty_usage() -> dict[str, int]:
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cached_tokens": 0,
        "reasoning_tokens": 0,
    }


def usage_add(target: dict[str, int], raw: dict[str, Any] | None) -> None:
    if not isinstance(raw, dict):
        return
    for key in (
        "prompt_tokens",
        "completion_tokens",
        "total_tokens",
        "cached_tokens",
        "reasoning_tokens",
    ):
        try:
            target[key] += int(raw.get(key, 0) or 0)
        except (TypeError, ValueError):
            continue


def aggregate_tokens_and_cost(
    events: list[dict[str, Any]],
    llm_events: list[dict[str, Any]],
    sub_tree: list[dict[str, Any]],
    *,
    price: ModelPrice | None = None,
) -> dict[str, Any]:
    """汇总主会话/子代理 Token、按模型与用途切分、费用与费用覆盖率。"""
    main_usage = empty_usage()
    cache_counts_complete = True
    by_purpose: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}

    for ev in events:
        if ev.get("type") == "usage":
            usage_add(main_usage, ev)
            if ev.get("prompt_tokens") and ev.get("cached_tokens") is None:
                cache_counts_complete = False
            p = str(ev.get("purpose") or "main")
            entry = by_purpose.setdefault(p, {"calls": 0, **empty_usage()})
            entry["calls"] += 1
            usage_add(entry, ev)

    for ev in llm_events:
        m = str(ev["model"])
        row = by_model.setdefault(
            m,
            {
                "calls": 0,
                "duration_ms": 0,
                "errors": 0,
                "tool_calls": 0,
                "measured": 0,
                **empty_usage(),
            },
        )
        row["errors"] += int(ev.get("status") == "error")
        row["tool_calls"] += len(ev.get("tool_calls_emitted") or [])
        row["measured"] += int(bool(ev.get("usage")))
        row["calls"] += 1
        row["duration_ms"] += int(ev.get("duration_ms", 0) or 0)
        usage_add(row, ev.get("usage"))

    sub_usage = empty_usage()
    sub_cum_active_ms = 0
    for node in sub_tree:
        usage_add(sub_usage, node["usage"])
        if isinstance(node.get("active_ms"), int | float):
            sub_cum_active_ms += int(node["active_ms"])
        elif isinstance(node.get("wall_ms"), int | float):
            sub_cum_active_ms += int(node["wall_ms"])

    combined_usage = {k: main_usage[k] + sub_usage[k] for k in main_usage}
    cost_dict: dict[str, Any] | None = None
    rates = dict(magpie_prices())
    if price is not None:
        rates[price.model] = price

    for name, row in by_model.items():
        rate = rates.get(name)
        row["price"] = rate.model_dump() if rate else None
        usage = TokenUsage(**{k: row[k] for k in empty_usage()})
        row["cost"] = (
            cost_to_dict(calculate_cost(usage, rate)) if rate and row["measured"] else None
        )

    costs = [r["cost"] for r in by_model.values() if r["cost"]]
    if (
        costs
        and len(costs) == len(by_model)
        and len({c["currency"] for c in costs}) == 1
        and not sub_usage["total_tokens"]
        and sum(r["total_tokens"] for r in by_model.values()) == main_usage["total_tokens"]
    ):
        cost_dict = {k: sum(c[k] for c in costs) for k in costs[0] if k != "currency"}
        cost_dict["currency"] = costs[0]["currency"]
    elif price and not by_model:
        cost_dict = cost_to_dict(calculate_cost(TokenUsage(**main_usage), price))

    priced_models = sum(1 for r in by_model.values() if r["cost"])
    unpriced_tokens = sum(
        int(r.get("total_tokens", 0) or 0) for r in by_model.values() if not r["cost"]
    )
    cost_coverage = {
        "complete": cost_dict is not None,
        "priced_models": priced_models,
        "total_models": len(by_model),
        "unpriced_main_tokens": unpriced_tokens,
        "unpriced_subagent_tokens": int(sub_usage.get("total_tokens", 0) or 0),
    }

    total_prompt = main_usage["prompt_tokens"]
    cache_hit_rate = (
        round(main_usage["cached_tokens"] / total_prompt, 4)
        if total_prompt and cache_counts_complete
        else None
    )

    return {
        "main": main_usage,
        "subagents": sub_usage,
        "combined": combined_usage,
        "by_purpose": by_purpose,
        "by_model": by_model,
        "cost": cost_dict,
        "cost_coverage": cost_coverage,
        "cache_hit_rate": cache_hit_rate,
        "sub_cum_active_ms": sub_cum_active_ms,
        "rates": rates,
    }


def estimate_llm_events_cost(
    llm_events: list[dict[str, Any]],
    by_model: dict[str, dict[str, Any]],
    rates: dict[str, ModelPrice],
) -> dict[str, Any] | None:
    """按单个任务/回合关联的 ``llm/call`` 事件精确估算费用；若缺定价或币种不一致则返回 None。"""
    if not llm_events:
        return None
    usage_by_model: dict[str, dict[str, int]] = {}
    for ev in llm_events:
        usage = ev.get("usage")
        if not isinstance(usage, dict) or not usage:
            return None
        m = str(ev.get("model") or "unknown")
        bucket = usage_by_model.setdefault(m, empty_usage())
        usage_add(bucket, usage)
    if not usage_by_model:
        return None
    currency: str | None = None
    totals: dict[str, float] = {}
    for m, bucket in usage_by_model.items():
        rate = rates.get(m)
        if rate is None:
            raw_price = (by_model.get(m) or {}).get("price")
            if isinstance(raw_price, dict):
                rate = ModelPrice.model_validate(raw_price)
        if rate is None:
            return None
        c = cost_to_dict(calculate_cost(TokenUsage(**bucket), rate))
        cur = str(c["currency"])
        if currency is None:
            currency = cur
        elif currency != cur:
            return None
        for k, v in c.items():
            if k != "currency":
                totals[k] = totals.get(k, 0.0) + float(v)
    return {
        **{k: round(v, 8) for k, v in totals.items()},
        "currency": currency or "USD",
    }


def compute_cost_per_successful_task(
    cost_dict: dict[str, Any] | None,
    cost_coverage: dict[str, Any],
    successful_tasks: int,
    *,
    total_tasks: int = 0,
    total_tokens: int = 0,
    priced_tokens: int | None = None,
) -> dict[str, Any]:
    """计算单位成功任务成本（含费用覆盖率与 ``metric_envelope`` 元信息）。"""
    unpriced_main = int(cost_coverage.get("unpriced_main_tokens", 0) or 0)
    unpriced_sub = int(cost_coverage.get("unpriced_subagent_tokens", 0) or 0)
    if priced_tokens is None:
        priced_tokens = max(0, total_tokens - unpriced_main - unpriced_sub)
    coverage_rate: float | None
    if total_tokens > 0:
        coverage_rate = round(priced_tokens / total_tokens, 4)
    elif int(cost_coverage.get("total_models", 0) or 0) > 0:
        coverage_rate = round(
            int(cost_coverage.get("priced_models", 0) or 0)
            / int(cost_coverage.get("total_models", 0) or 1),
            4,
        )
    else:
        coverage_rate = None

    complete = bool(cost_coverage.get("complete")) and cost_dict is not None
    total_cost = float(cost_dict["total_cost"]) if complete and cost_dict is not None else None
    currency = str(cost_dict["currency"]) if cost_dict and cost_dict.get("currency") else None

    if complete and total_cost is not None and successful_tasks > 0:
        value: float | None = round(total_cost / successful_tasks, 6)
        confidence = "high" if (coverage_rate is None or coverage_rate >= 0.99) else "medium"
        unknown = False
        note = None
    else:
        value = None
        unknown = True
        confidence = "low"
        if not complete:
            note = "费用定价或子代理费用未完全覆盖，拒绝以不完整费用伪造单位成功成本。"
        elif successful_tasks <= 0:
            note = "无成功交付任务，单位成功任务成本未知。"
        else:
            note = None

    return metric_envelope(
        value,
        numerator=round(total_cost, 6) if total_cost is not None else None,
        denominator=successful_tasks,
        unknown=unknown,
        confidence=confidence,  # type: ignore[arg-type]
        basis="measured",
        note=note,
        extra={
            "currency": currency,
            "total_cost": round(total_cost, 6) if total_cost is not None else None,
            "cost_coverage_rate": coverage_rate,
            "cost_complete": complete,
            "priced_models": int(cost_coverage.get("priced_models", 0) or 0),
            "total_models": int(cost_coverage.get("total_models", 0) or 0),
            "unpriced_main_tokens": unpriced_main,
            "unpriced_subagent_tokens": unpriced_sub,
            "total_tasks": total_tasks,
        },
    )
