"""统一指标视图树（供 CLI 文本、HTML 与 Web 三端复用，消除多处手工拷贝）。

纯数据构建函数，不包含渲染与 I/O。
"""

from __future__ import annotations

from typing import Any


def _fmt_pct(val: float | int | None) -> str:
    if not isinstance(val, int | float) or isinstance(val, bool):
        return "—"
    return f"{val * 100:.1f}%"


def _fmt_ms(val: float | int | None) -> str:
    if not isinstance(val, int | float) or isinstance(val, bool):
        return "—"
    if val >= 1000:
        return f"{val / 1000:.2f}s"
    return f"{int(val)}ms"


def _fmt_num(val: float | int | None) -> str:
    if not isinstance(val, int | float) or isinstance(val, bool):
        return "—"
    return f"{int(val):,}" if isinstance(val, int) else f"{val:,.2f}"


def _fmt_cost(cost_obj: dict[str, Any] | None) -> str:
    if not isinstance(cost_obj, dict) or cost_obj.get("total_cost") is None:
        return "—"
    cur = str(cost_obj.get("currency") or "USD")
    return f"{cur} {float(cost_obj['total_cost']):.4f}"


def _card(
    card_id: str,
    label: str,
    value: Any,
    formatted: str,
    *,
    unit: str = "",
    status: str = "neutral",
    note: str | None = None,
) -> dict[str, Any]:
    return {
        "id": card_id,
        "label": label,
        "value": value,
        "formatted": formatted,
        "unit": unit,
        "status": status,
        "note": note,
    }


def _env_val(env: Any) -> Any:
    return env.get("value") if isinstance(env, dict) else None


def build_audit_view_model(doc: dict[str, Any]) -> dict[str, Any]:
    """将单会话审计文档转换为标准统一指标视图树。"""
    sess = doc.get("session") or {}
    timing = doc.get("timing") or {}
    tc = doc.get("tokens_and_cost") or {}
    ctx = doc.get("context_and_cache") or {}
    diag = doc.get("diagnostics") or {}
    tasks_raw = doc.get("tasks") or {}
    t_sum = tasks_raw.get("summary") or {}
    sub = doc.get("subagents") or {}
    sec = doc.get("security_audit") or {}
    ft = doc.get("failure_taxonomy") or {}
    gc = doc.get("goal_and_compaction") or {}
    appr = doc.get("approval_summary") or {}
    waste = list(doc.get("waste_leaderboard") or ())

    health_score = diag.get("health_score")
    cache_hit = ctx.get("cache_hit_rate")
    cost_obj = tc.get("cost")
    cost_cov = tc.get("cost_coverage") or {}
    combined_tokens = int((tc.get("combined") or {}).get("total_tokens", 0) or 0)
    active_ms = timing.get("active_ms")

    ftr_env = t_sum.get("first_time_resolution_rate") or {}
    cpst_env = t_sum.get("cost_per_successful_task") or {}
    fcr_env = t_sum.get("false_completion_rate") or {}

    overview = {
        "kind": "session",
        "schema_version": doc.get("schema_version"),
        "session_id": sess.get("id"),
        "title": sess.get("title"),
        "model": sess.get("model"),
        "task_archetype": sess.get("task_archetype"),
        "data_completeness": doc.get("data_completeness"),
        "health_score": health_score,
        "findings_count": len(diag.get("findings") or ()),
        "turn_count": int(sess.get("turn_count", 0) or 0),
        "active_ms": active_ms,
        "turn_wall_ms": timing.get("turn_wall_ms"),
        "approval_wait_ms": timing.get("approval_wait_ms"),
        "tokens_main": int((tc.get("main") or {}).get("total_tokens", 0) or 0),
        "tokens_subagents": int((tc.get("subagents") or {}).get("total_tokens", 0) or 0),
        "tokens_aux": int((tc.get("aux") or {}).get("total_tokens", 0) or 0),
        "tokens_combined": combined_tokens,
        "cache_hit_rate": cache_hit,
        "cost": cost_obj,
        "main_cost": tc.get("main_cost"),
        "subagent_cost": tc.get("subagent_cost"),
        "aux_cost": tc.get("aux_cost"),
        "cost_coverage": cost_cov,
    }

    tasks_summary = {
        "total_tasks": int(t_sum.get("total_tasks", 0) or 0),
        "successful_tasks": int(t_sum.get("successful_tasks", 0) or 0),
        "verified_successful_tasks": int(t_sum.get("verified_successful_tasks", 0) or 0),
        "by_source": dict(t_sum.get("by_source") or {}),
        "by_dimension": dict(t_sum.get("by_dimension") or {}),
        "first_time_resolution_rate": ftr_env,
        "cost_per_successful_task": cpst_env,
        "false_completion_rate": fcr_env,
    }

    context_attribution = {
        "attribution": ctx.get("attribution") or {},
        "post_compaction_reread": ctx.get("post_compaction_reread") or {},
        "read_efficiency": ctx.get("read_efficiency") or {},
        "residency_cost": ctx.get("residency_cost") or {},
        "unexpected_cold_starts_count": int(ctx.get("unexpected_cold_starts_count", 0) or 0),
        "ttl_cold_starts_count": int(ctx.get("ttl_cold_starts_count", 0) or 0),
    }

    approval_and_security = {
        "approval_summary": appr,
        "sandbox_denials_count": len(sec.get("sandbox_denials") or ()),
        "hook_blocks_count": len(sec.get("hook_blocks") or ()),
        "rewinds_count": len(sec.get("rewinds") or ()),
        "permission_changes_count": len(sec.get("permission_changes") or ()),
        "mcp_external_calls": int(sec.get("mcp_external_calls", 0) or 0),
    }

    multi_agent_roi = {
        "summary": sub.get("summary") or {},
        "by_role": list(sub.get("by_role") or ()),
        "swarm": sub.get("swarm"),
        "duplicate_exploration": sub.get("duplicate_exploration") or {},
        "worktree_outcomes": sub.get("worktree_outcomes") or {},
        "branch_metrics": sub.get("branch_metrics") or {},
        "failure_codes": (ft.get("subagents") or {}).get("by_failure_code") or {},
    }

    hs_fmt = f"{health_score}/100" if isinstance(health_score, int | float) else "—"
    cpst_val = _env_val(cpst_env)
    cpst_cur = str(cpst_env.get("currency") or "USD") if isinstance(cpst_env, dict) else "USD"
    cpst_fmt = f"{cpst_cur} {float(cpst_val):.4f}" if isinstance(cpst_val, int | float) else "—"

    cards = [
        _card(
            "health_score",
            "健康评分",
            health_score,
            hs_fmt,
            unit="score",
            status=(
                "good"
                if isinstance(health_score, int | float) and health_score >= 85
                else ("warn" if isinstance(health_score, int | float) else "neutral")
            ),
        ),
        _card("active_ms", "主动耗时", active_ms, _fmt_ms(active_ms), unit="ms"),
        _card(
            "tokens_combined",
            "总 Token",
            combined_tokens,
            _fmt_num(combined_tokens),
            unit="tok",
        ),
        _card("cache_hit_rate", "缓存命中率", cache_hit, _fmt_pct(cache_hit), unit="pct"),
        _card(
            "total_cost",
            "费用",
            cost_obj.get("total_cost") if isinstance(cost_obj, dict) else None,
            _fmt_cost(cost_obj),
            unit="cost",
            note=(
                "部分子代理/模型未计价"
                if not cost_cov.get("complete") and cost_obj is not None
                else None
            ),
        ),
        _card(
            "first_time_resolution_rate",
            "一次解决率",
            _env_val(ftr_env),
            _fmt_pct(_env_val(ftr_env)),
            unit="pct",
        ),
        _card(
            "cost_per_successful_task",
            "单位成功成本",
            cpst_val,
            cpst_fmt,
            unit="cost",
        ),
        _card(
            "false_completion_rate",
            "虚报完成率",
            _env_val(fcr_env),
            _fmt_pct(_env_val(fcr_env)),
            unit="pct",
        ),
    ]

    return {
        "overview": overview,
        "tasks_summary": tasks_summary,
        "waste_leaderboard": waste,
        "context_attribution": context_attribution,
        "failure_taxonomy": ft,
        "goal_and_compaction": gc,
        "approval_and_security": approval_and_security,
        "multi_agent_roi": multi_agent_roi,
        "cards": cards,
    }


def build_multi_audit_view_model(multi_doc: dict[str, Any]) -> dict[str, Any]:
    """将跨会话多审计文档转换为标准统一指标视图树。"""
    scope = multi_doc.get("scope") or {}
    overall = multi_doc.get("overall") or {}
    tm = multi_doc.get("task_metrics") or {}
    ctx_roi = multi_doc.get("context_roi_summary") or {}
    waste = list(multi_doc.get("waste_leaderboard") or ())
    ma_roi = multi_doc.get("multi_agent_roi") or {}
    ft = multi_doc.get("failure_taxonomy_summary") or {}
    gc = multi_doc.get("goal_and_compaction_summary") or {}
    appr = multi_doc.get("approval_summary") or {}

    hs_avg = overall.get("health_score_avg")
    cache_hit = overall.get("cache_hit_rate")
    cmd_fail = overall.get("cmd_fail_rate")
    tool_err = overall.get("tool_error_rate")
    costs_by_cur = overall.get("costs_by_currency") or {}
    cost_fmt = (
        ", ".join(f"{c} {float(v):.4f}" for c, v in sorted(costs_by_cur.items()))
        if costs_by_cur
        else "—"
    )

    ftr_env = tm.get("first_time_resolution_rate") or {}
    cpst_env = tm.get("cost_per_successful_task") or {}
    fcr_env = tm.get("false_completion_rate") or {}

    overview = {
        "kind": "multi",
        "schema_version": multi_doc.get("schema_version"),
        "scope": scope,
        "session_count": int(overall.get("session_count", 0) or 0),
        "full_sessions": int(overall.get("full_sessions", 0) or 0),
        "legacy_sessions": int(overall.get("legacy_sessions", 0) or 0),
        "reviewed_sessions": int(overall.get("reviewed_sessions", 0) or 0),
        "health_score_avg": hs_avg,
        "avg_active_ms": overall.get("avg_active_ms"),
        "tokens_total": int(overall.get("tokens_total", 0) or 0),
        "cache_hit_rate": cache_hit,
        "cache_complete": overall.get("cache_complete"),
        "cache_covered_sessions": overall.get("cache_covered_sessions"),
        "cmd_fail_rate": cmd_fail,
        "tool_error_rate": tool_err,
        "costs_by_currency": costs_by_cur,
        "findings_total": int(overall.get("findings_total", 0) or 0),
    }

    tasks_summary = {
        "sessions_with_tasks": int(tm.get("sessions_with_tasks", 0) or 0),
        "total_tasks": int(tm.get("total_tasks", 0) or 0),
        "successful_tasks": int(tm.get("successful_tasks", 0) or 0),
        "verified_successful_tasks": int(tm.get("verified_successful_tasks", 0) or 0),
        "by_source": dict(tm.get("by_source") or {}),
        "by_dimension": dict(tm.get("by_dimension") or {}),
        "first_time_resolution_rate": ftr_env,
        "cost_per_successful_task": cpst_env,
        "false_completion_rate": fcr_env,
    }

    context_attribution = {
        **ctx_roi,
        "attribution": multi_doc.get("context_attribution_summary") or {},
    }

    approval_and_security = {
        "approval_summary": appr,
    }

    cpst_val = _env_val(cpst_env)
    cpst_cur = str(cpst_env.get("currency") or "USD") if isinstance(cpst_env, dict) else "USD"
    cpst_fmt = f"{cpst_cur} {float(cpst_val):.4f}" if isinstance(cpst_val, int | float) else "—"
    hs_fmt = f"{hs_avg:.1f}/100" if isinstance(hs_avg, int | float) else "—"

    cards = [
        _card(
            "session_count",
            "会话数",
            overview["session_count"],
            _fmt_num(overview["session_count"]),
            unit="int",
        ),
        _card("health_score_avg", "平均健康分", hs_avg, hs_fmt, unit="score"),
        _card("cache_hit_rate", "缓存命中率", cache_hit, _fmt_pct(cache_hit), unit="pct"),
        _card("cmd_fail_rate", "命令失败率", cmd_fail, _fmt_pct(cmd_fail), unit="pct"),
        _card("tool_error_rate", "工具错误率", tool_err, _fmt_pct(tool_err), unit="pct"),
        _card("costs", "累计费用", costs_by_cur, cost_fmt, unit="cost"),
        _card(
            "first_time_resolution_rate",
            "一次解决率",
            _env_val(ftr_env),
            _fmt_pct(_env_val(ftr_env)),
            unit="pct",
        ),
        _card(
            "cost_per_successful_task",
            "单位成功成本",
            cpst_val,
            cpst_fmt,
            unit="cost",
        ),
        _card(
            "false_completion_rate",
            "虚报完成率",
            _env_val(fcr_env),
            _fmt_pct(_env_val(fcr_env)),
            unit="pct",
        ),
    ]

    return {
        "overview": overview,
        "tasks_summary": tasks_summary,
        "waste_leaderboard": waste,
        "context_attribution": context_attribution,
        "failure_taxonomy": ft,
        "goal_and_compaction": gc,
        "approval_and_security": approval_and_security,
        "multi_agent_roi": ma_roi,
        "cards": cards,
    }
