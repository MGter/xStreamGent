"""P1 未消费遥测归约：失败分类学、目标验收与压缩决策、审批交互汇总。

所有函数均兼容旧日志（缺失字段安全降级为 ``None`` 或空统计），
避免把“未采集”误判为 ``0``。
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from xsgent.agent.telemetry import summarize_percentiles


def _inc_counter(counter: Counter[str], raw: object) -> None:
    if isinstance(raw, str) and raw.strip():
        counter[raw.strip()] += 1
    elif isinstance(raw, int) and not isinstance(raw, bool):
        counter[str(raw)] += 1


def _avg_int(values: list[int]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def aggregate_failure_taxonomy(
    events: list[dict[str, Any]],
    llm_events: list[dict[str, Any]],
    turn_events: list[dict[str, Any]],
    tool_events: list[dict[str, Any]],
    hook_events: list[dict[str, Any]],
    bg_events: list[dict[str, Any]],
    sub_tree: list[dict[str, Any]],
    skill_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """汇总 LLM、截断续写、回合、工具、Hook、后台任务、子代理与 Skill 的失败/开销分类学。"""
    # --- LLM 调用维度 ---
    by_http_status: Counter[str] = Counter()
    by_llm_error_kind: Counter[str] = Counter()
    by_retry_reason: Counter[str] = Counter()
    by_reasoning_effort: Counter[str] = Counter()
    llm_retry_total = 0
    llm_retried_calls = 0
    param_fallback_total = 0
    param_fallback_calls = 0
    llm_cancelled_calls = 0
    message_counts: list[int] = []
    tool_schema_counts: list[int] = []

    for ev in llm_events:
        if ev.get("status") == "cancelled":
            llm_cancelled_calls += 1
        _inc_counter(by_http_status, ev.get("http_status"))
        _inc_counter(by_llm_error_kind, ev.get("error_kind"))
        _inc_counter(by_reasoning_effort, ev.get("reasoning_effort"))

        rc = int(ev.get("retry_count", 0) or 0)
        if rc > 0:
            llm_retry_total += rc
            llm_retried_calls += 1

        pfc = int(ev.get("param_fallback_count", 0) or 0)
        if pfc > 0:
            param_fallback_total += pfc
            param_fallback_calls += 1

        rr = ev.get("retry_reasons")
        if isinstance(rr, list):
            for item in rr:
                _inc_counter(by_retry_reason, item)
        elif isinstance(rr, dict):
            for k, v in rr.items():
                if isinstance(k, str) and k.strip():
                    try:
                        by_retry_reason[k.strip()] += int(v or 0)
                    except (TypeError, ValueError):
                        by_retry_reason[k.strip()] += 1
        elif isinstance(rr, str):
            _inc_counter(by_retry_reason, rr)

        mc = ev.get("message_count")
        if isinstance(mc, int | float) and not isinstance(mc, bool) and mc >= 0:
            message_counts.append(int(mc))
        tsc = ev.get("tool_schema_count")
        if isinstance(tsc, int | float) and not isinstance(tsc, bool) and tsc >= 0:
            tool_schema_counts.append(int(tsc))

    # --- 输出截断与续写恢复 ---
    trunc_total = 0
    trunc_by_kind: Counter[str] = Counter()
    continuation_attempts = 0
    trunc_recovered = 0
    pending_trunc = False
    for ev in events:
        et = ev.get("type")
        if et == "llm/truncation_detected":
            trunc_total += 1
            kind = str(ev.get("kind") or "unknown")
            trunc_by_kind[kind] += 1
            att = ev.get("attempt")
            if isinstance(att, int) and att >= 1:
                continuation_attempts += 1
            pending_trunc = True
        elif et == "llm/call" and pending_trunc:
            if str(ev.get("purpose") or "main") != "main":
                continue
            st = str(ev.get("status") or "ok")
            fr = str(ev.get("finish_reason") or "").strip().lower()
            if st == "ok" and fr != "length":
                trunc_recovered += 1
                pending_trunc = False
            elif st in ("error", "failed", "timeout", "cancelled"):
                pending_trunc = False
        elif et == "turn/completed" and pending_trunc:
            # 仅清空挂起态；没有后续 finish_reason != "length" 的主 llm/call 时不得误判恢复成功
            pending_trunc = False

    # --- 回合错误与未归因耗时 ---
    turn_by_error_code: Counter[str] = Counter()
    turn_by_error_kind: Counter[str] = Counter()
    unaccounted_list: list[int] = []
    ctx_assembly_list: list[int] = []
    for ev in turn_events:
        _inc_counter(turn_by_error_code, ev.get("error_code"))
        _inc_counter(turn_by_error_kind, ev.get("error_kind"))
        raw_tm = ev.get("timing_ms")
        if isinstance(raw_tm, dict):
            ua = raw_tm.get("unaccounted")
            if isinstance(ua, int | float) and not isinstance(ua, bool):
                unaccounted_list.append(int(ua))
            hb = raw_tm.get("harness_breakdown")
            if isinstance(hb, dict):
                ca = hb.get("context_assembly")
                if isinstance(ca, int | float) and not isinstance(ca, bool):
                    ctx_assembly_list.append(int(ca))

    # --- 工具错误分类 ---
    tool_by_error_kind: Counter[str] = Counter()
    for ev in tool_events:
        _inc_counter(tool_by_error_kind, ev.get("error_kind"))

    # --- Hook ---
    hook_by_event: Counter[str] = Counter()
    hook_output_chars_total = 0
    hook_output_chars_max = 0
    hook_blocked = 0
    hook_timed_out = 0
    for ev in hook_events:
        _inc_counter(hook_by_event, ev.get("event"))
        oc = ev.get("output_chars")
        if isinstance(oc, int | float) and not isinstance(oc, bool) and oc >= 0:
            oc_int = int(oc)
            hook_output_chars_total += oc_int
            hook_output_chars_max = max(hook_output_chars_max, oc_int)
        if ev.get("blocked"):
            hook_blocked += 1
        if ev.get("timed_out"):
            hook_timed_out += 1

    # --- 后台任务 ---
    bg_by_status: Counter[str] = Counter()
    bg_by_exit_code: Counter[str] = Counter()
    bg_durs: list[int] = []
    for ev in bg_events:
        _inc_counter(bg_by_status, ev.get("status"))
        _inc_counter(bg_by_exit_code, ev.get("exit_code"))
        dur = ev.get("duration_ms")
        if isinstance(dur, int | float) and not isinstance(dur, bool) and dur >= 0:
            bg_durs.append(int(dur))

    # --- 子代理 failure_code 与部分结果保留 ---
    sub_by_failure_code: Counter[str] = Counter()
    sub_failed_total = 0
    sub_partial_preserved = 0
    for node in sub_tree:
        _inc_counter(sub_by_failure_code, node.get("failure_code"))
        st = str(node.get("status") or "")
        if st in ("failed", "timeout", "cancelled"):
            sub_failed_total += 1
            if node.get("partial_result_preserved") is True:
                sub_partial_preserved += 1
        elif node.get("partial_result_preserved") is True:
            sub_partial_preserved += 1

    # --- Skill 正文体积 ---
    skill_body_chars: list[int] = []
    for ev in skill_events:
        bc = ev.get("body_chars")
        if isinstance(bc, int | float) and not isinstance(bc, bool) and bc >= 0:
            skill_body_chars.append(int(bc))

    return {
        "llm": {
            "by_http_status": dict(by_http_status),
            "by_error_kind": dict(by_llm_error_kind),
            "retry_count_total": llm_retry_total,
            "retried_calls": llm_retried_calls,
            "param_fallback_count": param_fallback_total,
            "param_fallback_calls": param_fallback_calls,
            "by_retry_reason": dict(by_retry_reason),
            "by_reasoning_effort": dict(by_reasoning_effort),
            "message_count_avg": _avg_int(message_counts),
            "message_count_max": max(message_counts) if message_counts else None,
            "tool_schema_count_avg": _avg_int(tool_schema_counts),
            "tool_schema_count_max": max(tool_schema_counts) if tool_schema_counts else None,
            "cancelled_calls": llm_cancelled_calls,
        },
        "truncation": {
            "total": trunc_total,
            "by_kind": dict(trunc_by_kind),
            "continuation_attempts": continuation_attempts,
            "recovered_count": trunc_recovered,
            "recovery_rate": (
                round(trunc_recovered / trunc_total, 4) if trunc_total else None
            ),
        },
        "turns": {
            "by_error_code": dict(turn_by_error_code),
            "by_error_kind": dict(turn_by_error_kind),
            "unaccounted_ms_total": sum(unaccounted_list) if unaccounted_list else None,
            "unaccounted_ms_avg": _avg_int(unaccounted_list),
            "unaccounted_ms_max": max(unaccounted_list) if unaccounted_list else None,
            "context_assembly_ms_total": sum(ctx_assembly_list) if ctx_assembly_list else None,
            "context_assembly_ms_avg": _avg_int(ctx_assembly_list),
            "context_assembly_ms_max": max(ctx_assembly_list) if ctx_assembly_list else None,
        },
        "tools": {
            "by_error_kind": dict(tool_by_error_kind),
        },
        "hooks": {
            "total": len(hook_events),
            "by_event": dict(hook_by_event),
            "blocked": hook_blocked,
            "timed_out": hook_timed_out,
            "output_chars_total": hook_output_chars_total,
            "output_chars_max": hook_output_chars_max if hook_events else None,
        },
        "bg_jobs": {
            "total": len(bg_events),
            "by_status": dict(bg_by_status),
            "by_exit_code": dict(bg_by_exit_code),
            "duration_ms_total": sum(bg_durs) if bg_durs else None,
            "duration_ms_avg": _avg_int(bg_durs),
        },
        "subagents": {
            "by_failure_code": dict(sub_by_failure_code),
            "partial_result_preserved_count": sub_partial_preserved,
            "failed_with_partial_rate": (
                round(sub_partial_preserved / sub_failed_total, 4)
                if sub_failed_total
                else None
            ),
        },
        "skills": {
            "body_chars_samples": len(skill_body_chars),
            "body_chars_total": sum(skill_body_chars) if skill_body_chars else None,
            "body_chars_avg": _avg_int(skill_body_chars),
            "body_chars_max": max(skill_body_chars) if skill_body_chars else None,
        },
    }


def aggregate_goal_and_compaction(events: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总 ``goal/evaluated`` 与 ``compaction/decided`` 决策统计。"""
    # --- goal/evaluated ---
    goal_total = 0
    goal_by_verdict: Counter[str] = Counter()
    goal_rounds_by_id: dict[str, int] = {}
    goal_rounds_fallback: list[int] = []
    budget_used_total = 0
    budget_limit_total = 0
    budget_overrun_count = 0
    budget_seen = False

    # --- compaction/decided ---
    comp_total = 0
    comp_by_decision: Counter[str] = Counter()
    comp_by_reason: Counter[str] = Counter()
    tokens_before_total = 0
    tokens_after_total = 0
    comp_ratios: list[float] = []
    summary_chars_list: list[int] = []

    for ev in events:
        et = ev.get("type")
        if et == "goal/evaluated":
            goal_total += 1
            verdict = str(ev.get("verdict") or "unknown")
            goal_by_verdict[verdict] += 1

            gid = str(ev.get("goal_id") or "")
            rnd = ev.get("round") if ev.get("round") is not None else ev.get("rounds")
            if isinstance(rnd, int | float) and not isinstance(rnd, bool) and rnd >= 0:
                r_int = int(rnd)
                if gid:
                    goal_rounds_by_id[gid] = max(goal_rounds_by_id.get(gid, 0), r_int)
                else:
                    goal_rounds_fallback.append(r_int)

            # 兼容两种字段写法：token_budget={used, limit} 或 token_budget=limit + tokens_used
            tb = ev.get("token_budget")
            used: int | None = None
            limit: int | None = None
            if isinstance(tb, dict):
                if isinstance(tb.get("used"), int | float):
                    used = int(tb["used"])
                elif isinstance(tb.get("tokens_used"), int | float):
                    used = int(tb["tokens_used"])
                if isinstance(tb.get("limit"), int | float):
                    limit = int(tb["limit"])
                elif isinstance(tb.get("max_tokens"), int | float):
                    limit = int(tb["max_tokens"])
            elif isinstance(tb, int | float) and not isinstance(tb, bool):
                limit = int(tb)
                raw_used = ev.get("tokens_used") or ev.get("budget_used")
                if isinstance(raw_used, int | float) and not isinstance(raw_used, bool):
                    used = int(raw_used)
            if used is not None or limit is not None:
                budget_seen = True
                if used is not None:
                    budget_used_total += used
                if limit is not None:
                    budget_limit_total += limit
                if used is not None and limit is not None and limit > 0 and used > limit:
                    budget_overrun_count += 1
            elif ev.get("over_budget") is True:
                budget_seen = True
                budget_overrun_count += 1

        elif et == "compaction/decided":
            comp_total += 1
            decision = str(ev.get("decision") or ev.get("outcome") or "unknown")
            comp_by_decision[decision] += 1
            reason = ev.get("reason")
            if isinstance(reason, str) and reason.strip():
                comp_by_reason[reason.strip()] += 1
            tb_val = ev.get("tokens_before")
            ta_val = ev.get("tokens_after")
            if isinstance(tb_val, int | float) and not isinstance(tb_val, bool) and tb_val >= 0:
                tokens_before_total += int(tb_val)
            if isinstance(ta_val, int | float) and not isinstance(ta_val, bool) and ta_val >= 0:
                tokens_after_total += int(ta_val)
            if (
                isinstance(tb_val, int | float)
                and isinstance(ta_val, int | float)
                and tb_val > 0
                and ta_val >= 0
            ):
                comp_ratios.append(float(ta_val) / float(tb_val))
            sc = ev.get("summary_chars")
            if isinstance(sc, int | float) and not isinstance(sc, bool) and sc >= 0:
                summary_chars_list.append(int(sc))

    all_rounds = list(goal_rounds_by_id.values()) or goal_rounds_fallback
    return {
        "goal_evaluations": {
            "total": goal_total,
            "by_verdict": dict(goal_by_verdict),
            "goals_tracked": len(goal_rounds_by_id),
            "max_round": max(all_rounds) if all_rounds else None,
            "avg_rounds": _avg_int(all_rounds),
            "budget_used_tokens": budget_used_total if budget_seen else None,
            "budget_limit_tokens": (
                budget_limit_total if budget_seen and budget_limit_total else None
            ),
            "budget_utilization_rate": (
                round(budget_used_total / budget_limit_total, 4)
                if budget_limit_total > 0
                else None
            ),
            "budget_overrun_count": budget_overrun_count if budget_seen else 0,
        },
        "compaction_decisions": {
            "total": comp_total,
            "by_decision": dict(comp_by_decision),
            "by_reason": dict(comp_by_reason),
            "done": int(comp_by_decision.get("done", 0)),
            "skipped": int(comp_by_decision.get("skipped", 0)),
            "failed": int(comp_by_decision.get("failed", 0)),
            "tokens_before_total": tokens_before_total,
            "tokens_after_total": tokens_after_total,
            "tokens_saved_total": max(0, tokens_before_total - tokens_after_total),
            "avg_compression_ratio": (
                round(sum(comp_ratios) / len(comp_ratios), 4) if comp_ratios else None
            ),
            "summary_chars_total": sum(summary_chars_list) if summary_chars_list else None,
            "avg_summary_chars": _avg_int(summary_chars_list),
        },
    }


def _percentile(values: list[int], pct: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * pct)))
    return ordered[idx]


_ALLOW_OUTCOMES = frozenset(
    {"allow", "allow_once", "allow_session", "approved", "granted", "always"}
)
_DENY_OUTCOMES = frozenset({"deny", "denied", "rejected"})
_CANCEL_OUTCOMES = frozenset({"cancel", "cancelled", "timeout"})


def aggregate_approval_summary(
    approvals: list[dict[str, Any]],
    escalations: list[dict[str, Any]],
    turn_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """汇总审批等待分布、规则、拒绝/取消、记忆命中率与升权成功率。"""
    by_outcome: Counter[str] = Counter()
    by_rule: Counter[str] = Counter()
    waits: list[int] = []
    denied_count = 0
    cancelled_count = 0
    remembered_in_decided = 0

    for entry in approvals:
        outcome = str(entry.get("outcome") or "unknown").strip().lower()
        by_outcome[outcome] += 1
        if outcome in _DENY_OUTCOMES:
            denied_count += 1
        elif outcome in _CANCEL_OUTCOMES:
            cancelled_count += 1

        rule = entry.get("rule")
        if isinstance(rule, str) and rule.strip():
            by_rule[rule.strip()] += 1
            if "remember" in rule.lower() or "session" in rule.lower():
                remembered_in_decided += 1
        elif entry.get("remembered") is True:
            remembered_in_decided += 1

        w = entry.get("wait_ms")
        if isinstance(w, int | float) and not isinstance(w, bool) and w >= 0:
            waits.append(int(w))

    remembered_from_turns = sum(
        int((ev.get("counts") or {}).get("approvals_remembered", 0) or 0)
        for ev in turn_events
        if isinstance(ev.get("counts"), dict)
    )
    remembered_hits = max(remembered_in_decided, remembered_from_turns)
    total_decisions = len(approvals)
    remembered_denom = (
        total_decisions + remembered_from_turns if remembered_from_turns else total_decisions
    )

    esc_total = len(escalations)
    esc_success = sum(
        1
        for entry in escalations
        if str(entry.get("outcome") or "").strip().lower() in _ALLOW_OUTCOMES
        or entry.get("escalated") is True
    )
    pct = summarize_percentiles(waits)

    return {
        "total": total_decisions,
        "by_outcome": dict(by_outcome),
        "by_rule": dict(by_rule),
        "denied_count": denied_count,
        "cancelled_count": cancelled_count,
        "wait_p50_ms": pct["p50"] if waits else None,
        "wait_p90_ms": _percentile(waits, 0.90),
        "wait_max_ms": pct["max"] if waits else None,
        "approvals_remembered_hits": remembered_hits,
        "remembered_hit_rate": (
            round(remembered_hits / remembered_denom, 4) if remembered_denom else None
        ),
        "escalated_count": esc_total,
        "escalated_success_count": esc_success,
        "escalated_success_rate": (
            round(esc_success / esc_total, 4) if esc_total else None
        ),
    }
