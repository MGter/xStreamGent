"""D1 极简离线只读诊断视图（context / calls）。

严格约束：
- 只读消费 SessionStore 的完整事件行（``store.read_events``），绝不激活 Agent、BranchEngine
  或 SignalRouter，绝不触发任何模型请求或会话写入。
- 复用既有 ``metric_envelope`` 契约输出 ``coverage`` / ``quality`` / ``unknown``，不编造未知指标。
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any

from xsgent.agent.session import SessionStore
from xsgent.app.audit.context_roi import analyze_prefix_and_cold_starts, float_percentile
from xsgent.app.audit.economics import (
    aggregate_tokens_and_cost,
    reconcile_physical_attempt_ledger,
)
from xsgent.app.audit.metrics import metric_envelope
from xsgent.config import ModelPrice


def _optional_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _quality_from_coverage(total: int, covered: int) -> str:
    if total <= 0:
        return "empty"
    if covered >= total:
        return "high"
    return "partial"


def inspect_context(store: SessionStore, session_id: str) -> dict[str, Any]:
    """离线诊断单会话的上下文组装、前缀断裂归因与滚动折叠状态。"""
    if not store.exists(session_id):
        from xsgent.agent.session import SessionError

        raise SessionError(f"会话不存在：{session_id}")
    events = store.read_events(session_id)
    llm_events = [ev for ev in events if ev.get("type") == "llm/call"]
    context_events = [ev for ev in events if ev.get("type") in ("compaction", "compaction/decided")]
    main_ok = [
        ev
        for ev in llm_events
        if ev.get("purpose", "main") == "main" and ev.get("status", "ok") == "ok"
    ]
    prefix_analysis = analyze_prefix_and_cold_starts(llm_events, context_events=context_events)

    prompt_observed = 0
    cache_reported_calls = 0
    cache_covered_tokens = 0
    last_prompt_tokens: int | None = None
    cache_write_reported_calls = 0
    total_prompt = 0
    total_cached = 0
    cal_ratios: list[float] = []
    stock_fold_events = 0
    newly_folded_events = 0
    unique_folded_ids: set[str] = set()

    for ev in main_ok:
        raw_usage = ev.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        p_tok = _optional_nonneg_int(usage.get("prompt_tokens"))
        if p_tok is not None and p_tok > 0:
            prompt_observed += 1
            total_prompt += p_tok
        last_prompt_tokens = p_tok
        cached = _optional_nonneg_int(usage.get("cached_tokens"))
        covered = _optional_nonneg_int(usage.get("cache_observed_prompt_tokens"))
        if covered is None:
            covered = (
                (p_tok or 0) if (usage.get("cache_reported") is True or (cached or 0) > 0) else 0
            )
        if p_tok is not None and cached is not None and 0 < covered <= p_tok and cached <= covered:
            cache_reported_calls += 1
            cache_covered_tokens += covered
            total_cached += cached
        if usage.get("cache_write_tokens") is not None:
            cache_write_reported_calls += 1
        cal = ev.get("context_calibration_ratio")
        if (
            isinstance(cal, int | float)
            and not isinstance(cal, bool)
            and math.isfinite(cal)
            and cal > 0
        ):
            cal_ratios.append(float(cal))
        trimmed = ev.get("context_trimmed")
        if isinstance(trimmed, dict):
            ids = trimmed.get("rolling_tool_call_ids")
            if isinstance(ids, list) and ids:
                stock_fold_events += 1
                unique_folded_ids.update(str(cid) for cid in ids if cid)
            newly = trimmed.get("newly_folded_tool_call_ids")
            if isinstance(newly, list) and newly:
                newly_folded_events += 1

    n_main = len(main_ok)
    break_count = len(prefix_analysis["prefix_break_candidates"])
    cache_complete = (
        n_main > 0
        and prompt_observed == n_main
        and cache_covered_tokens == total_prompt
        and total_prompt > 0
    )
    hit_rate_val = round(total_cached / cache_covered_tokens, 4) if cache_covered_tokens else None
    break_rate_val = round(break_count / n_main, 4) if n_main > 0 else None
    cal_p50_val = round(float_percentile(cal_ratios, 0.5), 3) if cal_ratios else None

    return {
        "schema_version": "1.0",
        "kind": "context_diagnostics",
        "session_id": session_id,
        "coverage": {
            "llm_calls_total": len(llm_events),
            "main_calls_ok": n_main,
            "prompt_tokens_observed_calls": prompt_observed,
            "cache_reported_calls": cache_reported_calls,
            "cache_write_reported_calls": cache_write_reported_calls,
            "ratio": round(prompt_observed / n_main, 4) if n_main > 0 else 0.0,
        },
        "quality": _quality_from_coverage(n_main, prompt_observed),
        "context": {
            "last_prompt_tokens": last_prompt_tokens,
            "cumulative_prompt_tokens": total_prompt,
            "window_limit_tokens": None,
        },
        "prefix_break_reasons": prefix_analysis["prefix_break_reasons"],
        "prefix_breaks": prefix_analysis["prefix_break_candidates"],
        "wire_prefix_proof": prefix_analysis["wire_prefix_proof"],
        "rolling_fold": {
            "events_with_stock_folds": stock_fold_events,
            "events_with_new_folds": newly_folded_events,
            "unique_folded_tool_call_ids": len(unique_folded_ids),
        },
        "metrics": {
            "cache_hit_rate": metric_envelope(
                hit_rate_val,
                numerator=total_cached if cache_covered_tokens else None,
                denominator=cache_covered_tokens or None,
                unknown=hit_rate_val is None,
                confidence="high" if cache_complete else "low",
                basis="measured" if cache_covered_tokens else None,
                extra={
                    "coverage": cache_covered_tokens / total_prompt if total_prompt else None,
                    "quality": "complete"
                    if cache_complete
                    else "partial"
                    if cache_covered_tokens
                    else "unknown",
                    "full_rate_unknown": not cache_complete,
                },
            ),
            "wire_prefix_preservation_rate": prefix_analysis["wire_prefix_proof"][
                "preservation_rate"
            ],
            "prefix_break_rate": metric_envelope(
                break_rate_val,
                numerator=break_count if n_main > 0 else None,
                denominator=n_main if n_main > 0 else None,
                unknown=n_main == 0,
                confidence="high" if n_main > 0 else "low",
                basis="estimated" if n_main > 0 else None,
                note="local_assembly_candidates_not_wire_cache_misses",
            ),
            "calibration_ratio_p50": metric_envelope(
                cal_p50_val,
                numerator=len(cal_ratios),
                denominator=n_main if n_main > 0 else None,
                unknown=not cal_ratios,
                confidence="high" if len(cal_ratios) == n_main and n_main > 0 else "medium",
                basis="measured" if cal_ratios else None,
            ),
        },
    }


def inspect_calls(
    store: SessionStore,
    session_id: str,
    *,
    prices: Mapping[str, ModelPrice] | None = None,
) -> dict[str, Any]:
    """离线诊断单会话的逐次 LLM 调用账本、缓存写入统计与费用覆盖率。"""
    if not store.exists(session_id):
        from xsgent.agent.session import SessionError

        raise SessionError(f"会话不存在：{session_id}")
    events = store.read_events(session_id)
    llm_events = [ev for ev in events if ev.get("type") == "llm/call"]
    agg = aggregate_tokens_and_cost(events, llm_events, [], prices=prices)

    rows: list[dict[str, Any]] = []
    ok_calls = 0
    error_calls = 0
    measured_calls = 0
    for idx, ev in enumerate(llm_events, start=1):
        status = str(ev.get("status") or "unknown")
        if status == "ok":
            ok_calls += 1
        elif status == "error":
            error_calls += 1
        raw_usage = ev.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        if usage:
            measured_calls += 1
        rows.append(
            {
                "index": idx,
                "step": ev.get("step"),
                "turn_id": ev.get("turn_id"),
                "purpose": str(ev.get("purpose") or "main"),
                "model": ev.get("model"),
                "protocol": ev.get("protocol"),
                "status": status,
                "duration_ms": _optional_nonneg_int(ev.get("duration_ms")),
                "ttft_ms": _optional_nonneg_int(ev.get("ttft_ms")),
                "prompt_tokens": _optional_nonneg_int(usage.get("prompt_tokens")),
                "completion_tokens": _optional_nonneg_int(usage.get("completion_tokens")),
                "cached_tokens": _optional_nonneg_int(usage.get("cached_tokens")),
                "cache_write_tokens": _optional_nonneg_int(usage.get("cache_write_tokens")),
                "prefix_break_reason": ev.get("prefix_break_reason") or "none",
                "retry_count": _optional_nonneg_int(ev.get("retry_count")) or 0,
                "finish_reason": ev.get("finish_reason"),
            }
        )

    total_calls = len(llm_events)
    cost_cov = agg["cost_coverage"]
    main_cost = agg["main_cost"]
    # This view enumerates logical calls, not physical attempt billing. A retry
    # or missing usage prevents a complete-cost claim even when final usage exists.
    attempts = [ev for ev in events if ev.get("type") == "llm/attempt"]
    physical = [ev for ev in events if ev.get("type") == "llm/physical_attempt"]
    covered_ids = {ev.get("request_id") for ev in physical if isinstance(ev.get("request_id"), str)}
    missing_calls = sum(
        not isinstance(ev.get("request_id"), str)
        or not ev.get("request_id")
        or ev.get("request_id") not in covered_ids
        for ev in llm_events
    )
    # 回合中崩溃/活跃写者可能未持久化请求尾部。单独记未知，不保证账本覆盖完整。
    open_turns = {
        ev.get("turn_id") for ev in events
        if ev.get("type") == "turn/started" and isinstance(ev.get("turn_id"), str)
    } - {
        ev.get("turn_id") for ev in events
        if ev.get("type") == "turn/completed" and isinstance(ev.get("turn_id"), str)
    }
    missing_calls += len(open_turns)
    # 旧守卫记录没有物理账本，不能把它当作独立收费记录。
    attempt_ledger = reconcile_physical_attempt_ledger(
        physical, rates=agg["rates"], missing_logical_calls=missing_calls
    )
    cost_known = (
        bool(cost_cov.get("complete"))
        and isinstance(main_cost, dict)
        and main_cost.get("currency", "").upper() == "USD"
        and measured_calls == total_calls
        and total_calls > 0
        and all(
            not ev.get("retry_count")
            and not ev.get("param_fallback_count")
            and (ev.get("purpose") or "main") == "main"
            for ev in llm_events
        )
        and not any(ev.get("status") not in ("ok", "success", "completed") for ev in attempts)
    )
    known_cost_val = (
        round(float(main_cost.get("total_cost", 0.0) or 0.0), 6) if cost_known else None
    )
    hit_rate = agg["cache_hit_rate"]

    return {
        "schema_version": "1.0",
        "kind": "calls_diagnostics",
        "session_id": session_id,
        "coverage": {
            "total_calls": total_calls,
            "ok_calls": ok_calls,
            "error_calls": error_calls,
            "usage_measured_calls": measured_calls,
            "cache_reporting_coverage": agg["cache_reporting_coverage"],
            "cache_write_reporting_coverage": agg["cache_write_reporting_coverage"],
            "cost_complete": cost_known,
            "cache_write_price_known": bool(cost_cov.get("cache_write_price_known", True)),
        },
        "quality": _quality_from_coverage(total_calls, measured_calls),
        "totals": {
            **agg["main"],
            "cache_write_tokens": agg["cache_write_tokens"],
            "cache_write_5m_tokens": agg["cache_write_5m_tokens"],
            "cache_write_1h_tokens": agg["cache_write_1h_tokens"],
        },
        "metrics": {
            "cache_hit_rate": metric_envelope(
                hit_rate,
                numerator=agg["main"]["cached_tokens"] if hit_rate is not None else None,
                denominator=agg["main"]["prompt_tokens"] if hit_rate is not None else None,
                unknown=hit_rate is None,
                confidence="high" if hit_rate is not None else "low",
                basis="measured" if hit_rate is not None else None,
            ),
            "cache_write_cost": agg["cache_write_cost_envelope"],
            "known_total_cost_usd": metric_envelope(
                known_cost_val,
                unknown=not cost_known,
                confidence="high" if cost_known else "low",
                basis="estimated" if cost_known else None,
                note="local_price_estimate_logical_calls_only",
            ),
            "physical_attempt_cost_usd": attempt_ledger["known_cost_envelope"],
        },
        "calls": rows,
        "attempts": [
            {
                "request_id": ev.get("request_id"),
                "attempt": _optional_nonneg_int(ev.get("attempt")),
                "retry_layer": ev.get("retry_layer"),
                "bottom_level_attempts": _optional_nonneg_int(ev.get("bottom_level_attempts")),
                "status": ev.get("status"),
                "duration_ms": _optional_nonneg_int(ev.get("duration_ms")),
                "billing": "unknown",
            }
            for ev in attempts
        ],
        "physical_attempts": attempt_ledger["entries"],
        "attempt_ledger": {
            "sent_attempts": attempt_ledger["sent_attempts"],
            "priced_attempts": attempt_ledger["priced_attempts"],
            "unknown_attempts": attempt_ledger["unknown_attempts"],
            "unbillable_pre_send_attempts": attempt_ledger["unbillable_pre_send_attempts"],
            "duplicate_attempts_skipped": attempt_ledger["duplicate_attempts_skipped"],
            "complete": attempt_ledger["complete"],
            "conflicting_attempts": attempt_ledger["conflicting_attempts"],
            "missing_logical_calls_or_unsettled_turns": attempt_ledger["missing_logical_calls"],
            "unsettled_turns": len(open_turns),
            "coverage": attempt_ledger["coverage"],
        },
        "billing_scope": (
            "physical_attempt_ledger" if attempt_ledger["complete"]
            else "partial_physical_attempt_ledger" if physical
            else "logical_calls_only_not_complete_physical_attempt_ledger"
        ),
    }


def format_context_diagnostics_text(doc: Mapping[str, Any]) -> str:
    cov = doc["coverage"]
    metrics = doc["metrics"]
    hit = metrics["cache_hit_rate"]
    brk = metrics["prefix_break_rate"]
    hit_str = "unknown" if hit["unknown"] else f"{hit['value'] * 100:.1f}%"
    if not hit["unknown"] and hit.get("full_rate_unknown"):
        hit_str += f"（已观测部分，覆盖 {hit['coverage'] * 100:.1f}%）"
    brk_str = "unknown" if brk["unknown"] else f"{brk['value'] * 100:.1f}%"
    lines = [
        f"Context Diagnostics ({doc['session_id']})",
        f"  quality: {doc['quality']}  main_ok_calls: {cov['main_calls_ok']}  "
        f"cache_reported: {cov['cache_reported_calls']}/{cov['main_calls_ok']}",
        f"  cache_hit_rate: {hit_str}  prefix_break_rate: {brk_str}",
        f"  prefix_break_reasons: {doc['prefix_break_reasons'] or 'none'}",
        f"  rolling_fold: new_events={doc['rolling_fold']['events_with_new_folds']} "
        f"stock_events={doc['rolling_fold']['events_with_stock_folds']} "
        f"unique_ids={doc['rolling_fold']['unique_folded_tool_call_ids']}",
    ]
    return "\n".join(lines)


def format_calls_diagnostics_text(doc: Mapping[str, Any]) -> str:
    cov = doc["coverage"]
    totals = doc["totals"]
    cost_env = doc["metrics"]["known_total_cost_usd"]
    cw_env = doc["metrics"]["cache_write_cost"]
    cost_str = "unknown" if cost_env["unknown"] else f"${cost_env['value']:.6f}"
    cw_cost_str = "unknown" if cw_env["unknown"] else f"${cw_env['value']:.6f}"
    lines = [
        f"Calls Diagnostics ({doc['session_id']})",
        f"  quality: {doc['quality']}  calls: {cov['total_calls']} "
        f"(ok={cov['ok_calls']}, err={cov['error_calls']}, measured={cov['usage_measured_calls']})",
        f"  tokens: prompt={totals['prompt_tokens']} cached={totals['cached_tokens']} "
        f"cache_write={totals['cache_write_tokens']} completion={totals['completion_tokens']}",
        f"  cost: total={cost_str}  cache_write_cost={cw_cost_str}",
    ]
    for row in doc["calls"]:
        lines.append(
            f"  #{row['index']} step={row['step']} {row['purpose']} {row['model']} "
            f"status={row['status']} dur={row['duration_ms']}ms "
            f"p={row['prompt_tokens']} c={row['cached_tokens']} "
            f"cw={row['cache_write_tokens']} break={row['prefix_break_reason']}"
        )
    return "\n".join(lines)
