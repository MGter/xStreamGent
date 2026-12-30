"""会话审计归约引擎统一入口（设计 0010 §5–§6）。

按高内聚职责拆分为以下子模块，本文件负责入口编排与报告组装（100% 向后兼容）：
- ``events.py``：事件读取、规范化、旧日志兼容、路径解析、子代理/蜂群加载
- ``economics.py``：Token、费用、定价覆盖率与单位成功任务成本
- ``tools_audit.py``：工具、命令、输出精简、Skill/MCP/Hooks 聚合
- ``verification.py``：编辑→验证状态机、后台退出码关联与虚报完成率
- ``context_roi.py``：驻留成本、读取消费效率、压缩后重读、缓存冷启动与模型可靠性
- ``outcome.py``：独立 Task 生命周期、6 维结果状态与损耗排行榜 ``waste_leaderboard``
- ``multi_audit.py``：跨会话聚合、横向切片、趋势与多会话汇总报告组装
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from xsgent.agent.session import SessionError, SessionStore
from xsgent.agent.storage.types import StorageError
from xsgent.agent.telemetry import (
    ACTIVITY_BUCKETS,
    HARNESS_BUCKETS,
    latency_histogram,
    summarize_percentiles,
)
from xsgent.app.audit.behavior import collect_behavior
from xsgent.app.audit.cancellations import cancellation_evidence
from xsgent.app.audit.context_roi import (
    analyze_context_attribution,
    analyze_context_residency_and_reads,
    analyze_llm_reliability,
    analyze_prefix_and_cold_starts,
    build_context_snapshot_timeline,
    build_step_curve,
    calibration_stats,
    summarize_cache_miss_reasons,
)
from xsgent.app.audit.economics import (
    aggregate_tokens_and_cost,
    effective_model_prices,
    empty_usage,
    usage_add,
)
from xsgent.app.audit.events import (
    INTERJECTION_PREFIX,
    build_legacy_tool_records,
    classify_task_archetype,
    collect_children,
    correlate_runtime_log,
    extract_call_args_map,
    is_system_interjection_text,
    load_swarm_board_data,
    parse_iso,
    read_jsonl,
    window_events,
)
from xsgent.app.audit.interjection import INTERJECTION_LABELS, classify_interjection
from xsgent.app.audit.multi_audit import (
    aggregate_multi_audits,
    build_model_details,
    summarize_protocol_buckets,
)
from xsgent.app.audit.outcome import build_tasks_audit, compute_waste_leaderboard
from xsgent.app.audit.review import load_review
from xsgent.app.audit.sensors import evaluate_findings
from xsgent.app.audit.telemetry_insights import (
    aggregate_approval_summary,
    aggregate_failure_taxonomy,
    aggregate_goal_and_compaction,
)
from xsgent.app.audit.tools_audit import (
    aggregate_extensions,
    aggregate_tools_and_commands,
)
from xsgent.app.audit.verification import (
    aggregate_harness_metrics,
    evaluate_edit_verify_loop,
    evaluate_false_completions,
)
from xsgent.config import ModelPrice

# 向后兼容别名（保持旧导入路径可用）
_read_jsonl = read_jsonl
_parse_iso = parse_iso
_correlate_runtime_log = correlate_runtime_log
_empty_usage = empty_usage
_usage_add = usage_add
_collect_children = collect_children
_build_legacy_tool_records = build_legacy_tool_records
_calibration_stats = calibration_stats
_is_system_interjection_text = is_system_interjection_text
_summarize_protocol_buckets = summarize_protocol_buckets
_build_model_details = build_model_details

__all__ = [
    "build_multi_session_audit",
    "build_session_audit",
    "classify_task_archetype",
    "parse_since_days",
]


def _aggregate_approvals_and_security(
    events: list[dict[str, Any]],
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
    int,
]:
    asked_map: dict[str, dict[str, Any]] = {}
    approvals: list[dict[str, Any]] = []
    perm_changes: list[dict[str, Any]] = []
    escalations: list[dict[str, Any]] = []
    rewinds: list[dict[str, Any]] = []
    approx_approval_wait_ms = 0
    for ev in events:
        t = ev.get("type")
        if t == "approval/asked":
            rid = str(ev.get("request_id") or "")
            if rid:
                asked_map[rid] = ev
        elif t == "approval/decided":
            rid = str(ev.get("request_id") or "")
            ask = asked_map.pop(rid, {})
            t0 = parse_iso(ask.get("at"))
            t1 = parse_iso(ev.get("at"))
            wait_ms = max(0, round((t1 - t0).total_seconds() * 1000)) if t0 and t1 else None
            if wait_ms is not None:
                approx_approval_wait_ms += wait_ms
            entry = {
                "request_id": rid,
                "tool": ask.get("tool"),
                "agent": ask.get("agent"),
                "requested_mode": ask.get("requested_mode"),
                "reason": ask.get("reason"),
                "rule": ev.get("rule") or ask.get("rule"),
                "remembered": bool(ev.get("remembered")),
                "escalated": bool(ev.get("escalated")),
                "outcome": ev.get("outcome"),
                "wait_ms": wait_ms,
                "at": ev.get("at"),
            }
            approvals.append(entry)
            if ask.get("requested_mode"):
                escalations.append(entry)
        elif t in ("sandbox/mode", "approval/policy", "permission/preset", "permission/isolation"):
            perm_changes.append(
                {
                    "type": t,
                    "value": (
                        {"strict": ev.get("strict"), "network": ev.get("network")}
                        if t == "permission/isolation"
                        else ev.get("mode") or ev.get("policy") or ev.get("preset")
                    ),
                    "at": ev.get("at"),
                }
            )
        elif t == "rewind":
            rewinds.append(
                {"checkpoint": ev.get("checkpoint"), "backup": ev.get("backup"), "at": ev.get("at")}
            )
    return approvals, perm_changes, escalations, rewinds, approx_approval_wait_ms


def _aggregate_timing(
    session_id: str,
    turn_events: list[dict[str, Any]],
    llm_events: list[dict[str, Any]],
    tool_events: list[dict[str, Any]],
    *,
    is_legacy: bool,
    correlate_runtime_log_flag: bool,
    log_dir: Path | None,
    approvals: list[dict[str, Any]],
    approx_approval_wait_ms: int,
    session_span_ms: int | None,
    sub_cum_active_ms: int,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    turn_wall_ms: int | None = None
    active_ms: int | None = None
    approval_wait_ms: int | None = approx_approval_wait_ms if approvals else None
    llm_total_ms = llm_ttft_ms = llm_reasoning_ms = llm_gen_ms = llm_retry_ms = 0
    tool_wall_ms = tool_cumulative_ms = 0
    tool_activity = dict.fromkeys(ACTIVITY_BUCKETS, 0)
    harness_breakdown = dict.fromkeys(HARNESS_BUCKETS, 0)

    if turn_events:
        turn_wall_ms = 0
        active_ms = 0
        approval_wait_ms = 0
        for ev in turn_events:
            raw_tm = ev.get("timing_ms")
            tm: dict[str, Any] = raw_tm if isinstance(raw_tm, dict) else {}
            turn_wall_ms += int(tm.get("wall", 0) or 0)
            active_ms += int(tm.get("active", 0) or 0)
            approval_wait_ms += int(tm.get("approval_wait", 0) or 0)
            llm_total_ms += int(tm.get("llm_total", 0) or 0)
            llm_ttft_ms += int(tm.get("llm_ttft", 0) or 0)
            llm_reasoning_ms += int(tm.get("llm_reasoning", 0) or 0)
            llm_gen_ms += int(tm.get("llm_generation", 0) or 0)
            llm_retry_ms += int(tm.get("llm_retry", 0) or 0)
            tool_wall_ms += int(tm.get("tool_wall", 0) or 0)
            tool_cumulative_ms += int(tm.get("tool_cumulative", 0) or 0)
            raw_tba = tm.get("tool_by_activity")
            tba: dict[str, Any] = raw_tba if isinstance(raw_tba, dict) else {}
            for k in ACTIVITY_BUCKETS:
                tool_activity[k] += int(tba.get(k, 0) or 0)
            raw_hb = tm.get("harness_breakdown")
            hb: dict[str, Any] = raw_hb if isinstance(raw_hb, dict) else {}
            for k in HARNESS_BUCKETS:
                harness_breakdown[k] += int(hb.get(k, 0) or 0)

    runtime_backfill: dict[str, Any] | None = None
    if is_legacy and correlate_runtime_log_flag:
        runtime_backfill = correlate_runtime_log(session_id, log_dir=log_dir)
        if runtime_backfill["turns_ms"]:
            turn_wall_ms = sum(runtime_backfill["turns_ms"])
            active_ms = max(0, turn_wall_ms - (approval_wait_ms or 0))
        if runtime_backfill["llm_ms"]:
            llm_total_ms = sum(runtime_backfill["llm_ms"])

    harness_total_ms = sum(harness_breakdown.values())
    exclusive_ms: dict[str, int] = {}
    exclusive_pct: dict[str, float] = {}
    if active_ms is not None:
        other_gap = max(0, active_ms - llm_total_ms - tool_wall_ms - harness_total_ms)
        exclusive_ms = {
            "llm_ttft": llm_ttft_ms,
            "llm_reasoning": llm_reasoning_ms,
            "llm_generation": llm_gen_ms,
            "llm_retry": llm_retry_ms,
            "tool_reading": tool_activity["reading"],
            "tool_searching": tool_activity["searching"],
            "tool_editing": tool_activity["editing"],
            "tool_executing": tool_activity["executing"],
            "tool_verifying": tool_activity["verifying"],
            "tool_mcp": tool_activity["mcp"],
            "tool_delegating": tool_activity["delegating"],
            "tool_other": tool_activity["other"],
            "harness_compaction": harness_breakdown["compaction"],
            "harness_goal_eval": harness_breakdown["goal_eval"],
            "harness_hooks": harness_breakdown["hooks"],
            "harness_instruction_cleaning": harness_breakdown["instruction_cleaning"],
            "harness_checkpoint": harness_breakdown["checkpoint"],
            "overhead": other_gap,
        }
        denom = sum(exclusive_ms.values()) or 1
        exclusive_pct = {k: round(v / denom * 100, 1) for k, v in exclusive_ms.items()}

    llm_durs = [
        int(e["duration_ms"]) for e in llm_events if isinstance(e.get("duration_ms"), int | float)
    ]
    ttft_durs = [int(e["ttft_ms"]) for e in llm_events if isinstance(e.get("ttft_ms"), int | float)]
    tool_durs = [
        int(e["exec_ms"]) for e in tool_events if isinstance(e.get("exec_ms"), int | float)
    ]
    cmd_durs = [
        int(e["exec_ms"])
        for e in tool_events
        if e.get("tool") == "run_command" and isinstance(e.get("exec_ms"), int | float)
    ]
    tool_speedup = round(tool_cumulative_ms / tool_wall_ms, 2) if tool_wall_ms > 0 else 1.0
    sub_wait_ms = tool_activity["delegating"]
    sub_speedup = round(sub_cum_active_ms / sub_wait_ms, 2) if sub_wait_ms > 0 else 1.0

    timing_doc = {
        "session_span_ms": session_span_ms,
        "user_idle_ms": (
            max(0, session_span_ms - turn_wall_ms)
            if session_span_ms is not None and turn_wall_ms is not None
            else None
        ),
        "turn_wall_ms": turn_wall_ms,
        "approval_wait_ms": approval_wait_ms,
        "active_ms": active_ms,
        "exclusive_breakdown_ms": exclusive_ms,
        "exclusive_breakdown_pct": exclusive_pct,
        "cumulative_ms": {"tool": tool_cumulative_ms, "subagent": sub_cum_active_ms},
        "speedup": {"tool_parallel": tool_speedup, "subagent_parallel": sub_speedup},
        "percentiles_ms": {
            "llm_total": summarize_percentiles(llm_durs),
            "llm_ttft": summarize_percentiles(ttft_durs),
            "tool": summarize_percentiles(tool_durs),
            "command": summarize_percentiles(cmd_durs),
        },
        "latency_buckets": {
            "llm": latency_histogram(llm_durs),
            "tool": latency_histogram(tool_durs),
            "command": latency_histogram(cmd_durs),
        },
    }
    return timing_doc, runtime_backfill


def _aggregate_user_friction(
    events: list[dict[str, Any]],
    turn_events: list[dict[str, Any]],
    rewinds: list[dict[str, Any]],
) -> dict[str, Any]:
    interjection_ev_list = [ev for ev in events if ev.get("type") == "turn/interjection"]
    system_interjections = 0
    interjection_bodies: list[str] = []
    structured_stops: list[bool] = []
    if interjection_ev_list:
        interjection_events = 0
        for ev in interjection_ev_list:
            if str(ev.get("source") or "user") != "user":
                system_interjections += 1
            else:
                interjection_events += 1
                interjection_bodies.append(
                    str(ev.get("text") or ev.get("content") or ev.get("message") or "")
                )
                structured_stops.append(bool(ev.get("stop")))
    else:
        interjection_events = 0
        for ev in events:
            if (
                ev.get("type") == "message"
                and isinstance(ev.get("message"), dict)
                and ev["message"].get("role") == "user"
                and isinstance(ev["message"].get("content"), str)
                and ev["message"]["content"].lstrip().startswith(INTERJECTION_PREFIX)
            ):
                body = ev["message"]["content"].lstrip()[len(INTERJECTION_PREFIX) :].strip()
                if is_system_interjection_text(body):
                    system_interjections += 1
                else:
                    interjection_events += 1
                    interjection_bodies.append(body)
                    structured_stops.append(False)
    label_counts: Counter[str] = Counter()
    for idx, body in enumerate(interjection_bodies):
        result = classify_interjection(
            body, structured_stop=structured_stops[idx] if idx < len(structured_stops) else False
        )
        label_counts[str(result["label"])] += 1
    total_interjections = len(interjection_bodies)
    classified_count = sum(count for label, count in label_counts.items() if label != "unknown")
    interjection_classification = {
        "definition_version": "r18-interjection-v1",
        "counts": {label: int(label_counts.get(label, 0)) for label in INTERJECTION_LABELS},
        "coverage": (
            round(classified_count / total_interjections, 4) if total_interjections else None
        ),
        "scope": "explicit_interjections_only",
    }

    cancellations_total = cancellations_early = cancellations_late = 0
    for ev in turn_events:
        if ev.get("status") == "cancelled":
            cancellations_total += 1
            raw_tm = ev.get("timing_ms")
            wall = raw_tm.get("wall") if isinstance(raw_tm, dict) else None
            if isinstance(wall, int | float):
                if wall < 5_000:
                    cancellations_early += 1
                elif wall >= 30_000:
                    cancellations_late += 1

    model_escalations = 0
    last_op_was_bad = False
    last_model_seen: str | None = None
    for ev in events:
        et = ev.get("type")
        if et == "turn/started":
            tm_model = ev.get("model")
            if isinstance(tm_model, str) and tm_model and tm_model != "unknown":
                last_model_seen = tm_model
        elif et == "turn/completed":
            st = str(ev.get("status") or "")
            last_op_was_bad = st in ("failed", "timeout", "error", "cancelled")
        elif et in ("tool/executed", "llm/call"):
            if et == "llm/call":
                if str(ev.get("purpose") or "main") != "main":
                    continue
                lm = ev.get("model")
                if isinstance(lm, str) and lm and lm != "unknown":
                    last_model_seen = lm
            st = str(ev.get("status") or "ok")
            last_op_was_bad = st in (
                "failed",
                "timeout",
                "error",
                "denied",
                "blocked",
                "cancelled",
            ) or bool(ev.get("error_kind"))
        elif et == "session/model":
            new_m = ev.get("model")
            if (
                isinstance(new_m, str)
                and new_m
                and last_model_seen is not None
                and new_m != last_model_seen
                and last_op_was_bad
            ):
                model_escalations += 1
                last_op_was_bad = False
            if isinstance(new_m, str) and new_m:
                last_model_seen = new_m

    fb_latest: dict[int, str] = {}
    for ev in events:
        if ev.get("type") == "feedback":
            r_idx = ev.get("raw_index")
            rating = str(ev.get("rating") or "")
            if isinstance(r_idx, int) and not isinstance(r_idx, bool) and r_idx >= 0:
                if rating in ("up", "down"):
                    fb_latest[r_idx] = rating
                elif rating == "":
                    fb_latest.pop(r_idx, None)

    return {
        "interjections": interjection_events,
        "interjection_classification": interjection_classification,
        "system_interjections": system_interjections,
        "rewinds": len(rewinds),
        "rewind_rate": round(len(rewinds) / len(turn_events), 4) if turn_events else None,
        "model_escalations": model_escalations,
        "cancellations_total": cancellations_total,
        "cancellation_evidence": cancellation_evidence(events),
        "cancellations_early": cancellations_early,
        "cancellations_late": cancellations_late,
        "thumbs_up": sum(1 for v in fb_latest.values() if v == "up"),
        "thumbs_down": sum(1 for v in fb_latest.values() if v == "down"),
    }


def _build_timeline(
    llm_events: list[dict[str, Any]],
    tool_events: list[dict[str, Any]],
    dt_start: datetime | None,
) -> list[dict[str, Any]]:
    timeline: list[dict[str, Any]] = []
    base_epoch = dt_start.timestamp() * 1000 if dt_start is not None else 0.0
    for ev in [*llm_events, *tool_events]:
        t_end = parse_iso(ev.get("at"))
        dur = ev.get("duration_ms")
        if t_end is None or not isinstance(dur, int | float) or base_epoch == 0.0:
            continue
        end_ms = max(0, round(t_end.timestamp() * 1000 - base_epoch))
        start_ms = max(0, end_ms - int(dur))
        if ev.get("type") == "llm/call":
            timeline.append(
                {
                    "lane": "main",
                    "kind": "llm",
                    "model": ev["model"],
                    "label": f"LLM ({ev.get('purpose', 'main')})",
                    "activity": "llm",
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "duration_ms": int(dur),
                    "ttft_ms": ev.get("ttft_ms"),
                    "status": ev.get("status", "ok"),
                    "turn_id": ev.get("turn_id"),
                }
            )
        else:
            timeline.append(
                {
                    "lane": "main",
                    "kind": "tool",
                    "model": ev.get("model"),
                    "label": str(ev.get("tool") or "tool"),
                    "activity": str(ev.get("activity") or "other"),
                    "start_ms": start_ms,
                    "end_ms": end_ms,
                    "duration_ms": int(dur),
                    "exec_ms": ev.get("exec_ms"),
                    "status": ev.get("status", "ok"),
                    "reason_code": ev.get("reason_code", "OK"),
                    "call_id": ev.get("call_id"),
                    "turn_id": ev.get("turn_id"),
                }
            )
    timeline.sort(key=lambda item: (item["start_ms"], item["end_ms"]))
    return timeline


def build_session_audit(
    store: SessionStore,
    session_id: str,
    *,
    price: ModelPrice | None = None,
    prices: Mapping[str, ModelPrice] | None = None,
    include_messages: bool = False,
    correlate_runtime_log: bool = False,
    log_dir: Path | None = None,
    window: tuple[float, float] | None = None,
    include_children: bool = True,
    source_events: list[dict[str, Any]] | None = None,
    include_sidecars: bool | None = None,
) -> dict[str, Any]:
    """构建单会话审计；限定事件快照默认不读独立 review/swarm sidecar。"""
    read_sidecars = source_events is None if include_sidecars is None else include_sidecars
    path = store.path_for(session_id)
    if not store.exists(session_id):
        raise SessionError(f"会话不存在：{session_id}")
    events = window_events(
        source_events if source_events is not None else store.read_events(session_id), window
    )
    if window is not None and not any(
        ev["type"] != "meta" and not ev["type"].startswith(("identity/", "session/"))
        for ev in events
    ):
        raise SessionError("窗口内无对话事件")
    meta = next((ev for ev in events if ev.get("type") == "meta"), {})
    if not meta:
        raise SessionError(f"会话文件缺少 meta 记录：{path}")

    turn_events = [ev for ev in events if ev.get("type") == "turn/completed"]
    llm_events = [ev for ev in events if ev.get("type") == "llm/call"]
    tool_events = [ev for ev in events if ev.get("type") == "tool/executed"]
    bg_events = [ev for ev in events if ev.get("type") == "bg_job/completed"]
    ctx_events = [ev for ev in events if ev.get("type") == "context/snapshot"]
    skill_events = [ev for ev in events if ev.get("type") == "skill/used"]
    hook_events = [ev for ev in events if ev.get("type") == "hook/executed"]
    swarm_events = [ev for ev in events if ev.get("type") == "swarm/completed"]

    is_legacy = not turn_events and not tool_events and not llm_events
    if is_legacy:
        tool_events, legacy_skills = build_legacy_tool_records(events)
        skill_events = skill_events or legacy_skills

    title = model = effort = None
    perm_mode = "workspace-write"
    approval_policy = "ask"
    harness_info: dict[str, Any] = {}
    first_harness_ver: str | None = None
    first_harness_sha: str | None = None
    for ev in events:
        t = ev.get("type")
        if t == "session/title" and isinstance(ev.get("title"), str):
            title = ev["title"]
        elif t == "session/model":
            model = ev.get("model")
        elif t == "llm/call" and not ev.get("model"):
            ev["model"] = model or "unknown"
        elif t == "session/effort":
            effort = ev.get("effort")
        elif t == "sandbox/mode" and isinstance(ev.get("mode"), str):
            perm_mode = ev["mode"]
        elif t == "approval/policy" and isinstance(ev.get("policy"), str):
            approval_policy = ev["policy"]
        elif t in ("turn/started", "turn/completed") and isinstance(ev.get("harness"), dict):
            h = ev["harness"]
            if first_harness_ver is None and isinstance(h.get("xsgent_version"), str):
                first_harness_ver = h["xsgent_version"]
            if first_harness_sha is None and isinstance(h.get("harness_git_sha"), str):
                first_harness_sha = h["harness_git_sha"]
            harness_info = {**harness_info, **{k: v for k, v in h.items() if v is not None}}

    xsgent_ver = (
        str(meta["xsgent_version"])
        if isinstance(meta.get("xsgent_version"), str) and meta["xsgent_version"]
        else (first_harness_ver or "unknown")
    )
    harness_sha = (
        str(meta["harness_git_sha"])
        if isinstance(meta.get("harness_git_sha"), str) and meta["harness_git_sha"]
        else first_harness_sha
    )
    call_args_by_id = extract_call_args_map(events)

    active_fp = store.fingerprint(session_id)
    mtime = path.stat().st_mtime if path.exists() else (active_fp.mtime if active_fp else 0.0)
    updated_at = datetime.fromtimestamp(mtime).astimezone().isoformat(timespec="milliseconds")
    created_at = str(meta.get("created_at") or "")
    dt_start = parse_iso(created_at)
    dt_end = parse_iso(updated_at)
    session_span_ms = (
        max(0, round((dt_end - dt_start).total_seconds() * 1000)) if dt_start and dt_end else None
    )

    approvals, perm_changes, escalations, rewinds, approx_approval_wait_ms = (
        _aggregate_approvals_and_security(events)
    )
    sub_tree, sub_meta = collect_children(store, events if include_children else [], window=window)
    econ = aggregate_tokens_and_cost(events, llm_events, sub_tree, price=price, prices=prices)
    timing_doc, runtime_backfill = _aggregate_timing(
        session_id,
        turn_events,
        llm_events,
        tool_events,
        is_legacy=is_legacy,
        correlate_runtime_log_flag=correlate_runtime_log,
        log_dir=log_dir,
        approvals=approvals,
        approx_approval_wait_ms=approx_approval_wait_ms,
        session_span_ms=session_span_ms,
        sub_cum_active_ms=econ["sub_cum_active_ms"],
    )
    behavior = collect_behavior(
        session_id,
        events,
        lambda cid: window_events(store.read_events(cid), window) if include_children else [],
    )

    tc_bundle = aggregate_tools_and_commands(
        events,
        tool_events,
        turn_events,
        bg_events,
        call_args_by_id,
        defer_builtin_enabled=bool(harness_info.get("defer_builtin_tools")),
    )
    tc_meta = tc_bundle["_meta"]
    edit_verify_loop, turn_verify_states = evaluate_edit_verify_loop(
        tool_events,
        bg_events,
        call_args_by_id,
        syntax_errors=tc_meta["syntax_errors"],
        verify_count=tc_meta["verify_count"],
    )
    false_completion_rate = evaluate_false_completions(
        events, turn_verify_states, is_legacy=is_legacy
    )

    net_diff_turns = [
        ev["git_net_diff"] for ev in turn_events if isinstance(ev.get("git_net_diff"), dict)
    ]
    net_lines_changed: int | None = (
        sum(int(d.get("added", 0) or 0) + int(d.get("removed", 0) or 0) for d in net_diff_turns)
        if net_diff_turns
        else None
    )
    gross_lines_changed = tc_meta["gross_lines_changed"]
    churn_ratio = (
        round(gross_lines_changed / net_lines_changed, 2)
        if net_lines_changed is not None and net_lines_changed > 0
        else None
    )
    edits_by_path: Counter[str] = tc_meta["edits_by_path"]
    user_friction = _aggregate_user_friction(events, turn_events, rewinds)

    skills_doc, mcp_doc, hooks_doc, hook_blocks = aggregate_extensions(
        ctx_events, skill_events, hook_events, tc_meta
    )
    compactions = [
        {
            "at": ev.get("at"),
            "trigger": ev.get("trigger"),
            "replaced_messages": ev.get("replaced_messages"),
            "boundary": ev.get("boundary"),
        }
        for ev in events
        if ev.get("type") == "compaction"
    ]
    cache_doc = analyze_prefix_and_cold_starts(llm_events, context_events=events)
    rel_doc = analyze_llm_reliability(llm_events)
    residency_doc = analyze_context_residency_and_reads(
        events, tool_events, call_args_by_id, is_legacy=is_legacy
    )
    context_attribution = analyze_context_attribution(events)
    context_snapshots = build_context_snapshot_timeline(events)
    cache_miss_breakdown = summarize_cache_miss_reasons(cache_doc, llm_events)
    failure_taxonomy = aggregate_failure_taxonomy(
        events,
        llm_events,
        turn_events,
        tool_events,
        hook_events,
        bg_events,
        sub_tree,
        skill_events,
    )
    goal_and_compaction = aggregate_goal_and_compaction(events)
    approval_summary = aggregate_approval_summary(approvals, escalations, turn_events)
    step_curve = build_step_curve(llm_events)
    timeline = _build_timeline(llm_events, tool_events, dt_start)

    board_stats, board_tasks = (
        load_swarm_board_data(store, session_id) if read_sidecars else ({}, [])
    )
    swarm_info = (
        {k: v for k, v in swarm_events[-1].items() if k not in ("type", "schema_v", "by", "w")}
        if swarm_events
        else board_stats
    )
    sandbox_denials = [
        {"call_id": r.get("call_id"), "tool": r.get("tool"), "reason_code": r.get("reason_code")}
        for r in tool_events
        if r.get("reason_code")
        in ("SANDBOX_DENIED", "SANDBOX_UNAVAILABLE", "SANDBOX_RUNNER_FAILURE")
    ]

    tasks_doc = build_tasks_audit(
        events,
        swarm_tasks=board_tasks,
        sub_tree=sub_tree,
        turn_verify_states=turn_verify_states,
        false_completion_rate=false_completion_rate,
        by_model=econ["by_model"],
        rates=econ["rates"],
        cost_dict=econ["cost"],
        cost_coverage=econ["cost_coverage"],
        total_tokens=int(econ["combined"]["total_tokens"]),
        is_legacy=is_legacy,
    )
    waste_leaderboard = compute_waste_leaderboard(
        tool_events=tool_events,
        llm_events=llm_events,
        turn_events=turn_events,
        sub_tree=sub_tree,
        cmd_records=tc_bundle["commands"]["records"],
        read_waste_details=residency_doc["_waste_details"],
        call_args_by_id=call_args_by_id,
    )

    audit_doc: dict[str, Any] = {
        "schema_version": "1.2",
        "exported_at": datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "data_completeness": "partial (legacy)" if is_legacy else "full",
        "runtime_log_correlated": runtime_backfill is not None,
        "session": {
            "id": session_id,
            "title": title,
            "cwd": str(meta.get("cwd") or ""),
            "remote": meta.get("remote"),
            "created_at": created_at,
            "updated_at": updated_at,
            "model": model,
            "reasoning_effort": effort,
            "permission_final": f"{perm_mode}/{approval_policy}",
            "xsgent_version": xsgent_ver,
            "harness_git_sha": harness_sha,
            "harness": harness_info,
            "task_archetype": "general",
            "turn_count": len(turn_events),
            "message_count": sum(1 for e in events if e.get("type") == "message"),
        },
        "timing": timing_doc,
        "tokens_and_cost": {
            "main": econ["main"],
            "aux": econ["aux"],
            "subagents": econ["subagents"],
            "combined": econ["combined"],
            "by_purpose": econ["by_purpose"],
            "by_model": econ["by_model"],
            "aux_by_model": econ["aux_by_model"],
            "cost": econ["cost"],
            "main_cost": econ["main_cost"],
            "subagent_cost": econ["subagent_cost"],
            "aux_cost": econ["aux_cost"],
            "cost_coverage": econ["cost_coverage"],
            "cache_write_tokens": econ["cache_write_tokens"],
            "cache_write_5m_tokens": econ["cache_write_5m_tokens"],
            "cache_write_1h_tokens": econ["cache_write_1h_tokens"],
            "cache_write_cost_envelope": econ["cache_write_cost_envelope"],
        },
        "commands": tc_bundle["commands"],
        "tools": tc_bundle["tools"],
        "subagents": {
            "tree": sub_tree,
            "summary": sub_meta["summary"],
            "by_role": sub_meta["by_role"],
            "swarm": swarm_info,
            "duplicate_exploration": sub_meta["duplicate_exploration"],
            "worktree_outcomes": sub_meta["worktree_outcomes"],
            "branch_metrics": sub_meta["branch_metrics"],
        },
        "skills": skills_doc,
        "mcp": mcp_doc,
        "hooks": hooks_doc,
        "context_and_cache": {
            "cache_hit_rate": econ["cache_hit_rate"],
            "cache_reporting_coverage": econ["cache_reporting_coverage"],
            "cache_write_reporting_coverage": econ["cache_write_reporting_coverage"],
            "observed_cache_hit_rate": econ["observed_cache_hit_rate"],
            "compactions": compactions,
            **cache_doc,
            "context_trimmed": rel_doc["context_trimmed"],
            "post_compaction_reread": residency_doc["post_compaction_reread"],
            "residency_cost": residency_doc["residency_cost"],
            "read_efficiency": residency_doc["read_efficiency"],
            "attribution": context_attribution,
            "snapshots": context_snapshots,
            "cache_miss_breakdown": cache_miss_breakdown,
            "token_estimator_calibration": rel_doc["token_estimator_calibration"],
            "step_curve": step_curve,
        },
        "outcome_and_rework": {
            "edit_verify_loop": edit_verify_loop,
            "edit_churn": {
                "edited_files_count": len(edits_by_path),
                "total_edits": tc_meta["total_edits"],
                "repeat_edited_files": [
                    {"path": p, "edits": c} for p, c in edits_by_path.most_common() if c >= 3
                ],
                "max_edits_single_file": max(edits_by_path.values(), default=0),
                "gross_lines_changed": gross_lines_changed,
                "net_lines_changed": net_lines_changed,
                "churn_ratio": churn_ratio,
            },
            "user_friction": user_friction,
        },
        "llm_reliability": rel_doc["llm_reliability"],
        "failure_taxonomy": failure_taxonomy,
        "goal_and_compaction": goal_and_compaction,
        "approval_summary": approval_summary,
        "security_audit": {
            "permission_changes": perm_changes,
            "escalations": escalations,
            "approvals": approvals,
            "sandbox_denials": sandbox_denials,
            "hook_blocks": hook_blocks,
            "mcp_external_calls": sum(tc_meta["mcp_server_calls"].values()),
            "rewinds": rewinds,
        },
        "review": load_review(store, session_id) if read_sidecars else {"status": "unknown"},
        "harness_metrics": aggregate_harness_metrics(events),
        "timeline": timeline,
        "model_behavior": behavior,
        "tasks": tasks_doc,
        "waste_leaderboard": waste_leaderboard,
        "requests": [
            {
                k: ev.get(k)
                for k in (
                    "model",
                    "purpose",
                    "status",
                    "at",
                    "duration_ms",
                    "ttft_ms",
                    "usage",
                    "estimated_prompt_tokens",
                    "protocol",
                    "retry_count",
                    "retry_backoff_ms",
                    "finish_reason",
                    "step",
                    "tools",
                    "tool_calls_emitted",
                    "turn_id",
                )
            }
            for ev in llm_events
        ],
    }
    audit_doc["session"]["task_archetype"] = classify_task_archetype(audit_doc)
    audit_doc["diagnostics"] = evaluate_findings(audit_doc)
    if include_messages:
        audit_doc["messages"] = [
            {"at": ev.get("at"), "message": ev.get("message")}
            for ev in events
            if ev.get("type") == "message"
        ]
    return audit_doc


def parse_since_days(spec: str | None) -> float | None:
    """解析 ``7d`` / ``24h`` / ``14`` 等时间窗口为天数。"""
    if not spec:
        return None
    s = spec.strip().lower()
    if s.endswith("d"):
        return float(s[:-1])
    if s.endswith("h"):
        return float(s[:-1]) / 24.0
    return float(s)


@dataclass
class _WindowScan:
    events: list[dict[str, Any]]
    exclusion: str | None = None
    invalid_lines: int = 0
    unknown_time: int = 0


def _scan_multi_window(
    store: SessionStore,
    session_id: str,
    window: tuple[float, float] | None,
    cwd_key: str | None,
) -> _WindowScan:
    """流式保留窗口内事件；不为获取列表摘要先全量读取一次日志。

    去重仍按整个逻辑流第一次出现的 event_id，与 SessionStore.read_events 一致。
    """
    scan = _WindowScan([])
    seen: set[str] = set()
    has_meta = False
    for raw in store.iter_lines(session_id):
        if not raw.strip():
            continue
        try:
            event = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
            scan.invalid_lines += 1
            continue
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            scan.invalid_lines += 1
            continue
        eid = event.get("event_id")
        if isinstance(eid, str) and eid:
            if eid in seen:
                continue
            seen.add(eid)

        if event["type"] == "meta":
            if not has_meta:
                has_meta = True
                raw_cwd = event.get("cwd")
                if not isinstance(raw_cwd, str) or not isinstance(event.get("created_at"), str):
                    raise SessionError("会话 meta 缺少统计范围所需字段")
                parent = event.get("parent_id")
                if parent is not None:
                    # 与 list_sessions 一致，根会话聚合负责子会话。
                    if not isinstance(parent, str) or not parent:
                        raise SessionError("会话 meta 的 parent_id 不合法")
                    scan.exclusion = "child_session"
                    return scan
                remote = event.get("remote")
                if remote is not None and not isinstance(remote, str):
                    raise SessionError("会话 meta 的 remote 不合法")
                if (
                    cwd_key is not None
                    and remote is None
                    and str(Path(raw_cwd).resolve()) != cwd_key
                ):
                    scan.exclusion = "workspace_filter"
                    return scan
            scan.events.append(event)
            continue

        if window is not None:
            dt = parse_iso(event.get("at"))
            if dt is None:
                scan.unknown_time += 1
                continue
            if not window[0] <= dt.timestamp() < window[1]:
                continue
        scan.events.append(event)

    if not has_meta:
        raise SessionError("会话缺少 meta")
    if window is not None and not any(
        ev["type"] != "meta" and not ev["type"].startswith(("identity/", "session/"))
        for ev in scan.events
    ):
        scan.exclusion = "outside_window"
    return scan


def build_multi_session_audit(
    store: SessionStore,
    *,
    since_days: float | None = None,
    cwd: Path | None = None,
    correlate_runtime_log: bool = False,
    include_benign_cmds: bool = False,
    archetype: str | None = None,
    prices: Mapping[str, ModelPrice] | None = None,
) -> dict[str, Any]:
    """跨会话统计：明确快照边界、跳过原因与不完整的覆盖范围。"""
    as_of = datetime.now().astimezone()
    end = as_of.timestamp()
    window = (
        (end - timedelta(days=since_days).total_seconds(), end) if since_days is not None else None
    )
    cwd_key = str(cwd.resolve()) if cwd is not None else None

    from xsgent.app.audit.root_cause import extract_logical_requests

    prices = effective_model_prices() if prices is None else dict(prices)
    logical_requests: list[dict[str, Any]] = []
    audits: list[dict[str, Any]] = []
    excluded: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    invalid_lines = unknown_time_events = 0
    # 固定本轮日志身份与指纹。不解析索引来获取列表，避免冷索引
    # 全量扫描后又重复读所有事件。每个根会话的逻辑流只扫一次。
    discovered = dict(store.list_log_files())
    for sid, expected in sorted(
        discovered.items(), key=lambda item: (item[1].mtime, item[0]), reverse=True
    ):
        try:
            current = store.fingerprint(sid)
            if current is None or not expected.matches(current):
                skipped["source_changed"] += 1
                continue
            scan = _scan_multi_window(store, sid, window, cwd_key)
            invalid_lines += scan.invalid_lines
            unknown_time_events += scan.unknown_time
            if scan.exclusion:
                excluded[scan.exclusion] += 1
                continue
            current = store.fingerprint(sid)
            if current is None or not expected.matches(current):
                skipped["source_changed"] += 1
                continue
            doc = build_session_audit(
                store,
                sid,
                source_events=scan.events,
                include_sidecars=True,
                correlate_runtime_log=correlate_runtime_log,
                window=window,
                prices=prices,
            )
            current = store.fingerprint(sid)
            if current is None or not expected.matches(current):
                skipped["source_changed"] += 1
                continue
        except (SessionError, StorageError, OSError):
            skipped["unreadable_log"] += 1
            continue
        except (TypeError, ValueError, KeyError, RecursionError):
            # JSON 可以合法但内部事件形状损坏；仍要将这次缺失
            # 计入覆盖率，而不是把只统计成功的会话当成全量。
            skipped["invalid_event_shape"] += 1
            continue
        if archetype and archetype != "all" and doc["session"].get("task_archetype") != archetype:
            excluded["archetype_filter"] += 1
            continue
        try:
            requests = extract_logical_requests(sid, scan.events)
        except (TypeError, ValueError, KeyError):
            skipped["invalid_event_shape"] += 1
            continue
        audits.append(doc)
        logical_requests.extend(requests)

    # 检测跨会话聚合过程中的其他写者（包括 child log）。对已读且
    # 已核验的根会话保留统计，但明确这不是全目录的原子事务快照。
    final_sources = dict(store.list_log_files())
    added = len(final_sources.keys() - discovered.keys())
    removed = len(discovered.keys() - final_sources.keys())
    changed = sum(
        not fp.matches(final_sources[sid]) for sid, fp in discovered.items() if sid in final_sources
    )
    partial = bool(skipped or invalid_lines or unknown_time_events or added or removed or changed)
    report = aggregate_multi_audits(
        audits,
        since_days=since_days,
        cwd_key=cwd_key,
        include_benign_cmds=include_benign_cmds,
        archetype=archetype,
        prices=prices,
        logical_requests=logical_requests,
    )
    report["scope"]["coverage"] = {
        "status": "partial" if partial else "complete",
        "as_of": as_of.isoformat(),
        "consistency": "best_effort_per_session",
        "child_and_sidecar_snapshot": "best_effort",
        "discovered_logs": len(discovered),
        "included_sessions": len(audits),
        "excluded_by_reason": dict(excluded),
        "skipped_sessions": sum(skipped.values()),
        "skipped_by_reason": dict(skipped),
        "invalid_lines": invalid_lines,
        "unknown_timestamp_events": unknown_time_events,
        "sources_added": added,
        "sources_removed": removed,
        "sources_changed": changed,
    }
    return report
