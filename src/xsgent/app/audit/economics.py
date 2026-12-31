"""Token、费用、定价覆盖率与单位成功任务成本核算。"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from typing import Any

from xsgent.agent import magpie_prices as magpie_price_store
from xsgent.agent.cost import calculate_cost, cost_to_dict
from xsgent.app.audit.metrics import metric_envelope
from xsgent.config import ModelPrice, Settings, load_model_price_overrides
from xsgent.llm import TokenUsage


def magpie_prices() -> dict[str, ModelPrice]:
    """Stable local price lookup seam; resolve the current store snapshot."""
    return magpie_price_store.magpie_prices()


def effective_model_prices(
    settings: Settings | None = None,
    *,
    base_prices: Mapping[str, ModelPrice] | None = None,
) -> dict[str, ModelPrice]:
    """合并本机 Magpie 价格快照与用户显式 [pricing] 配置（用户配置优先，绝不臆造未定价模型）。"""
    merged = dict(magpie_prices() if base_prices is None else base_prices)
    overrides = settings.pricing if settings is not None else load_model_price_overrides()
    for item in overrides:
        merged[item.model] = item
    return merged


def price_snapshot_revision(prices: Mapping[str, ModelPrice]) -> str:
    """Internal cache key; not exported because private routes/prices are sensitive."""
    payload = {name: p.model_dump(mode="json") for name, p in prices.items()}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def empty_usage() -> dict[str, int]:
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "cached_tokens": 0,
        "reasoning_tokens": 0,
    }


def _empty_cache_write() -> dict[str, int | None]:
    return {
        "cache_write_tokens": None,
        "cache_write_5m_tokens": None,
        "cache_write_1h_tokens": None,
        "cache_write_observed_prompt_tokens": 0,
    }


def _cache_write_add(target: dict[str, int | None], raw: dict[str, Any] | None) -> None:
    if not isinstance(raw, dict):
        return
    covered = raw.get("cache_write_observed_prompt_tokens")
    if not isinstance(covered, int) or isinstance(covered, bool):
        covered = raw.get("prompt_tokens", 0) if type(raw.get("cache_write_tokens")) is int else 0
    if type(covered) is int and covered >= 0:
        target["cache_write_observed_prompt_tokens"] = (
            target.get("cache_write_observed_prompt_tokens") or 0
        ) + covered
    for key in ("cache_write_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens"):
        val = raw.get(key)
        if val is None or isinstance(val, bool):
            continue
        try:
            ival = int(val)
        except (TypeError, ValueError):
            continue
        if ival < 0:
            continue
        cur = target[key]
        target[key] = ival if cur is None else cur + ival


def _usage_from_counts(
    counts: dict[str, int],
    cache_write: Mapping[str, int | None] | None = None,
) -> TokenUsage:
    cw = cache_write or {}
    return TokenUsage(
        prompt_tokens=counts["prompt_tokens"],
        completion_tokens=counts["completion_tokens"],
        total_tokens=counts["total_tokens"],
        cached_tokens=counts["cached_tokens"],
        reasoning_tokens=counts["reasoning_tokens"],
        cache_write_tokens=cw.get("cache_write_tokens"),
        cache_write_5m_tokens=cw.get("cache_write_5m_tokens"),
        cache_write_1h_tokens=cw.get("cache_write_1h_tokens"),
        cache_write_observed_prompt_tokens=cw.get("cache_write_observed_prompt_tokens"),
    )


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


def _priced_cost(usage: TokenUsage, rate: ModelPrice) -> dict[str, Any] | None:
    bill = calculate_cost(usage, rate)
    return cost_to_dict(bill) if bill.cache_write_cost_known else None


def _sum_cost_dicts(costs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """合并同一币种的费用字典；若为空或币种不一致则返回 None。"""
    if not costs:
        return None
    currencies = {str(c["currency"]) for c in costs if c.get("currency")}
    if len(currencies) != 1:
        return None
    cur = next(iter(currencies))
    keys = [k for k in costs[0] if k != "currency"]
    merged: dict[str, Any] = {
        k: round(sum(float(c.get(k, 0.0) or 0.0) for c in costs), 8) for k in keys
    }
    merged["currency"] = cur
    return merged


def aggregate_tokens_and_cost(
    events: list[dict[str, Any]],
    llm_events: list[dict[str, Any]],
    sub_tree: list[dict[str, Any]],
    *,
    price: ModelPrice | None = None,
    prices: Mapping[str, ModelPrice] | None = None,
) -> dict[str, Any]:
    """汇总主会话/辅助/子代理 Token、按模型与用途切分、费用与费用覆盖率。"""
    main_usage = empty_usage()
    main_cache_write = _empty_cache_write()
    aux_usage = empty_usage()
    cache_counts_complete = True
    cache_observed_prompt_tokens = 0
    cache_write_counts_complete = True
    cache_write_observed_prompt_tokens = 0
    by_purpose: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_model_cw: dict[str, dict[str, int | None]] = {}
    aux_by_model: dict[str, dict[str, Any]] = {}
    aux_by_model_cw: dict[str, dict[str, int | None]] = {}

    for ev in events:
        if ev.get("type") == "usage":
            p = str(ev.get("purpose") or "main")
            entry = by_purpose.setdefault(p, {"calls": 0, **empty_usage()})
            entry["calls"] += 1
            usage_add(entry, ev)
            if p == "main":
                usage_add(main_usage, ev)
                _cache_write_add(main_cache_write, ev)
                prompt = int(ev.get("prompt_tokens") or 0)
                raw_coverage = ev.get("cache_observed_prompt_tokens")
                covered = (
                    min(prompt, max(0, int(raw_coverage)))
                    if isinstance(raw_coverage, int)
                    else prompt
                    if (ev.get("cache_reported") is True or (ev.get("cached_tokens") or 0) > 0)
                    else 0
                )
                cache_observed_prompt_tokens += covered
                if covered != prompt:
                    cache_counts_complete = False
                raw_cw_cov = ev.get("cache_write_observed_prompt_tokens")
                cw_covered = (
                    min(prompt, max(0, int(raw_cw_cov)))
                    if isinstance(raw_cw_cov, int)
                    else prompt
                    if (ev.get("cache_write_tokens") is not None)
                    else 0
                )
                cache_write_observed_prompt_tokens += cw_covered
                if cw_covered != prompt:
                    cache_write_counts_complete = False
            else:
                usage_add(aux_usage, ev)

    rates = dict(effective_model_prices() if prices is None else prices)
    if price is not None:
        rates[price.model] = price

    aux_purpose_costs: dict[str, list[dict[str, Any]]] = {}
    for ev in llm_events:
        purpose = str(ev.get("purpose") or "main")
        m = str(ev.get("model") or "unknown")
        target_map = by_model if purpose == "main" else aux_by_model
        row = target_map.setdefault(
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
        ev_usage = ev.get("usage")
        row["measured"] += int(bool(ev_usage))
        row["calls"] += 1
        row["duration_ms"] += int(ev.get("duration_ms", 0) or 0)
        usage_add(row, ev_usage)
        cw_map = by_model_cw if purpose == "main" else aux_by_model_cw
        cw_bucket = cw_map.setdefault(m, _empty_cache_write())
        _cache_write_add(cw_bucket, ev_usage if isinstance(ev_usage, dict) else None)
        if purpose != "main" and isinstance(ev_usage, dict) and ev_usage:
            rate = rates.get(m)
            if rate is not None:
                bucket = empty_usage()
                usage_add(bucket, ev_usage)
                ev_cw = _empty_cache_write()
                _cache_write_add(ev_cw, ev_usage)
                cost = _priced_cost(_usage_from_counts(bucket, ev_cw), rate)
                if cost is not None:
                    aux_purpose_costs.setdefault(purpose, []).append(cost)

    for purpose, p_costs in aux_purpose_costs.items():
        if purpose in by_purpose:
            by_purpose[purpose]["cost"] = _sum_cost_dicts(p_costs)

    cache_write_price_known = True
    for name, row in by_model.items():
        rate = rates.get(name)
        row["price"] = rate.model_dump() if rate else None
        cw_bucket = by_model_cw.get(name, _empty_cache_write())
        row["cache_write_tokens"] = cw_bucket["cache_write_tokens"]
        usage = _usage_from_counts({k: row[k] for k in empty_usage()}, cw_bucket)
        if rate and row["measured"]:
            breakdown = calculate_cost(usage, rate)
            row["cost"] = cost_to_dict(breakdown) if breakdown.cache_write_cost_known else None
            row["cache_write_cost_known"] = breakdown.cache_write_cost_known
            if not breakdown.cache_write_cost_known:
                cache_write_price_known = False
        else:
            row["cost"] = None
            row["cache_write_cost_known"] = cw_bucket["cache_write_tokens"] in (None, 0)
            cache_write_price_known &= row["cache_write_cost_known"]

    for name, row in aux_by_model.items():
        rate = rates.get(name)
        row["price"] = rate.model_dump() if rate else None
        cw_bucket = aux_by_model_cw.get(name, _empty_cache_write())
        row["cache_write_tokens"] = cw_bucket["cache_write_tokens"]
        usage = _usage_from_counts({k: row[k] for k in empty_usage()}, cw_bucket)
        row["cost"] = _priced_cost(usage, rate) if rate and row["measured"] else None

    sub_usage = empty_usage()
    sub_cum_active_ms = 0
    sub_costs: list[dict[str, Any]] = []
    subagent_unpriced_tokens = 0
    subagent_priced_models = 0
    subagent_total_models_seen: set[str] = set()
    for node in sub_tree:
        n_usage = node.get("usage") or {}
        usage_add(sub_usage, n_usage)
        if isinstance(node.get("active_ms"), int | float):
            sub_cum_active_ms += int(node["active_ms"])
        elif isinstance(node.get("wall_ms"), int | float):
            sub_cum_active_ms += int(node["wall_ms"])
        n_tok = int(n_usage.get("total_tokens", 0) or 0)
        if n_tok <= 0:
            continue
        sub_model = str(node.get("model") or "")
        if sub_model:
            subagent_total_models_seen.add(sub_model)
        sub_rate = rates.get(sub_model) if sub_model else None
        if sub_rate is not None:
            bucket = empty_usage()
            usage_add(bucket, n_usage)
            sub_cw = _empty_cache_write()
            _cache_write_add(sub_cw, n_usage)
            sub_cost = _priced_cost(_usage_from_counts(bucket, sub_cw), sub_rate)
            if sub_cost is None:
                subagent_unpriced_tokens += n_tok
            else:
                sub_costs.append(sub_cost)
                subagent_priced_models += 1
        else:
            subagent_unpriced_tokens += n_tok

    combined_usage = {k: main_usage[k] + sub_usage[k] for k in main_usage}

    main_costs = [r["cost"] for r in by_model.values() if r["cost"]]
    main_cost: dict[str, Any] | None = None
    if (
        main_costs
        and len(main_costs) == len(by_model)
        and len({c["currency"] for c in main_costs}) == 1
        and sum(r["total_tokens"] for r in by_model.values()) == main_usage["total_tokens"]
    ):
        main_cost = _sum_cost_dicts(main_costs)
    elif price and not by_model:
        breakdown = calculate_cost(_usage_from_counts(main_usage, main_cache_write), price)
        main_cost = cost_to_dict(breakdown) if breakdown.cache_write_cost_known else None
        if not breakdown.cache_write_cost_known:
            cache_write_price_known = False

    if main_cost is not None and "main" in by_purpose:
        by_purpose["main"]["cost"] = main_cost

    aux_costs = [r["cost"] for r in aux_by_model.values() if r["cost"]]
    aux_cost = (
        _sum_cost_dicts(aux_costs) if aux_costs and len(aux_costs) == len(aux_by_model) else None
    )

    subagent_cost = _sum_cost_dicts(sub_costs) if sub_costs else None
    if sub_usage["total_tokens"] == 0:
        subagent_complete = True
    else:
        subagent_complete = subagent_unpriced_tokens == 0 and subagent_cost is not None

    main_complete = main_cost is not None
    currency_mismatch = False
    cost_dict: dict[str, Any] | None = None
    if main_cost is not None:
        if subagent_cost is not None:
            if subagent_cost.get("currency") == main_cost.get("currency"):
                cost_dict = _sum_cost_dicts([main_cost, subagent_cost])
            else:
                currency_mismatch = True
                cost_dict = dict(main_cost)
        else:
            cost_dict = dict(main_cost)

    priced_models = sum(1 for r in by_model.values() if r["cost"])
    unpriced_main_tokens = sum(
        int(r.get("total_tokens", 0) or 0) for r in by_model.values() if not r["cost"]
    )
    cost_coverage = {
        "complete": main_complete and subagent_complete and not currency_mismatch,
        "main_complete": main_complete,
        "subagent_complete": subagent_complete,
        "currency_mismatch": currency_mismatch,
        "cache_write_price_known": cache_write_price_known,
        "priced_models": priced_models,
        "total_models": len(by_model),
        "unpriced_main_tokens": unpriced_main_tokens,
        "unpriced_subagent_tokens": subagent_unpriced_tokens,
        "subagent_unpriced_tokens": subagent_unpriced_tokens,
        "unpriced_tokens": unpriced_main_tokens + subagent_unpriced_tokens,
    }

    total_prompt = main_usage["prompt_tokens"]
    cache_hit_rate = (
        round(main_usage["cached_tokens"] / total_prompt, 4)
        if total_prompt and cache_counts_complete
        else None
    )

    cw_total = main_cache_write["cache_write_tokens"]
    if cw_total is None and by_model_cw:
        observed_model_cw = [
            v["cache_write_tokens"]
            for v in by_model_cw.values()
            if v["cache_write_tokens"] is not None
        ]
        if observed_model_cw:
            cw_total = sum(observed_model_cw)
    cw_cost_value: float | None = None
    if (
        main_cost is not None
        and cache_write_price_known
        and cw_total is not None
        and cache_write_counts_complete
    ):
        cw_cost_value = float(main_cost.get("cache_write_cost", 0.0) or 0.0)
    cw_cost_envelope = metric_envelope(
        cw_cost_value,
        numerator=cw_total,
        denominator=total_prompt or None,
        unknown=cw_cost_value is None,
        extra={
            "coverage": cache_write_observed_prompt_tokens / total_prompt if total_prompt else None,
            "quality": "complete" if cw_cost_value is not None else "unknown",
        },
        confidence="high" if (cache_write_counts_complete and cache_write_price_known) else "low",
        basis="estimated" if cw_cost_value is not None else None,
        note=(
            "cache_write_price_unconfigured"
            if (cw_total or 0) > 0 and not cache_write_price_known
            else ("cache_write_unobserved" if cw_total is None else None)
        ),
    )

    return {
        "main": main_usage,
        "aux": aux_usage,
        "subagents": sub_usage,
        "combined": combined_usage,
        "by_purpose": by_purpose,
        "by_model": by_model,
        "aux_by_model": aux_by_model,
        "cost": cost_dict,
        "main_cost": main_cost,
        "subagent_cost": subagent_cost,
        "aux_cost": aux_cost,
        "cost_coverage": cost_coverage,
        "cache_hit_rate": cache_hit_rate,
        "cache_reporting_coverage": (
            cache_observed_prompt_tokens / total_prompt if total_prompt else None
        ),
        "observed_cache_hit_rate": (
            main_usage["cached_tokens"] / cache_observed_prompt_tokens
            if cache_observed_prompt_tokens
            else None
        ),
        "cache_write_tokens": cw_total,
        "cache_write_5m_tokens": main_cache_write["cache_write_5m_tokens"],
        "cache_write_1h_tokens": main_cache_write["cache_write_1h_tokens"],
        "cache_write_reporting_coverage": (
            cache_write_observed_prompt_tokens / total_prompt if total_prompt else None
        ),
        "cache_write_cost_envelope": cw_cost_envelope,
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
    cw_by_model: dict[str, dict[str, int | None]] = {}
    for ev in llm_events:
        usage = ev.get("usage")
        if not isinstance(usage, dict) or not usage:
            return None
        m = str(ev.get("model") or "unknown")
        bucket = usage_by_model.setdefault(m, empty_usage())
        usage_add(bucket, usage)
        _cache_write_add(cw_by_model.setdefault(m, _empty_cache_write()), usage)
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
        c = _priced_cost(_usage_from_counts(bucket, cw_by_model.get(m)), rate)
        if c is None:
            return None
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


def _strict_attempt_usage(raw: Any) -> TokenUsage | None:
    if not isinstance(raw, dict):
        return None
    required = ("prompt_tokens", "completion_tokens", "total_tokens", "cached_tokens")
    optional = ("reasoning_tokens", "cache_write_tokens", "cache_write_5m_tokens",
                "cache_write_1h_tokens", "cache_write_observed_prompt_tokens",
                "cache_observed_prompt_tokens")
    if any(type(raw.get(k)) is not int or raw[k] < 0 for k in required):
        return None
    if any(k in raw and (type(raw[k]) is not int or raw[k] < 0) for k in optional):
        return None
    if (raw["total_tokens"] != raw["prompt_tokens"] + raw["completion_tokens"]
        or raw["cached_tokens"] > raw["prompt_tokens"]
        or raw.get("reasoning_tokens", 0) > raw["completion_tokens"]):
        return None
    bucket = empty_usage()
    usage_add(bucket, raw)
    cw = _empty_cache_write()
    _cache_write_add(cw, raw)
    return _usage_from_counts(bucket, cw)


def reconcile_physical_attempt_ledger(
    attempts: list[dict[str, Any]],
    *,
    rates: Mapping[str, ModelPrice],
    missing_logical_calls: int = 0,
) -> dict[str, Any]:
    """只以明确物理记录计价；冲突回放、不明发送、缺字段或账本覆盖不足使总账未知。"""
    unique: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()
    duplicates = 0
    for idx, ev in enumerate(attempts):
        aid = ev.get("attempt_id")
        aid = aid if isinstance(aid, str) and aid else f"unidentified:{idx}"
        if aid in unique:
            duplicates += 1
            # 忽略事件封装字段，冲突的收费事实绝不选择有利的一份。
            fields = ("request_id", "model", "sent", "status", "usage")
            if any(unique[aid].get(k) != ev.get(k) for k in fields):
                conflicts.add(aid)
            continue
        unique[aid] = ev

    entries = []
    sent_count = priced = not_sent = unknown = 0
    known_usd = 0.0
    for aid, ev in unique.items():
        sent = ev.get("sent")
        model = ev.get("model")
        rate = rates.get(model) if isinstance(model, str) else None
        usage = _strict_attempt_usage(ev.get("usage"))
        cost = None
        billing = "unknown"
        if sent is True:
            sent_count += 1
        if aid not in conflicts and sent is False:
            not_sent += 1
            billing = "not_sent"
        elif aid not in conflicts and sent is True and usage is not None and rate is not None:
            try:
                raw = ev["usage"]
                covered_cache = raw.get("cache_observed_prompt_tokens", usage.prompt_tokens)
                if (rate.cached_input_per_million is not None
                    and rate.cached_input_per_million != rate.input_per_million
                    and covered_cache != usage.prompt_tokens):
                    raise ValueError("partial cache observation")
                if not all(math.isfinite(r) and r >= 0 for r in (
                    rate.input_per_million, rate.output_per_million,
                    *(r for r in (rate.cached_input_per_million, rate.cache_write_per_million,
                                   rate.cache_write_5m_per_million, rate.cache_write_1h_per_million)
                      if r is not None),
                )):
                    raise ValueError("invalid price")
                bill = calculate_cost(usage, rate)
                if (bill.cache_write_cost_known and bill.currency.upper() == "USD"
                    and math.isfinite(bill.total_cost) and bill.total_cost >= 0):
                    cost = cost_to_dict(bill)
                    known_usd += bill.total_cost
                    priced += 1
                    billing = "priced"
            except (ValueError, TypeError, OverflowError):
                pass
        if billing == "unknown":
            unknown += 1
        entries.append({
            "attempt_id": aid,
            "request_id": ev.get("request_id"),
            "attempt": ev.get("attempt"),
            "model": model,
            "purpose": ev.get("purpose", "main"),
            "status": ev.get("status"),
            "sent": sent if type(sent) is bool else None,
            "usage": ev.get("usage") if usage is not None else None,
            "cost": cost,
            "billing": billing,
        })
    denominator = priced + unknown + missing_logical_calls
    complete = bool(denominator and unknown == 0 and missing_logical_calls == 0)
    coverage = priced / denominator if denominator else None
    return {
        "entries": entries,
        "sent_attempts": sent_count,
        "priced_attempts": priced,
        "unknown_attempts": unknown,
        "unbillable_pre_send_attempts": not_sent,
        "duplicate_attempts_skipped": duplicates,
        "conflicting_attempts": len(conflicts),
        "missing_logical_calls": missing_logical_calls,
        "complete": complete,
        "coverage": coverage,
        "known_cost_envelope": metric_envelope(
            round(known_usd, 6) if complete else None,
            numerator=priced if denominator else None,
            denominator=denominator or None,
            unknown=not complete,
            confidence="high" if complete else "low",
            basis="estimated" if priced else None,
            note="physical_observations_priced_at_local_rates",
            extra={
                "coverage": coverage,
                "known_partial_usd": round(known_usd, 6) if priced else None,
            },
        ),
    }
