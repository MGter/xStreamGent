"""上下文驻留成本、读取消费效率、压缩后重读、前缀缓存与模型可靠性分析。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from xsgent.agent.context_snapshots import (
    ContextSnapshotStore,
    default_context_snapshot_store,
)
from xsgent.agent.kernel.context_pipeline import classify_prefix_break_reason
from xsgent.agent.kernel.contracts import PREFIX_BREAK_REASONS
from xsgent.app.audit.events import (
    EDIT_TOOLS,
    READ_TOOLS,
    TTL_EXPIRY_GAP_MS,
    event_paths,
    parse_iso,
)
from xsgent.app.audit.redact import redact_obj


def float_percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * pct)))
    return ordered[idx]


def calibration_stats(ratios: list[float]) -> dict[str, Any]:
    if not ratios:
        return {"samples": 0, "ratio_p50": None, "ratio_p95": None, "mean_bias_pct": None}
    mean_ratio = sum(ratios) / len(ratios)
    return {
        "samples": len(ratios),
        "ratio_p50": round(float_percentile(ratios, 0.5), 3),
        "ratio_p95": round(float_percentile(ratios, 0.95), 3),
        "mean_bias_pct": round((mean_ratio - 1.0) * 100, 1),
    }


COLD_START_ATTRIBUTIONS: tuple[str, ...] = (
    "first",
    "route_switch",
    "tools_changed",
    "system_prefix_changed",
    "compaction",
    "idle_expiry",
    "unknown",
)


def _compaction_between(compactions: list[float], prev_at: object, cur_at: object) -> bool:
    t_prev = parse_iso(prev_at)
    t_cur = parse_iso(cur_at)
    if t_prev is None or t_cur is None:
        return False
    a, b = t_prev.timestamp(), t_cur.timestamp()
    return any(a < ts <= b for ts in compactions)


def _classify_cold_start(
    prev: dict[str, Any] | None,
    ev: dict[str, Any],
    *,
    gap_ms: int | None,
    compaction_between: bool,
) -> str:
    """区分首次/换路由/工具变化/系统前缀变化/压缩/疑似空闲过期/未知；证据不足保留 unknown。"""
    if prev is None:
        return "first"
    prev_model = prev.get("model")
    cur_model = ev.get("model")
    if prev_model and cur_model and prev_model != cur_model:
        return "route_switch"
    sections = [
        str(s).strip().lower() for s in (ev.get("prefix_changed_sections") or []) if str(s).strip()
    ]
    if compaction_between or any("compact" in s or "summary" in s or "摘要" in s for s in sections):
        return "compaction"
    if any("tool" in s or "工具" in s for s in sections):
        return "tools_changed"
    if any(
        any(
            k in s
            for k in (
                "system",
                "prompt",
                "instruction",
                "persona",
                "系统",
                "人设",
                "指令",
                "规则",
            )
        )
        for s in sections
    ):
        return "system_prefix_changed"
    if gap_ms is not None and gap_ms >= TTL_EXPIRY_GAP_MS:
        return "idle_expiry"
    return "unknown"


def _gap_between(previous: dict[str, Any] | None, ev: dict[str, Any]) -> int | None:
    raw_gap = ev.get("gap_ms")
    if isinstance(raw_gap, int | float) and raw_gap >= 0:
        return round(float(raw_gap))
    if previous is None:
        return None
    t_prev = parse_iso(previous.get("at"))
    t_cur = parse_iso(ev.get("at"))
    if t_prev is None or t_cur is None:
        return None
    diff_ms = round((t_cur - t_prev).total_seconds() * 1000)
    return diff_ms if diff_ms >= 0 else None


def _valid_wire_proof(raw: Any) -> bool:
    if not isinstance(raw, Mapping) or raw.get("schema_version") != "2.0":
        return False
    if raw.get("basis") != "outbound_http_json_hmac":
        return False
    def digest(value: Any) -> bool:
        return (isinstance(value, str) and len(value) == 64
                and all(c in "0123456789abcdef" for c in value))
    hashes = raw.get("prefix_hashes")
    count = raw.get("message_count")
    truncated = raw.get("prefix_hashes_truncated")
    return (
        digest(raw.get("compat_domain_sha256")) and digest(raw.get("system_tools_sha256"))
        and isinstance(hashes, list) and len(hashes) <= 256
        and all(digest(h) for h in hashes)
        and type(count) is int and count > 0 and count >= len(hashes)
        and type(truncated) is bool and truncated == (count > len(hashes))
        and bool(hashes)
    )


def analyze_wire_prefix_proof(
    llm_events: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Verify real outbound wire prefix continuity and breaks within compatible domains."""
    from xsgent.app.audit.metrics import metric_envelope

    observed_calls = 0
    comparable_transitions = 0
    preserved_transitions = 0
    broken_transitions = 0
    domain_switch_transitions = 0
    unknown_transitions = 0
    breaks: list[dict[str, Any]] = []
    prev_proof: Mapping[str, Any] | None = None
    seen_main = 0

    for ev in llm_events:
        if ev.get("purpose", "main") != "main" or ev.get("status", "ok") != "ok":
            continue
        seen_main += 1
        raw_proof = ev.get("wire_prefix_proof")
        proof: Mapping[str, Any] | None = raw_proof if _valid_wire_proof(raw_proof) else None
        if proof is not None and proof.get("request_id") != ev.get("request_id"):
            proof = None
        if proof is not None:
            observed_calls += 1
        if seen_main > 1:
            if prev_proof is None or proof is None:
                unknown_transitions += 1
            else:
                prev_domain = prev_proof.get("compat_domain_sha256")
                cur_domain = proof.get("compat_domain_sha256")
                if not prev_domain or not cur_domain:
                    unknown_transitions += 1
                elif prev_domain != cur_domain:
                    domain_switch_transitions += 1
                else:
                    comparable_transitions += 1
                    prev_sys = prev_proof.get("system_tools_sha256")
                    cur_sys = proof.get("system_tools_sha256")
                    prev_hashes = prev_proof.get("prefix_hashes")
                    cur_hashes = proof.get("prefix_hashes")
                    if (
                        not isinstance(prev_sys, str)
                        or not isinstance(cur_sys, str)
                        or not isinstance(prev_hashes, list)
                        or not isinstance(cur_hashes, list)
                    ):
                        unknown_transitions += 1
                        comparable_transitions -= 1
                    elif prev_sys != cur_sys:
                        broken_transitions += 1
                        breaks.append(
                            {
                                "at": ev.get("at"),
                                "step": ev.get("step"),
                                "turn_id": ev.get("turn_id"),
                                "stage": "system_or_tools",
                                "common_prefix_messages": 0,
                                "first_diverged_index": 0,
                                "prev_message_count": prev_proof.get("message_count"),
                                "cur_message_count": proof.get("message_count"),
                            }
                        )
                    elif (
                        len(cur_hashes) >= len(prev_hashes)
                        and cur_hashes[: len(prev_hashes)] == prev_hashes
                        and not prev_proof.get("prefix_hashes_truncated")
                    ):
                        preserved_transitions += 1
                    else:
                        common = 0
                        limit = min(len(prev_hashes), len(cur_hashes))
                        while common < limit and prev_hashes[common] == cur_hashes[common]:
                            common += 1
                        if (
                            common == len(prev_hashes)
                            and prev_proof.get("prefix_hashes_truncated")
                            and len(cur_hashes) >= len(prev_hashes)
                        ):
                            # Truncated beyond prefix_hashes window; cannot prove tail continuity
                            unknown_transitions += 1
                            comparable_transitions -= 1
                        else:
                            broken_transitions += 1
                            breaks.append(
                                {
                                    "at": ev.get("at"),
                                    "step": ev.get("step"),
                                    "turn_id": ev.get("turn_id"),
                                    "stage": "message_prefix_mutated",
                                    "common_prefix_messages": common,
                                    "first_diverged_index": common,
                                    "prev_message_count": prev_proof.get("message_count"),
                                    "cur_message_count": proof.get("message_count"),
                                    }
                            )
        prev_proof = proof

    rate_val = (
        round(preserved_transitions / comparable_transitions, 4)
        if comparable_transitions > 0
        else None
    )
    return {
        "basis": "outbound_http_json_hmac",
        "observed_calls": observed_calls,
        "comparable_transitions": comparable_transitions,
        "preserved_transitions": preserved_transitions,
        "broken_transitions": broken_transitions,
        "domain_switch_transitions": domain_switch_transitions,
        "unknown_transitions": unknown_transitions,
        "breaks": breaks,
        "preservation_rate": metric_envelope(
            rate_val,
            numerator=preserved_transitions if comparable_transitions > 0 else None,
            denominator=comparable_transitions if comparable_transitions > 0 else None,
            unknown=comparable_transitions == 0,
            confidence="high" if comparable_transitions > 0 and unknown_transitions == 0 else "low",
            basis="measured" if comparable_transitions > 0 else None,
            note="local_payload_prefix_not_provider_cache_hit",
            extra={
                "coverage": comparable_transitions / (seen_main - 1) if seen_main > 1 else None,
                "unknown_transitions": unknown_transitions,
                "domain_switch_transitions": domain_switch_transitions,
            },
        ),
    }

def analyze_prefix_and_cold_starts(
    llm_events: list[dict[str, Any]],
    *,
    context_events: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """分析前缀缓存破坏、同模型跨轮冷启动与大上下文零缓存归因（设计 0030 P1-2）。"""
    prefix_breaks: list[dict[str, Any]] = []
    cold_starts: list[dict[str, Any]] = []
    cold_start_events: list[dict[str, Any]] = []
    zero_cache_large: list[dict[str, Any]] = []
    missing_cache_info_count = 0
    attribution_counts: Counter[str] = Counter()
    prefix_break_reason_counts: Counter[str] = Counter()
    prefix_break_candidates: list[dict[str, Any]] = []
    seen_folded_ids: set[str] = set()
    unexpected_cold_starts_count = 0
    ttl_cold_starts_count = 0
    previous: dict[str, Any] | None = None
    compaction_times: list[float] = []
    for ctx_ev in context_events or ():
        kind = ctx_ev.get("type")
        if kind == "compaction" or (
            kind == "compaction/decided" and ctx_ev.get("outcome") == "done"
        ):
            parsed = parse_iso(ctx_ev.get("at"))
            if parsed is not None:
                compaction_times.append(parsed.timestamp())

    for ev in llm_events:
        if ev.get("purpose", "main") != "main" or ev.get("status", "ok") != "ok":
            continue
        turn = ev.get("turn_id")
        raw_usage = ev.get("usage")
        usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
        if "cached_tokens" not in usage:
            missing_cache_info_count += 1
        explicit_zero = "cached_tokens" in usage and usage.get("cached_tokens") == 0
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        gap_ms = _gap_between(previous, ev)
        compacted = (
            _compaction_between(compaction_times, previous.get("at"), ev.get("at"))
            if previous is not None
            else False
        )
        attribution = _classify_cold_start(
            previous, ev, gap_ms=gap_ms, compaction_between=compacted
        )
        if explicit_zero and prompt_tokens >= 1024:
            cold_start_events.append(
                {
                    "turn_id": turn,
                    "model": ev.get("model"),
                    "at": ev.get("at"),
                    "prompt_tokens": prompt_tokens,
                    "gap_ms": gap_ms,
                    "attribution": attribution,
                }
            )
            attribution_counts[attribution] += 1
        if explicit_zero and prompt_tokens > 100_000:
            zero_cache_large.append(
                {
                    "turn_id": turn,
                    "model": ev.get("model"),
                    "at": ev.get("at"),
                    "prompt_tokens": prompt_tokens,
                    "gap_ms": gap_ms,
                    "attribution": attribution,
                }
            )
        scope = "unknown"
        if previous and previous.get("turn_id") and turn:
            scope = "within_turn" if previous["turn_id"] == turn else "cross_turn"
            if (
                scope == "cross_turn"
                and ev.get("model")
                and ev["model"] == previous.get("model")
                and prompt_tokens >= 1024
                and explicit_zero
            ):
                if gap_ms is None:
                    cause = "unknown"
                elif gap_ms >= TTL_EXPIRY_GAP_MS:
                    cause = "ttl_expiry"
                else:
                    cause = "unexpected_miss"
                if cause == "ttl_expiry":
                    ttl_cold_starts_count += 1
                else:
                    unexpected_cold_starts_count += 1
                cold_starts.append(
                    {
                        "turn_id": turn,
                        "model": ev["model"],
                        "at": ev.get("at"),
                        "gap_ms": gap_ms,
                        "cause": cause,
                        "attribution": attribution,
                    }
                )
        trimmed = ev.get("context_trimmed")
        trimmed_dict: dict[str, Any] = trimmed if isinstance(trimmed, dict) else {}
        raw_folded_ids = trimmed_dict.get("rolling_tool_call_ids")
        folded_ids = (
            [str(cid) for cid in raw_folded_ids if cid] if isinstance(raw_folded_ids, list) else []
        )
        raw_newly_folded = trimmed_dict.get("newly_folded_tool_call_ids")
        # Recompute from successful observations when stock IDs are present.
        # A failed assembly or process restart must not double-count stock.
        candidate_ids = (
            folded_ids
            if isinstance(raw_folded_ids, list)
            else (
                [cid for cid in raw_newly_folded if isinstance(cid, str)]
                if isinstance(raw_newly_folded, list)
                else []
            )
        )
        newly_folded_count = len(set(candidate_ids) - seen_folded_ids)
        seen_folded_ids.update(candidate_ids)
        model_or_route_changed = bool(
            previous is not None
            and (
                (
                    previous.get("model")
                    and ev.get("model")
                    and previous.get("model") != ev.get("model")
                )
                or (
                    previous.get("provider")
                    and ev.get("provider")
                    and previous.get("provider") != ev.get("provider")
                )
            )
        )
        hard_trimmed = bool(
            (trimmed_dict.get("dropped_turns") or 0)
            or (trimmed_dict.get("hard_shortened_tools") or 0)
            or (trimmed_dict.get("dropped_messages") or 0)
        )
        explicit_reason = ev.get("prefix_break_reason")
        if (
            isinstance(explicit_reason, str)
            and explicit_reason in PREFIX_BREAK_REASONS
            and explicit_reason != "none"
            and not model_or_route_changed
            and (explicit_reason != "rolling_tool_fold" or newly_folded_count > 0)
        ):
            break_reason = explicit_reason
        else:
            break_reason = classify_prefix_break_reason(
                prefix_changed=bool(ev.get("prefix_changed")),
                prefix_changed_sections=ev.get("prefix_changed_sections") or (),
                newly_folded_count=newly_folded_count,
                model_or_route_changed=model_or_route_changed,
                manual_compacted=compacted,
                hard_trimmed=hard_trimmed,
            )
        if break_reason != "none" or ev.get("prefix_changed"):
            final_reason = break_reason if break_reason != "none" else "unknown"
            prefix_break_reason_counts[final_reason] += 1
            prefix_break_candidates.append(
                {
                    "at": ev.get("at"),
                    "step": ev.get("step"),
                    "turn_id": turn,
                    "scope": scope,
                    "sections": ev.get("prefix_changed_sections") or [],
                    "reason": final_reason,
                    "basis": "local_assembly_candidate",
                    "newly_folded_tools": newly_folded_count,
                }
            )
            if ev.get("prefix_changed"):
                # Keep the historical RSI/sensor input limited to actual local
                # prompt/schema changes; do not promote candidate folds to misses.
                prefix_breaks.append(prefix_break_candidates[-1])
        previous = ev

    return {
        "prefix_breaks": prefix_breaks,
        "prefix_break_candidates": prefix_break_candidates,
        "prefix_break_reasons": {
            key: prefix_break_reason_counts[key]
            for key in PREFIX_BREAK_REASONS
            if key != "none" and prefix_break_reason_counts.get(key)
        },
        "same_model_cold_starts": cold_starts,
        "unexpected_cold_starts_count": unexpected_cold_starts_count,
        "ttl_cold_starts_count": ttl_cold_starts_count,
        "cold_start_events": cold_start_events,
        "zero_cache_large": zero_cache_large,
        "cold_start_attribution": {
            key: attribution_counts[key]
            for key in COLD_START_ATTRIBUTIONS
            if attribution_counts.get(key)
        },
        "missing_cache_info_count": missing_cache_info_count,
        "wire_prefix_proof": analyze_wire_prefix_proof(llm_events),
    }


def analyze_llm_reliability(llm_events: list[dict[str, Any]]) -> dict[str, Any]:
    """聚合静默上下文裁剪、Token 估算校准、finish_reason 与按协议/模型重试可靠性。"""
    calls_trimmed = 0
    hard_trim_calls = 0
    rolling_fold_calls = 0
    unknown_trim_calls = 0
    rolling_fold_exposures = 0
    rolling_unique_ids: set[str] = set()
    hard_shortened_total = 0
    dropped_turns_total = 0
    shortened_tools_total = 0
    dropped_messages_total = 0

    cal_ratios: list[float] = []
    cal_by_model: dict[str, list[float]] = {}

    finish_counts: Counter[str] = Counter()
    finish_by_model: dict[str, Counter[str]] = {}
    total_retry_count = 0
    total_retry_backoff_ms = 0
    retried_calls = 0
    retries_by_protocol: dict[str, dict[str, int]] = {}
    retries_by_model: dict[str, dict[str, int]] = {}
    proto_acc: dict[str, dict[str, Any]] = {}

    for ev in llm_events:
        ct = ev.get("context_trimmed")
        if isinstance(ct, dict):
            dt = int(ct.get("dropped_turns", 0) or 0)
            st = int(ct.get("shortened_tools", 0) or 0)
            dm = int(ct.get("dropped_messages", 0) or 0)
            if dt > 0 or st > 0 or dm > 0:
                calls_trimmed += 1
                if "rolling_compacted_tools" in ct and "hard_shortened_tools" in ct:
                    hard_st = max(0, int(ct.get("hard_shortened_tools", 0) or 0))
                    rolling_st = max(0, int(ct.get("rolling_compacted_tools", 0) or 0))
                    hard_shortened_total += hard_st
                    if dt > 0 or dm > 0 or hard_st:
                        hard_trim_calls += 1
                    if rolling_st:
                        rolling_fold_calls += 1
                        rolling_fold_exposures += rolling_st
                        raw_ids = ct.get("rolling_tool_call_ids")
                        if isinstance(raw_ids, list):
                            rolling_unique_ids.update(
                                call_id
                                for call_id in raw_ids
                                if isinstance(call_id, str) and call_id
                            )
                elif dt > 0 or dm > 0:
                    hard_trim_calls += 1
                elif st > 0:
                    # Historical events cannot distinguish hard shortening from rolling exposure.
                    unknown_trim_calls += 1
                dropped_turns_total += dt
                shortened_tools_total += st
                dropped_messages_total += dm

        usage = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
        est_tok = ev.get("estimated_prompt_tokens")
        act_tok = usage.get("prompt_tokens") if isinstance(usage, dict) else None
        mname = str(ev.get("model") or "unknown")
        if (
            isinstance(est_tok, int | float)
            and est_tok > 0
            and isinstance(act_tok, int | float)
            and act_tok > 0
        ):
            ratio = float(est_tok) / float(act_tok)
            cal_ratios.append(ratio)
            cal_by_model.setdefault(mname, []).append(ratio)

        fr = ev.get("finish_reason")
        if isinstance(fr, str) and fr.strip():
            fr_norm = fr.strip().lower()
            finish_counts[fr_norm] += 1
            finish_by_model.setdefault(mname, Counter())[fr_norm] += 1

        rc_val = int(ev.get("retry_count", 0) or 0)
        rb_val = int(ev.get("retry_backoff_ms", 0) or 0)
        total_retry_count += rc_val
        total_retry_backoff_ms += rb_val
        if rc_val > 0:
            retried_calls += 1

        if str(ev.get("purpose") or "main") != "main":
            continue
        proto = str(ev.get("protocol") or "unknown")
        rp = retries_by_protocol.setdefault(
            proto, {"retry_count": 0, "retry_backoff_ms": 0, "retried_calls": 0}
        )
        rp["retry_count"] += rc_val
        rp["retry_backoff_ms"] += rb_val
        if rc_val > 0:
            rp["retried_calls"] += 1

        rm = retries_by_model.setdefault(
            mname, {"retry_count": 0, "retry_backoff_ms": 0, "retried_calls": 0}
        )
        rm["retry_count"] += rc_val
        rm["retry_backoff_ms"] += rb_val
        if rc_val > 0:
            rm["retried_calls"] += 1

        pa = proto_acc.setdefault(
            proto,
            {
                "calls": 0,
                "errors": 0,
                "retries": 0,
                "retry_backoff_ms": 0,
                "ttft_sum": 0,
                "ttft_cnt": 0,
                "dur_sum": 0,
                "dur_cnt": 0,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "cache_complete": True,
            },
        )
        pa["calls"] += 1
        if ev.get("status") == "error":
            pa["errors"] += 1
        pa["retries"] += rc_val
        pa["retry_backoff_ms"] += rb_val
        if isinstance(ev.get("ttft_ms"), int | float):
            pa["ttft_sum"] += int(ev["ttft_ms"])
            pa["ttft_cnt"] += 1
        if isinstance(ev.get("duration_ms"), int | float):
            pa["dur_sum"] += int(ev["duration_ms"])
            pa["dur_cnt"] += 1
        if isinstance(usage, dict) and usage.get("prompt_tokens"):
            pa["prompt_tokens"] += int(usage.get("prompt_tokens", 0) or 0)
            if usage.get("cached_tokens") is None:
                pa["cache_complete"] = False
            else:
                pa["cached_tokens"] += int(usage.get("cached_tokens", 0) or 0)

    by_protocol_summary: dict[str, dict[str, Any]] = {}
    for proto, pa in sorted(proto_acc.items()):
        by_protocol_summary[proto] = {
            "calls": pa["calls"],
            "errors": pa["errors"],
            "retries": pa["retries"],
            "retry_backoff_ms": pa["retry_backoff_ms"],
            "avg_ttft_ms": round(pa["ttft_sum"] / pa["ttft_cnt"]) if pa["ttft_cnt"] else None,
            "avg_duration_ms": round(pa["dur_sum"] / pa["dur_cnt"]) if pa["dur_cnt"] else None,
            "cache_hit_rate": (
                round(pa["cached_tokens"] / pa["prompt_tokens"], 4)
                if pa["prompt_tokens"] and pa["cache_complete"]
                else None
            ),
        }

    return {
        "context_trimmed": {
            "definition_version": "context-trim-v3",
            "calls_trimmed": calls_trimmed,
            "hard_trim_calls": hard_trim_calls,
            "rolling_fold_calls": rolling_fold_calls,
            "rolling_fold_exposures": rolling_fold_exposures,
            "rolling_unique_outputs": len(rolling_unique_ids),
            "unknown_trim_calls": unknown_trim_calls,
            "hard_shortened_tools_total": hard_shortened_total,
            "dropped_turns_total": dropped_turns_total,
            "shortened_tools_total": shortened_tools_total,
            "dropped_messages_total": dropped_messages_total,
        },
        "token_estimator_calibration": {
            **calibration_stats(cal_ratios),
            "by_model": {m: calibration_stats(rs) for m, rs in sorted(cal_by_model.items())},
        },
        "llm_reliability": {
            "finish_reasons": {
                "counts": dict(finish_counts),
                "length_truncations": int(finish_counts.get("length", 0)),
                "by_model": {m: dict(cnt) for m, cnt in sorted(finish_by_model.items())},
            },
            "retries": {
                "total_retry_count": total_retry_count,
                "total_retry_backoff_ms": total_retry_backoff_ms,
                "retried_calls": retried_calls,
                "by_protocol": retries_by_protocol,
                "by_model": retries_by_model,
            },
            "by_protocol": by_protocol_summary,
        },
    }


def analyze_context_residency_and_reads(
    events: list[dict[str, Any]],
    tool_events: list[dict[str, Any]],
    call_args_by_id: dict[str, dict[str, Any]],
    *,
    is_legacy: bool = False,
) -> dict[str, Any]:
    """分析压缩后重读率、Token-Steps 驻留成本、读取消费效率及重复读取损耗明细。"""
    pre_read_files: set[str] = set()
    active_reread_win: dict[str, Any] | None = None
    compactions_analyzed = 0
    reread_pre_total = 0
    reread_hits_total = 0
    reread_sample_files: set[str] = set()
    reread_waste_events: list[dict[str, Any]] = []

    residency_active: list[dict[str, Any]] = []
    residency_totals: dict[str, dict[str, int]] = {}

    all_read_files: set[str] = set()
    read_files_used: set[str] = set()
    read_file_chars: dict[str, int] = {}
    read_file_ms: dict[str, int] = {}
    read_file_turns: dict[str, str | None] = {}
    # 重复全量读取（未编辑且非 dedup_hit）
    active_read_since_edit: set[str] = set()
    duplicate_read_events: list[dict[str, Any]] = []

    def _flush_reread_win() -> None:
        nonlocal active_reread_win, reread_pre_total, reread_hits_total
        if active_reread_win is None:
            return
        reread_pre_total += len(active_reread_win["pre_files"])
        reread_hits_total += len(active_reread_win["reread"])
        reread_sample_files.update(active_reread_win["reread"])
        active_reread_win = None

    def _flush_residency() -> None:
        for item in residency_active:
            rt = residency_totals.setdefault(
                item["tool"], {"token_steps": 0, "calls": 0, "surviving_steps_sum": 0}
            )
            rt["token_steps"] += item["est_tokens"] * item["surviving_steps"]
            rt["calls"] += 1
            rt["surviving_steps_sum"] += item["surviving_steps"]
        residency_active.clear()

    def _mark_text_refs(text: str) -> None:
        if not text or not all_read_files:
            return
        for p in all_read_files - read_files_used:
            base = p.rsplit("/", 1)[-1]
            if p in text or (len(base) >= 3 and base in text):
                read_files_used.add(p)

    def _handle_tool_record(rec: dict[str, Any]) -> None:
        nonlocal active_reread_win
        tname = str(rec.get("tool") or "")
        tstatus = str(rec.get("status") or "ok")
        tpaths = event_paths(rec, call_args_by_id)
        out_chars = int(rec.get("output_chars", 0) or 0)
        exec_ms = int(rec["exec_ms"]) if isinstance(rec.get("exec_ms"), int | float) else 0
        turn_id = rec.get("turn_id") if isinstance(rec.get("turn_id"), str) else None
        is_dedup = tstatus == "dedup_hit" or bool(rec.get("dedup_hit"))
        if out_chars > 0:
            residency_active.append(
                {"tool": tname, "est_tokens": max(1, out_chars // 3), "surviving_steps": 0}
            )
        is_read = tname in READ_TOOLS
        if active_reread_win is not None:
            active_reread_win["remaining"] -= 1
            if is_read and not is_dedup:
                hit_paths = [p for p in tpaths if p in active_reread_win["pre_files"]]
                if hit_paths:
                    active_reread_win["reread"].update(hit_paths)
                    reread_waste_events.append(
                        {
                            "turn_id": turn_id,
                            "paths": hit_paths,
                            "exec_ms": exec_ms,
                            "est_tokens": out_chars // 3 if out_chars > 0 else 0,
                        }
                    )
            if active_reread_win["remaining"] <= 0:
                _flush_reread_win()
        if is_read:
            for p in tpaths:
                if p in active_read_since_edit and not is_dedup and tstatus == "ok":
                    duplicate_read_events.append(
                        {
                            "turn_id": turn_id,
                            "path": p,
                            "exec_ms": exec_ms,
                            "est_tokens": out_chars // 3 if out_chars > 0 else 0,
                        }
                    )
                if tstatus == "ok" and not is_dedup:
                    active_read_since_edit.add(p)
                    read_file_chars.setdefault(p, 0)
                    read_file_chars[p] += out_chars
                    read_file_ms.setdefault(p, 0)
                    read_file_ms[p] += exec_ms
                    read_file_turns.setdefault(p, turn_id)
            if tstatus == "ok":
                pre_read_files.update(tpaths)
                all_read_files.update(tpaths)
        elif tname in EDIT_TOOLS and tstatus == "ok":
            for p in tpaths:
                active_read_since_edit.discard(p)
                if p in all_read_files:
                    read_files_used.add(p)
        elif tname == "run_command" and isinstance(rec.get("cmd"), dict):
            cmd_preview = str(rec["cmd"].get("command_preview") or "")
            cid = str(rec.get("call_id") or "")
            if cid in call_args_by_id:
                cmd_preview = f"{cmd_preview} {call_args_by_id[cid]['args'].get('command', '')}"
            _mark_text_refs(cmd_preview)

    legacy_by_cid: dict[str, dict[str, Any]] = (
        {str(rec.get("call_id") or ""): rec for rec in tool_events if rec.get("call_id")}
        if is_legacy
        else {}
    )

    for ev in events:
        et = ev.get("type")
        if et == "compaction":
            _flush_reread_win()
            _flush_residency()
            active_read_since_edit.clear()
            compactions_analyzed += 1
            if pre_read_files:
                active_reread_win = {
                    "pre_files": set(pre_read_files),
                    "remaining": 10,
                    "reread": set(),
                }
                pre_read_files.clear()
        elif et == "llm/call":
            if ev.get("purpose", "main") == "main":
                for item in residency_active:
                    item["surviving_steps"] += 1
        elif et == "tool/executed":
            _handle_tool_record(ev)
        elif et == "message":
            msg = ev.get("message")
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            if role == "assistant":
                content = msg.get("content")
                if isinstance(content, str) and content:
                    _mark_text_refs(content)
            elif is_legacy and role == "tool":
                cid = str(msg.get("tool_call_id") or "")
                lrec = legacy_by_cid.get(cid)
                if lrec is not None:
                    _handle_tool_record(lrec)

    _flush_reread_win()
    _flush_residency()

    residency_by_tool = [
        {
            "tool": tname,
            "token_steps": rt["token_steps"],
            "calls": rt["calls"],
            "avg_surviving_steps": round(rt["surviving_steps_sum"] / rt["calls"], 2),
        }
        for tname, rt in sorted(residency_totals.items(), key=lambda kv: -kv[1]["token_steps"])[:10]
    ]
    wasted_files = sorted(all_read_files - read_files_used)
    wasted_read_files = len(wasted_files)
    wasted_read_details = [
        {
            "path": p,
            "turn_id": read_file_turns.get(p),
            "exec_ms": read_file_ms.get(p, 0),
            "est_tokens": read_file_chars.get(p, 0) // 3,
        }
        for p in wasted_files
    ]

    return {
        "post_compaction_reread": {
            "compactions_analyzed": compactions_analyzed,
            "pre_files": reread_pre_total,
            "reread_files": reread_hits_total,
            "reread_rate": (
                round(reread_hits_total / reread_pre_total, 4) if reread_pre_total else None
            ),
            "sample_files": sorted(reread_sample_files)[:10],
        },
        "residency_cost": {
            "total_token_steps": sum(rt["token_steps"] for rt in residency_totals.values()),
            "by_tool": residency_by_tool,
        },
        "read_efficiency": {
            "files_read": len(all_read_files),
            "files_used": len(read_files_used),
            "wasted_read_files": wasted_read_files,
            "wasted_read_rate": (
                round(wasted_read_files / len(all_read_files), 4) if all_read_files else None
            ),
        },
        "_waste_details": {
            "duplicate_reads": duplicate_read_events,
            "wasted_reads": wasted_read_details,
            "post_compaction_rereads": reread_waste_events,
        },
    }


def analyze_context_attribution(events: list[dict[str, Any]]) -> dict[str, Any]:
    """消费 ``context/snapshot`` 与 ``llm/call``，计算提示词段驻留成本与冷启动归因。"""
    snapshots_count = 0
    main_steps = 0
    sys_tokens_cur = 0
    tools_tokens_cur = 0
    sys_token_steps = 0
    tools_token_steps = 0
    sys_samples: list[int] = []
    tools_samples: list[int] = []
    cur_sections: list[dict[str, Any]] = []
    section_hashes: dict[str, str] = {}
    section_stats: dict[str, dict[str, Any]] = {}
    prefix_change_events = 0
    cold_start_tokens_attributed = 0
    cold_start_by_section: dict[str, dict[str, Any]] = {}

    for ev in events:
        et = ev.get("type")
        if et == "context/snapshot":
            snapshots_count += 1
            raw_sys = ev.get("system_prompt_tokens")
            raw_tools = ev.get("tools_schema_tokens")
            if isinstance(raw_sys, int | float) and raw_sys >= 0:
                sys_tokens_cur = int(raw_sys)
                sys_samples.append(sys_tokens_cur)
            if isinstance(raw_tools, int | float) and raw_tools >= 0:
                tools_tokens_cur = int(raw_tools)
                tools_samples.append(tools_tokens_cur)
            raw_secs = ev.get("prefix_sections")
            if isinstance(raw_secs, list):
                new_secs: list[dict[str, Any]] = []
                for sec in raw_secs:
                    if not isinstance(sec, dict):
                        continue
                    title = str(sec.get("title") or "").strip()
                    if not title:
                        continue
                    tok = int(sec.get("tokens", 0) or 0)
                    digest = str(sec.get("hash") or "")
                    slot = section_stats.setdefault(
                        title,
                        {
                            "title": title,
                            "token_steps": 0,
                            "surviving_steps": 0,
                            "tokens_sum": 0,
                            "samples": 0,
                            "max_tokens": 0,
                            "change_count": 0,
                        },
                    )
                    if title in section_hashes and digest and section_hashes[title] != digest:
                        slot["change_count"] += 1
                    if digest:
                        section_hashes[title] = digest
                    slot["tokens_sum"] += tok
                    slot["samples"] += 1
                    slot["max_tokens"] = max(slot["max_tokens"], tok)
                    new_secs.append({"title": title, "tokens": tok})
                cur_sections = new_secs
        elif et == "llm/call" and str(ev.get("purpose") or "main") == "main":
            main_steps += 1
            sys_token_steps += sys_tokens_cur
            tools_token_steps += tools_tokens_cur
            for sec in cur_sections:
                slot = section_stats.get(sec["title"])
                if slot is not None:
                    slot["token_steps"] += sec["tokens"]
                    slot["surviving_steps"] += 1
            if ev.get("prefix_changed"):
                prefix_change_events += 1
                raw_u = ev.get("usage")
                usage: dict[str, Any] = raw_u if isinstance(raw_u, dict) else {}
                p_tok = int(usage.get("prompt_tokens", 0) or 0)
                c_tok = int(usage.get("cached_tokens", 0) or 0)
                uncached = max(0, p_tok - c_tok)
                cold_start_tokens_attributed += uncached
                changed_secs = [
                    str(s) for s in (ev.get("prefix_changed_sections") or ()) if str(s).strip()
                ]
                if not changed_secs:
                    changed_secs = ["unknown"]
                share = round(uncached / len(changed_secs)) if uncached else 0
                for sname in changed_secs:
                    cs_slot = cold_start_by_section.setdefault(
                        sname, {"section": sname, "count": 0, "uncached_tokens": 0}
                    )
                    cs_slot["count"] += 1
                    cs_slot["uncached_tokens"] += share

    prefix_sections_out = [
        {
            "title": s["title"],
            "token_steps": s["token_steps"],
            "surviving_steps": s["surviving_steps"],
            "avg_tokens": round(s["tokens_sum"] / s["samples"]) if s["samples"] else None,
            "max_tokens": s["max_tokens"],
            "change_count": s["change_count"],
        }
        for s in sorted(section_stats.values(), key=lambda x: (-x["token_steps"], x["title"]))
    ]
    cold_start_out = sorted(
        cold_start_by_section.values(),
        key=lambda x: (-x["uncached_tokens"], -x["count"], x["section"]),
    )
    return {
        "snapshots_count": snapshots_count,
        "main_steps_observed": main_steps,
        "system_prompt_token_steps": sys_token_steps,
        "tools_schema_token_steps": tools_token_steps,
        "avg_system_prompt_tokens": (
            round(sum(sys_samples) / len(sys_samples)) if sys_samples else None
        ),
        "avg_tools_schema_tokens": (
            round(sum(tools_samples) / len(tools_samples)) if tools_samples else None
        ),
        "prefix_sections": prefix_sections_out,
        "prefix_change_events": prefix_change_events,
        "cold_start_tokens_attributed": cold_start_tokens_attributed,
        "cold_start_by_section": cold_start_out,
    }


def build_step_curve(llm_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "step": idx,
            "model": ev["model"],
            "at": ev.get("at"),
            "purpose": ev.get("purpose", "main"),
            "prompt_tokens": int((ev.get("usage") or {}).get("prompt_tokens", 0) or 0),
            "cached_tokens": int((ev.get("usage") or {}).get("cached_tokens", 0) or 0),
            "completion_tokens": int((ev.get("usage") or {}).get("completion_tokens", 0) or 0),
            "duration_ms": ev.get("duration_ms"),
            "ttft_ms": ev.get("ttft_ms"),
            "prefix_changed": bool(ev.get("prefix_changed")),
        }
        for idx, ev in enumerate(llm_events, start=1)
        if ev.get("purpose", "main") == "main"
    ]


def _first_changed_section(
    prev_sections: Sequence[Mapping[str, Any]],
    cur_sections: Sequence[Mapping[str, Any]],
) -> str | None:
    """按位置逐段对比 ``(title, hash)``，返回首个发生变化的段落标题。"""
    for idx, cur in enumerate(cur_sections):
        if idx >= len(prev_sections):
            return str(cur.get("title") or "") or None
        prev = prev_sections[idx]
        if prev.get("title") != cur.get("title") or prev.get("hash") != cur.get("hash"):
            return str(cur.get("title") or "") or None
    if len(prev_sections) > len(cur_sections):
        return "（末尾段被移除）"
    return None


def build_context_snapshot_timeline(
    events: Sequence[Mapping[str, Any]],
    *,
    store: ContextSnapshotStore | None = None,
) -> list[dict[str, Any]]:
    """从 ``context/snapshot`` 事件提取有序快照时间线并标注本地原文可用性与变化点。"""
    snap_store = store if store is not None else default_context_snapshot_store()
    timeline: list[dict[str, Any]] = []
    prev: dict[str, Any] | None = None

    for ev in events:
        if ev.get("type") != "context/snapshot":
            continue
        raw_prompt_hash = ev.get("prompt_hash")
        prompt_hash = (
            raw_prompt_hash.strip()
            if isinstance(raw_prompt_hash, str) and raw_prompt_hash.strip()
            else None
        )
        raw_tools_hash = ev.get("tools_hash")
        tools_hash = (
            raw_tools_hash.strip()
            if isinstance(raw_tools_hash, str) and raw_tools_hash.strip()
            else None
        )
        raw_sys = ev.get("system_prompt_tokens")
        raw_tools = ev.get("tools_schema_tokens")
        sys_tokens = int(raw_sys) if isinstance(raw_sys, int | float) and raw_sys >= 0 else None
        tools_tokens = (
            int(raw_tools) if isinstance(raw_tools, int | float) and raw_tools >= 0 else None
        )
        prefix_sections: list[dict[str, Any]] = []
        raw_secs = ev.get("prefix_sections")
        if isinstance(raw_secs, list):
            for sec in raw_secs:
                if not isinstance(sec, Mapping):
                    continue
                title = str(sec.get("title") or "").strip()
                if not title:
                    continue
                prefix_sections.append(
                    {
                        "title": title,
                        "hash": str(sec.get("hash") or ""),
                        "tokens": int(sec.get("tokens", 0) or 0),
                    }
                )

        prompt_available = bool(prompt_hash and snap_store.has_snapshot("prompt", prompt_hash))
        tools_available = bool(tools_hash and snap_store.has_snapshot("tools", tools_hash))
        prev_prompt_hash = prev["prompt_hash"] if prev is not None else None
        prev_tools_hash = prev["tools_hash"] if prev is not None else None
        prompt_changed = bool(prev is not None and prompt_hash != prev_prompt_hash)
        tools_changed = bool(prev is not None and tools_hash != prev_tools_hash)
        first_changed = (
            _first_changed_section(prev["prefix_sections"], prefix_sections)
            if prev is not None and prefix_sections
            else None
        )

        entry: dict[str, Any] = {
            "at": ev.get("at"),
            "turn_id": ev.get("turn_id"),
            "prompt_hash": prompt_hash,
            "tools_hash": tools_hash,
            "system_prompt_tokens": sys_tokens,
            "tools_schema_tokens": tools_tokens,
            "prefix_sections": prefix_sections,
            "prompt_available": prompt_available,
            "tools_available": tools_available,
            "prev_prompt_hash": prev_prompt_hash,
            "prev_tools_hash": prev_tools_hash,
            "prompt_changed": prompt_changed,
            "tools_changed": tools_changed,
            "first_changed_section": first_changed,
        }
        timeline.append(entry)
        prev = entry

    return timeline


def summarize_cache_miss_reasons(
    context_and_cache: Mapping[str, Any],
    llm_events: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """汇总前缀缓存未命中归因与 Prompt Token 缓存统计。"""
    prefix_breaks = context_and_cache.get("prefix_breaks")
    prefix_break_count = len(prefix_breaks) if isinstance(prefix_breaks, list) else 0

    cold_starts = context_and_cache.get("same_model_cold_starts")
    raw_ttl = context_and_cache.get("ttl_cold_starts_count")
    raw_unexp = context_and_cache.get("unexpected_cold_starts_count")
    if isinstance(raw_ttl, int) and not isinstance(raw_ttl, bool):
        ttl_expiry_count = raw_ttl
    elif isinstance(cold_starts, list):
        ttl_expiry_count = sum(
            1
            for item in cold_starts
            if isinstance(item, Mapping) and item.get("cause") == "ttl_expiry"
        )
    else:
        ttl_expiry_count = 0

    if isinstance(raw_unexp, int) and not isinstance(raw_unexp, bool):
        unexpected_miss_count = raw_unexp
    elif isinstance(cold_starts, list):
        unexpected_miss_count = sum(
            1
            for item in cold_starts
            if isinstance(item, Mapping) and item.get("cause") != "ttl_expiry"
        )
    else:
        unexpected_miss_count = 0

    first_request_count = 0
    total_prompt_tokens = 0
    total_cached_tokens = 0
    total_uncached_tokens = 0
    seen_first = False

    for ev in llm_events:
        if ev.get("purpose", "main") != "main" or ev.get("status", "ok") != "ok":
            continue
        if not seen_first:
            first_request_count = 1
            seen_first = True
        raw_usage = ev.get("usage")
        usage: Mapping[str, Any] = raw_usage if isinstance(raw_usage, Mapping) else {}
        p_tok = max(0, int(usage.get("prompt_tokens", 0) or 0))
        c_raw = usage.get("cached_tokens")
        c_tok = max(0, min(p_tok, int(c_raw or 0))) if c_raw is not None else 0
        total_prompt_tokens += p_tok
        total_cached_tokens += c_tok
        total_uncached_tokens += max(0, p_tok - c_tok)

    return {
        "ttl_expiry_count": ttl_expiry_count,
        "prefix_break_count": prefix_break_count,
        "unexpected_miss_count": unexpected_miss_count,
        "first_request_count": first_request_count,
        "total_prompt_tokens": total_prompt_tokens,
        "total_cached_tokens": total_cached_tokens,
        "total_uncached_tokens": total_uncached_tokens,
        "cold_start_attribution": dict(context_and_cache.get("cold_start_attribution") or {}),
        "zero_cache_large_count": len(context_and_cache.get("zero_cache_large") or []),
        "missing_cache_info_count": int(context_and_cache.get("missing_cache_info_count") or 0),
    }


def diff_context_snapshots(
    kind: Literal["prompt", "tools"],
    from_hash: str | None,
    to_hash: str | None,
    *,
    redact: bool = True,
    store: ContextSnapshotStore | None = None,
) -> dict[str, Any]:
    """对比两份上下文快照并在返回前按 ``redact`` 执行审计脱敏。"""
    src_hash = (from_hash or "").strip()
    dst_hash = (to_hash or "").strip()
    if not src_hash or not dst_hash:
        missing = [h for h in (src_hash, dst_hash) if h]
        empty_res: dict[str, Any] = {
            "kind": kind,
            "from_hash": src_hash,
            "to_hash": dst_hash,
            "available": False,
            "missing": missing,
            "unified_diff": "",
            "truncated": False,
        }
        if kind == "prompt":
            empty_res["first_changed_section"] = None
            empty_res["changed_sections"] = []
        else:
            empty_res["added_tools"] = []
            empty_res["removed_tools"] = []
            empty_res["modified_tools"] = []
        return empty_res

    snap_store = store if store is not None else default_context_snapshot_store()
    result = snap_store.diff_snapshots(kind, src_hash, dst_hash)
    if redact:
        return dict(redact_obj(result, profile="standard"))
    return result
