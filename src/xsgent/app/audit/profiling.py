"""PR C 工程剖析与评测窄化脱敏证据包（不改变预算安全语义）。

提供：
1. ``merge_intervals``：按 wall-time 合并重叠区间，防止并发耗时被重复计入墙钟时间。
2. ``profile_execution_spans``：拆分预算等待、API 首字、推理流输出、工具执行、依赖/join、
   分支开销的 wall-time 与累计 busy-time、关键路径、按执行单元的模型/档位、
   上下文最后一次窗口 gauge（与累计 token counter、tok·step 严格区分）及未知价格/结算覆盖。
3. ``build_sanitized_evidence_pack``：白名单窄化脱敏评测证据包，仅保留任务契约摘要、
   判定类别、计量、事件拓扑与稳定匿名 ID，严禁包含原始日志、命令、凭据或绝对路径。
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

EVIDENCE_PACK_SCHEMA_VERSION = 1

SPAN_CATEGORIES: tuple[str, ...] = (
    "budget_wait",
    "api_ttft",
    "reasoning_stream",
    "logical_stream",
    "tool",
    "dependency_join",
    "branch_overhead",
)

_FORBIDDEN_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unix_home_path", re.compile(r"(?:/Users/|/home/|/root/|/working_dir/)[^\s\"']+")),
    ("windows_abs_path", re.compile(r"[A-Za-z]:\\\\[^\s\"']+")),
    ("url_with_host", re.compile(r"https?://[^\s\"']+")),
    ("secret_token", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{8,}|Bearer\s+[A-Za-z0-9._-]{8,})")),
)


def _finite_nonneg(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        fval = float(value)
    except OverflowError:
        return None
    if not math.isfinite(fval) or fval < 0.0:
        return None
    return fval


def _nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def merge_intervals(intervals: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """合并重叠或相邻的 ``(start_ms, end_ms)`` 区间，返回有序互不重叠列表。"""
    cleaned: list[tuple[float, float]] = []
    for start, end in intervals:
        s = _finite_nonneg(start)
        e = _finite_nonneg(end)
        if s is None or e is None or e < s:
            continue
        cleaned.append((s, e))
    if not cleaned:
        return []
    cleaned.sort(key=lambda pair: (pair[0], pair[1]))
    merged: list[tuple[float, float]] = [cleaned[0]]
    for s, e in cleaned[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def intervals_wall_ms(intervals: Sequence[tuple[float, float]]) -> float:
    """计算合并区间后的真实 wall-time（毫秒），不重复计算并发重叠时段。"""
    merged = merge_intervals(intervals)
    return round(sum(e - s for s, e in merged), 3)


def intervals_busy_ms(intervals: Sequence[tuple[float, float]]) -> float:
    """计算所有有效区间的累计 busy-time（毫秒）。"""
    total = 0.0
    for start, end in intervals:
        s = _finite_nonneg(start)
        e = _finite_nonneg(end)
        if s is None or e is None or e < s:
            continue
        total += e - s
    return round(total, 3)


def _span_interval(span: Mapping[str, Any]) -> tuple[float, float] | None:
    s = _finite_nonneg(span.get("start_ms"))
    e = _finite_nonneg(span.get("end_ms"))
    if s is not None and e is not None and e >= s:
        return (s, e)
    dur = _finite_nonneg(span.get("duration_ms"))
    if s is not None and dur is not None:
        return (s, s + dur)
    return None


def profile_execution_spans(spans: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """对执行跨度列表做 wall-time / busy-time / 关键路径 / 单元级窗口与累计计数器剖析。"""
    all_intervals: list[tuple[float, float]] = []
    by_category: dict[str, list[tuple[float, float]]] = {cat: [] for cat in SPAN_CATEGORIES}
    other_intervals: list[tuple[float, float]] = []

    units_intervals: dict[str, list[tuple[float, float]]] = {}
    units_meta: dict[str, dict[str, Any]] = {}
    settlement_counts: dict[str, int] = {
        "settled": 0,
        "cancelled": 0,
        "timeout": 0,
        "unknown": 0,
        "error": 0,
        "restarted": 0,
    }
    known_price_calls = 0
    unknown_price_calls = 0

    for span in sorted(spans, key=lambda span: (_span_interval(span) or (float("inf"), 0))[0]):
        unit_id = str(span.get("unit_id") or "root")
        unit_rec = units_meta.setdefault(
            unit_id,
            {
                "unit_id": unit_id,
                "model": None,
                "reasoning_effort": None,
                "last_context_window_tokens": None,
                "peak_context_window_tokens": None,
                "cumulative_input_tokens": 0,
                "cumulative_output_tokens": 0,
                "cumulative_cache_read_tokens": 0,
                "cumulative_cache_write_tokens": 0,
                "cumulative_reasoning_tokens": 0,
                "cumulative_total_tokens": 0,
                "tok_step": 0,
                "steps": 0,
                "usage_samples": 0,
                "usage_known_samples": {},
                "known_price_calls": 0,
                "unknown_price_calls": 0,
            },
        )
        if span.get("model"):
            unit_rec["model"] = str(span["model"])
        if span.get("reasoning_effort"):
            unit_rec["reasoning_effort"] = str(span["reasoning_effort"])

        interval = _span_interval(span)
        kind = str(span.get("kind") or "other")
        if interval is not None:
            all_intervals.append(interval)
            units_intervals.setdefault(unit_id, []).append(interval)
            if kind in by_category:
                by_category[kind].append(interval)
            else:
                other_intervals.append(interval)

        outcome = span.get("outcome")
        if isinstance(outcome, str) and outcome in settlement_counts:
            settlement_counts[outcome] += 1
        elif outcome is not None:
            settlement_counts["unknown"] += 1

        if "price_known" in span and isinstance(span["price_known"], bool):
            if span["price_known"]:
                known_price_calls += 1
                unit_rec["known_price_calls"] += 1
            else:
                unknown_price_calls += 1
                unit_rec["unknown_price_calls"] += 1

        # 严格区分：上下文最后一次窗口 gauge vs 累计 tokens counter vs tok·step
        ctx_win = _nonneg_int(span.get("context_window_tokens"))
        if ctx_win is not None:
            unit_rec["last_context_window_tokens"] = ctx_win
            prev_peak = unit_rec["peak_context_window_tokens"]
            unit_rec["peak_context_window_tokens"] = (
                ctx_win if prev_peak is None else max(prev_peak, ctx_win)
            )
            unit_rec["tok_step"] += ctx_win
            unit_rec["steps"] += 1

        usage = span.get("usage")
        if isinstance(usage, Mapping):
            unit_rec["usage_samples"] += 1
            values: dict[str, int | None] = {}
            for dest, names in (
                ("input", ("input_tokens", "prompt_tokens")),
                ("output", ("output_tokens", "completion_tokens")),
                ("cache_read", ("cache_read_tokens", "cached_tokens")),
                ("cache_write", ("cache_write_tokens",)),
                ("reasoning", ("reasoning_tokens",)),
                ("total", ("total_tokens",)),
            ):
                value = next((_nonneg_int(usage[k]) for k in names if k in usage), None)
                values[dest] = value
            inp, out = values["input"], values["output"]
            if values["total"] is None and inp is not None and out is not None:
                values["total"] = inp + out
            for name, value in values.items():
                if value is not None:
                    key = f"cumulative_{name}_tokens"
                    unit_rec[key] += value
                    counts = unit_rec["usage_known_samples"]
                    counts[name] = counts.get(name, 0) + 1

    total_wall_ms = intervals_wall_ms(all_intervals)
    total_busy_ms = intervals_busy_ms(all_intervals)
    parallelism_ratio = (
        round(total_busy_ms / total_wall_ms, 3) if total_wall_ms > 0.0 else None
    )

    phases: dict[str, dict[str, float]] = {}
    for cat, ivs in by_category.items():
        phases[cat] = {
            "wall_time_ms": intervals_wall_ms(ivs),
            "busy_time_ms": intervals_busy_ms(ivs),
            "span_count": float(len(ivs)),
        }
    if other_intervals:
        phases["other"] = {
            "wall_time_ms": intervals_wall_ms(other_intervals),
            "busy_time_ms": intervals_busy_ms(other_intervals),
            "span_count": float(len(other_intervals)),
        }

    # 计算每个单元的 wall-time 与 busy-time，并识别关键路径主导单元
    per_unit_out: dict[str, dict[str, Any]] = {}
    dominant_unit: str | None = None
    dominant_wall = -1.0
    for uid, meta in sorted(units_meta.items()):
        u_ivs = units_intervals.get(uid, [])
        u_wall = intervals_wall_ms(u_ivs)
        u_busy = intervals_busy_ms(u_ivs)
        if u_wall > dominant_wall:
            dominant_wall = u_wall
            dominant_unit = uid
        price_total = meta["known_price_calls"] + meta["unknown_price_calls"]
        for key in tuple(meta):
            if key.startswith("cumulative_"):
                name = key.removeprefix("cumulative_").removesuffix("_tokens")
                if not meta["usage_known_samples"].get(name):
                    meta[key] = None
        if not meta["steps"]:
            meta["tok_step"] = None
        per_unit_out[uid] = {
            **meta,
            "wall_time_ms": u_wall,
            "busy_time_ms": u_busy,
            "price_coverage": (
                round(meta["known_price_calls"] / price_total, 4) if price_total > 0 else None
            ),
        }

    total_price_calls = known_price_calls + unknown_price_calls
    return {
        "wall_time_ms": total_wall_ms,
        "busy_time_ms": total_busy_ms,
        "parallelism_ratio": parallelism_ratio,
        "measurement": "observed_interval_union_and_sum_including_waits",
        "merged_intervals": merge_intervals(all_intervals),
        "phases": phases,
        "critical_path": {
            "status": "unknown",  # spans alone do not establish a causal dependency DAG
            "total_wall_ms": None,
            "observed_wall_ms": total_wall_ms,
            "dominant_unit_id": dominant_unit,
            "dominant_unit_wall_ms": round(dominant_wall, 3) if dominant_wall >= 0.0 else 0.0,
        },
        "settlement_counts": settlement_counts,
        "price_coverage": (
            round(known_price_calls / total_price_calls, 4) if total_price_calls > 0 else None
        ),
        "unknown_price_calls": unknown_price_calls,
        "per_unit": per_unit_out,
    }


def _classify_verdict(attempt: Mapping[str, Any]) -> str:
    if attempt.get("passed") is True:
        return "pass"
    budget_reasons = attempt.get("budget_failure_reasons")
    if isinstance(budget_reasons, list) and budget_reasons:
        return (
            "budget_admission_rejected" if budget_reasons == ["price_unavailable"]
            else "budget_settlement_unknown"
        )
    reason = str(attempt.get("stop_reason") or attempt.get("error_kind") or "").lower()
    if "cancel" in reason:
        return "cancelled"
    if "timeout" in reason or attempt.get("exit_code") == 124:
        return "timeout"
    if "budget" in reason:
        return "budget_exceeded"
    if attempt.get("execution_ok") is False:
        return "execution_failed"
    if attempt.get("verification_ok") is False:
        return "check_failed"
    return "unknown"


_SAFE_STRATEGIES = {"single", "subagent_readonly", "subagent_worktree", "swarm_verified"}
_SAFE_REASONS = {
    "missing_session_id", "session_file_missing", "session_file_empty", "corrupt_jsonl",
    "no_execution_events", "observer_error", "review_waived", "missing_verifier", "self_review",
    "review_target_mismatch", "review_invalid", "missing_check_evidence", "worktree_mismatch",
    "stale_workspace_revision", "check_receipt_failed", "rejected_without_reverify",
    "missing_worker", "missing_review", "workers_without_verified_review",
    "missing_parent_retrieval", "final_revision_unverified", "legacy_swarm_unverified",
}
DIAGNOSTIC_REASON_CODES: frozenset[str] = frozenset(
    {
        "bootstrap_conflict",
        "test_not_run",
        "test_query_only",
        "no_test_executed",
        "revision_changed",
        "receipt_unavailable",
        "budget_admission_rejected",
        "budget_settlement_unknown",
        "workspace_structure_changed",
        "strategy_not_adhered",
    }
)


def classify_attempt_diagnostics(
    rec: Mapping[str, Any], *, strategy: str | None = None
) -> list[str]:
    """将评测样本映射为受控诊断词表（仅保留枚举代码，绝不透出原始路径/命令/日志）。"""
    codes: set[str] = set()
    existing = rec.get("diagnostic_reasons")
    if isinstance(existing, Sequence) and not isinstance(existing, str | bytes):
        for item in existing:
            if isinstance(item, str) and item in DIAGNOSTIC_REASON_CODES:
                codes.add(item)

    check_output = str(rec.get("check_output") or "")
    lower_out = check_output.lower()
    if ("agents.md" in lower_out or "xsgent.md" in lower_out) and (
        "白名单" in check_output or "unexpected" in lower_out or "not allowed" in lower_out
    ):
        codes.add("bootstrap_conflict")

    budget_reasons = rec.get("budget_failure_reasons")
    if isinstance(budget_reasons, list) and budget_reasons:
        if budget_reasons == ["price_unavailable"]:
            codes.add("budget_admission_rejected")
        else:
            codes.add("budget_settlement_unknown")
    if "目录结构不应改变" in check_output or ".xsgent/handoffs/" in check_output:
        codes.add("workspace_structure_changed")
    if rec.get("strategy_adhered") is False:
        codes.add("strategy_not_adhered")

    obs = rec.get("strategy_observed")
    strat = strategy or (str(rec.get("strategy")) if rec.get("strategy") else None)
    if isinstance(obs, Mapping):
        telemetry_known = obs.get("telemetry_status") == "known"
        raw_unverified = obs.get("unverified_reasons")
        unverified = (
            {str(r) for r in raw_unverified if isinstance(r, str)}
            if isinstance(raw_unverified, Sequence) and not isinstance(raw_unverified, str | bytes)
            else set()
        )
        receipts = _nonneg_int(obs.get("verified_check_receipts")) or 0
        verifiers_spawned = _nonneg_int(obs.get("verifiers_spawned")) or 0
        needs_verifier = strat == "swarm_verified" or verifiers_spawned > 0

        if not telemetry_known:
            codes.add("receipt_unavailable")
        elif needs_verifier and receipts == 0:
            if (
                obs.get("revision_changed") is True
                or "stale_workspace_revision" in unverified
            ):
                codes.add("revision_changed")
            if obs.get("test_query_only") is True:
                codes.add("test_query_only")
            if obs.get("no_test_executed") is True:
                codes.add("no_test_executed")
            if not (codes & {"revision_changed", "test_query_only", "no_test_executed"}):
                if (
                    obs.get("verifier_reran_checks") is False
                ):
                    codes.add("test_not_run")
                else:
                    codes.add("receipt_unavailable")
    elif strat == "swarm_verified":
        codes.add("receipt_unavailable")

    return sorted(codes)


def _sanitize_observer(obs: Any) -> dict[str, Any]:
    if not isinstance(obs, Mapping):
        return {"telemetry_status": "unknown"}
    status = obs.get("telemetry_status")
    out: dict[str, Any] = {
        "telemetry_status": status if status in ("known", "unknown") else "unknown"
    }
    for key in (
        "observer_version", "subagents_spawned", "workers_spawned", "verifiers_spawned",
        "review_targets_matched", "verified_check_receipts", "valid_approvals",
        "valid_rejections", "unverified_reviews", "waived_reviews",
    ):
        if key in obs:
            out[key] = _nonneg_int(obs[key])
    for key in (
        "branch_used", "worktree_used", "legacy_swarm_used", "verified_review",
        "parent_consumed", "final_delivered",
    ):
        if key in obs:
            out[key] = obs[key] if type(obs[key]) is bool else None
    reason = obs.get("telemetry_reason")
    if isinstance(reason, str) and reason in _SAFE_REASONS:
        out["telemetry_reason"] = reason
    reasons = obs.get("unverified_reasons")
    if isinstance(reasons, list):
        out["unverified_reasons"] = [
            r for r in reasons if isinstance(r, str) and r in _SAFE_REASONS
        ]
    return out


def _sanitize_summary(value: Any, *, include_cost: bool = False) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    keys = (
        "runs", "tasks", "passed_runs", "pass_rate", "duration_p50_s", "duration_p90_s",
        "duration_p95_s", "tokens_mean", "cost_coverage", "usage_coverage",
        "strategy_adherence_rate", "telemetry_known", "telemetry_unknown", "telemetry_coverage",
        "compliant_runs", "non_compliant_runs", "unknown_adherence_runs",
    )
    result: dict[str, Any] = {k: _finite_nonneg(value[k]) for k in keys if k in value}
    if include_cost and value.get("cost_coverage") == 1.0:
        for key in ("cost_per_successful_task", "total_cost_usd"):
            if key in value:
                result[key] = _finite_nonneg(value[key])
    if isinstance(value.get("compliant_subset"), Mapping):
        result["compliant_subset"] = _sanitize_summary(
            value["compliant_subset"], include_cost=include_cost,
        )
    return result


def _sanitize_topology(spans: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    unit_aliases: dict[str, str] = {}
    span_aliases: dict[str, str] = {}

    def alias_unit(raw: Any) -> str:
        key = str(raw or "root")
        if key not in unit_aliases:
            unit_aliases[key] = f"u{len(unit_aliases) + 1}"
        return unit_aliases[key]

    def alias_span(raw: Any) -> str | None:
        if not raw:
            return None
        key = str(raw)
        if key not in span_aliases:
            span_aliases[key] = f"s{len(span_aliases) + 1}"
        return span_aliases[key]

    topology: list[dict[str, Any]] = []
    origin = min((iv[0] for span in spans if (iv := _span_interval(span))), default=0.0)
    for idx, span in enumerate(spans):
        iv = _span_interval(span)
        dur_ms = round(iv[1] - iv[0], 3) if iv is not None else _finite_nonneg(
            span.get("duration_ms")
        )
        kind = str(span.get("kind") or "other")
        if kind not in SPAN_CATEGORIES:
            kind = "other"
        outcome = str(span.get("outcome") or "unknown")
        if outcome not in {"settled", "cancelled", "timeout", "unknown", "error", "restarted"}:
            outcome = "unknown"
        topology.append(
            {
                "seq": idx,
                "kind": kind,
                "unit": alias_unit(span.get("unit_id")),
                "call": alias_span(span.get("call_id")),
                "parent_span": alias_span(span.get("parent_span_id")),
                "outcome": outcome,
                "duration_ms": dur_ms,
                "start_ms": round(iv[0] - origin, 3) if iv else None,
                "end_ms": round(iv[1] - origin, 3) if iv else None,
            }
        )
    return topology


def build_sanitized_evidence_pack(
    report: Mapping[str, Any],
    *,
    attempt_spans: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    allowed_task_ids: Sequence[str] = (),
) -> dict[str, Any]:
    """从配对评测报告生成窄化脱敏证据包（白名单投影，零原始日志/命令/路径/凭据）。"""
    raw_fp = report.get("fingerprint")
    fp: Mapping[str, Any] = raw_fp if isinstance(raw_fp, Mapping) else {}
    digest = fp.get("task_set_hash")
    task_contract_digest = (
        digest if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{8,64}", digest)
        else None
    )
    mode = report.get("mode")
    is_live = mode == "live"
    safe_mode = mode if mode in ("live", "fake", "preflight") else "unknown"
    task_aliases: dict[str, str] = {}
    model_aliases: dict[str, str] = {}
    results_by_strategy = report.get("results_by_strategy")
    if not isinstance(results_by_strategy, Mapping):
        results_by_strategy = {}

    sanitized_attempts: list[dict[str, Any]] = []
    for strat_name, records in results_by_strategy.items():
        if strat_name not in _SAFE_STRATEGIES or not isinstance(records, list | tuple):
            continue
        for rec in records:
            if not isinstance(rec, Mapping):
                continue
            task_id = str(rec.get("task") or "unknown")
            attempt_no = _nonneg_int(rec.get("attempt"))
            if attempt_no is None or attempt_no < 1:
                continue
            safe_task = (
                task_id if task_id in allowed_task_ids
                else task_aliases.setdefault(task_id, f"task-{len(task_aliases) + 1}")
            )
            raw_key = f"{strat_name}:{task_id}:{attempt_no}"
            spans = list((attempt_spans or {}).get(raw_key, ()))
            if not spans and isinstance(rec.get("execution_spans"), Sequence):
                spans = [s for s in rec["execution_spans"] if isinstance(s, Mapping)]

            profile_summary = profile_execution_spans(spans) if spans else None
            if profile_summary is not None:
                # 脱敏 per_unit 的 unit_id 与 model 名称，仅保留匿名键与档位/计数
                anon_units: dict[str, dict[str, Any]] = {}
                # 与 topology 使用同一首次出现顺序，而非排序后的另一套别名。
                units = list(dict.fromkeys(str(span.get("unit_id") or "root") for span in spans))
                for idx, uid in enumerate(units, start=1):
                    udata = profile_summary["per_unit"][uid]
                    anon_units[f"u{idx}"] = {
                        "model_alias": (
                            model_aliases.setdefault(udata["model"], f"m{len(model_aliases) + 1}")
                            if udata.get("model")
                            else None
                        ),
                        "reasoning_effort": (
                            udata.get("reasoning_effort") if udata.get("reasoning_effort")
                            in ("off", "low", "medium", "high", "auto") else None
                        ),
                        "last_context_window_tokens": udata.get("last_context_window_tokens"),
                        "peak_context_window_tokens": udata.get("peak_context_window_tokens"),
                        "cumulative_input_tokens": udata.get("cumulative_input_tokens"),
                        "cumulative_output_tokens": udata.get("cumulative_output_tokens"),
                        "cumulative_cache_read_tokens": udata.get("cumulative_cache_read_tokens"),
                        "cumulative_cache_write_tokens": udata.get("cumulative_cache_write_tokens"),
                        "cumulative_reasoning_tokens": udata.get("cumulative_reasoning_tokens"),
                        "cumulative_total_tokens": udata.get("cumulative_total_tokens"),
                        "tok_step": udata.get("tok_step"),
                        "usage_samples": udata.get("usage_samples"),
                        "usage_known_samples": udata.get("usage_known_samples"),
                        "window_samples": udata.get("steps"),
                        "wall_time_ms": udata.get("wall_time_ms"),
                        "busy_time_ms": udata.get("busy_time_ms"),
                        "price_coverage": udata.get("price_coverage"),
                    }
                profile_summary = {
                    "wall_time_ms": profile_summary["wall_time_ms"],
                    "busy_time_ms": profile_summary["busy_time_ms"],
                    "parallelism_ratio": profile_summary["parallelism_ratio"],
                    "phases": profile_summary["phases"],
                    "critical_path_wall_ms": None,
                    "critical_path_status": "unknown",
                    "measurement": profile_summary["measurement"],
                    "settlement_counts": profile_summary["settlement_counts"],
                    "price_coverage": profile_summary["price_coverage"],
                    "unknown_price_calls": profile_summary["unknown_price_calls"],
                    "per_unit": anon_units,
                }

            raw_tok = rec.get("tokens")
            tokens_raw: Mapping[str, Any] = raw_tok if isinstance(raw_tok, Mapping) else {}
            sanitized_tokens = {
                k: _nonneg_int(tokens_raw.get(k))
                for k in (
                    "prompt_tokens",
                    "completion_tokens",
                    "total_tokens",
                    "cached_tokens",
                    "reasoning_tokens",
                )
                if _nonneg_int(tokens_raw.get(k)) is not None
            }

            sanitized_observer = _sanitize_observer(rec.get("strategy_observed"))
            task_passed = (
                rec.get("task_passed")
                if isinstance(rec.get("task_passed"), bool)
                else (
                    rec.get("verification_ok")
                    if isinstance(rec.get("verification_ok"), bool)
                    else None
                )
            )
            execution_ok = (
                rec.get("execution_ok") if isinstance(rec.get("execution_ok"), bool) else None
            )
            evidence_available = (
                rec.get("evidence_available")
                if isinstance(rec.get("evidence_available"), bool)
                else (sanitized_observer.get("telemetry_status") == "known")
            )
            sanitized_attempts.append(
                {
                    "attempt_id": f"att-{len(sanitized_attempts) + 1}",
                    "task_id": safe_task,
                    "strategy": str(strat_name),
                    "attempt": attempt_no,
                    "verdict_category": _classify_verdict(rec),
                    "task_passed": task_passed,
                    "execution_ok": execution_ok,
                    "strategy_adhered": (
                        rec.get("strategy_adhered")
                        if isinstance(rec.get("strategy_adhered"), bool)
                        else None
                    ),
                    "evidence_available": evidence_available,
                    "diagnostic_reasons": classify_attempt_diagnostics(
                        rec, strategy=str(strat_name)
                    ),
                    "observer": sanitized_observer,
                    "metrics": {
                        "duration_s": _finite_nonneg(rec.get("duration_s")),
                        "cost_usd": (
                            _finite_nonneg(rec.get("cost_usd"))
                            if is_live and rec.get("cost_complete") is True else None
                        ),
                        "usage_verified": rec.get("usage_verified") is True,
                        "cost_complete": rec.get("cost_complete") is True if is_live else None,
                        "tokens": sanitized_tokens if is_live and rec.get("usage_verified") is True
                        else {},
                        "turns": _nonneg_int(rec.get("turns")),
                        "tool_calls": _nonneg_int(rec.get("tool_calls")),
                    },
                    "profiling": profile_summary,
                    "event_topology": _sanitize_topology(spans),
                }
            )

    pack = {
        "schema_version": EVIDENCE_PACK_SCHEMA_VERSION,
        "task_contract_digest": task_contract_digest,
        "mode": safe_mode,
        "strategies": [name for name in results_by_strategy if name in _SAFE_STRATEGIES],
        "summary_by_strategy": {
            name: _sanitize_summary(row, include_cost=is_live)
            for name, row in (report.get("summary_by_strategy") or {}).items()
            if name in _SAFE_STRATEGIES
        } if isinstance(report.get("summary_by_strategy"), Mapping) else {},
        "attempts": sanitized_attempts,
        "comparisons": [
            {
                "strategy_a": row["strategy_a"], "strategy_b": row["strategy_b"],
                "total_pairs": _nonneg_int(row.get("total_pairs")),
                "valid_strategy_pairs": _nonneg_int(row.get("valid_strategy_pairs")),
                "comparable": row.get("comparable") is True,
                "strategy_conclusion_available": row.get("strategy_conclusion_available") is True,
            }
            for row in (report.get("comparisons") or [])
            if isinstance(row, Mapping)
            and row.get("strategy_a") in _SAFE_STRATEGIES
            and row.get("strategy_b") in _SAFE_STRATEGIES
        ],
    }
    return pack


def find_evidence_pack_leaks(pack: Mapping[str, Any]) -> list[str]:
    """扫描序列化后的脱敏证据包，检测是否泄露宿主路径、URL 或凭据。"""
    serialized = json.dumps(pack, ensure_ascii=False, sort_keys=True)
    leaks: list[str] = []
    for label, pattern in _FORBIDDEN_LEAK_PATTERNS:
        if pattern.search(serialized):
            leaks.append(label)
    return leaks
