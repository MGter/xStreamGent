"""跨会话聚合、横向切片、趋势与多会话汇总报告组装。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from xsgent.app.audit.behavior import compute_behavior_metrics
from xsgent.app.audit.multi_audit_accumulators import (
    DimensionBreakdownAccumulator,
    FailureTaxonomyAccumulator,
    GoalCompactionApprovalAccumulator,
    OutcomeAndReliabilityAccumulator,
)
from xsgent.app.audit.outcome import (
    aggregate_multi_task_metrics,
    aggregate_multi_waste_leaderboard,
)
from xsgent.app.audit.rsi import compute_rsi_from_audits
from xsgent.app.audit.sensors import skill_window_progress
from xsgent.config import ModelPrice


def summarize_protocol_buckets(proto_multi: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        proto: {
            "protocol": proto,
            "calls": pm["calls"],
            "errors": pm["errors"],
            "retries": pm["retries"],
            "retry_backoff_ms": pm["retry_backoff_ms"],
            "avg_ttft_ms": round(pm["ttft_sum"] / pm["ttft_cnt"]) if pm["ttft_cnt"] else None,
            "avg_duration_ms": round(pm["dur_sum"] / pm["dur_cnt"]) if pm["dur_cnt"] else None,
            "cache_hit_rate": (
                round(pm["cached_tokens"] / pm["prompt_tokens"], 4)
                if pm["prompt_tokens"] and pm["cache_complete"]
                else None
            ),
        }
        for proto, pm in sorted(proto_multi.items())
    }


def build_model_details(
    by_model: dict[str, dict[str, Any]],
    behavior: dict[str, Any],
    model_sessions: dict[str, set[str]],
    model_days: dict[str, dict[str, dict[str, Any]]],
    model_reasons: dict[str, Counter[str]],
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    model_names = sorted(
        set(by_model) | set(behavior),
        key=lambda n: (
            -(by_model.get(n, {}).get("calls", 0)),
            -(behavior.get(n, {}).get("tool_requests", 0)),
            n,
        ),
    )
    model_details: dict[str, dict[str, Any]] = {}
    for mname in model_names:
        bm = by_model.get(
            mname,
            {
                "price": None,
                "cost": None,
                "calls": 0,
                "errors": 0,
                "tool_calls": 0,
                "prompt_tokens": 0,
                "cached_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "duration_ms": 0,
            },
        )
        p_tok = int(bm.get("prompt_tokens", 0) or 0)
        c_tok = int(bm.get("cached_tokens", 0) or 0)
        calls = int(bm.get("calls", 0) or 0)
        dur = int(bm.get("duration_ms", 0) or 0)
        bm["cache_hit_rate"] = round(c_tok / p_tok, 4) if p_tok > 0 else None
        bm["sessions"] = len(model_sessions.get(mname, ()))
        bm["avg_duration_ms"] = round(dur / calls) if calls else None
        by_model[mname] = bm

        m_trend = [
            {
                "day": day,
                "calls": md["calls"],
                "errors": md["errors"],
                "tokens_total": md["tokens_total"],
                "cache_hit_rate": (
                    round(md["cached_tokens"] / md["prompt_tokens"], 4)
                    if md["prompt_tokens"]
                    else None
                ),
                "avg_duration_ms": round(md["duration_ms"] / md["calls"]) if md["calls"] else None,
            }
            for day in sorted(model_days.get(mname, ()))
            for md in (model_days[mname][day],)
        ]
        beh = behavior.get(mname)
        cost_obj = bm.get("cost")
        cost_total = float(cost_obj["total_cost"]) if isinstance(cost_obj, dict) else None
        exec_tools = int((beh or {}).get("executed_tools") or bm.get("tool_calls") or 0)
        model_details[mname] = {
            **bm,
            "model": mname,
            "behavior": beh,
            "behavior_metrics": compute_behavior_metrics(beh) if isinstance(beh, dict) else None,
            "cost_per_call": (
                round(cost_total / calls, 6) if cost_total is not None and calls else None
            ),
            "cost_per_tool": (
                round(cost_total / exec_tools, 6) if cost_total is not None and exec_tools else None
            ),
            "top_reason_codes": dict(model_reasons.get(mname, Counter()).most_common(12)),
            "trend": m_trend,
        }
    return model_names, model_details


def aggregate_multi_audits(
    audits: list[dict[str, Any]],
    *,
    since_days: float | None = None,
    cwd_key: str | None = None,
    include_benign_cmds: bool = False,
    archetype: str | None = None,
    prices: Mapping[str, ModelPrice] | None = None,
    logical_requests: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """从已加载的单会话 ``audit`` 列表聚合跨会话报告（含 task_metrics 与 waste_leaderboard）。"""
    dims = DimensionBreakdownAccumulator()
    multi_agent_roi = MultiAgentRoiAccumulator()
    failure_taxonomy = FailureTaxonomyAccumulator()
    goal_comp_appr = GoalCompactionApprovalAccumulator()
    outcome_rel = OutcomeAndReliabilityAccumulator()
    ctx_discovery = ContextAndDiscoveryAccumulator()

    for doc in audits:
        dims.ingest(doc)
        multi_agent_roi.ingest(doc)
        failure_taxonomy.ingest(doc)
        goal_comp_appr.ingest(doc)
        outcome_rel.ingest(doc)
        ctx_discovery.ingest(doc)

    model_names, model_details = dims.build_model_details_via(build_model_details)
    skill_progress = skill_window_progress([doc["skills"] for doc in audits])
    findings = skill_progress["findings"]
    for fd in findings:
        dims.rule_totals[fd["rule_id"]] += fd["count"]

    rsi_report = compute_rsi_from_audits(
        audits,
        since_days=since_days,
        cwd=cwd_key,
        include_benign_cmds=include_benign_cmds,
        prices=prices,
        logical_requests=logical_requests,
    )

    return {
        "schema_version": "1.2",
        "scope": {
            "since_days": since_days,
            "cwd": cwd_key,
            "archetype": archetype,
            "session_count": len(audits),
        },
        "overall": dims.build_overall(session_count=len(audits), models_count=len(model_names)),
        "by_archetype": dims.build_by_archetype(),
        "by_harness_version": dims.build_by_harness_version(),
        "by_protocol": summarize_protocol_buckets(outcome_rel.proto_multi),
        "outcome_summary": outcome_rel.outcome_summary(),
        "context_roi_summary": ctx_discovery.context_roi_summary(),
        "discovery_summary": ctx_discovery.discovery_summary(),
        "filter_roi_summary": ctx_discovery.filter_roi_summary(),
        "estimator_calibration": outcome_rel.estimator_calibration(),
        "llm_reliability_summary": outcome_rel.llm_reliability_summary(),
        "skill_window": {
            "valid_sessions": skill_progress["valid_sessions"],
            "available_sessions": skill_progress["available_sessions"],
            "required_sessions": skill_progress["required_sessions"],
        },
        "trend": dims.build_trend(),
        "model_behavior": dims.behavior,
        "by_model": dims.by_model,
        "model_details": model_details,
        "top_reason_codes": dict(dims.reason_totals.most_common(20)),
        "cross_session_findings": findings,
        "top_rules": dict(dims.rule_totals.most_common(20)),
        "failure_registry": rsi_report["failure_registry"],
        "rsi_summary": {
            "suppressed_commands": rsi_report["suppressed_commands"],
            "suppressed_timeout_dups": rsi_report["suppressed_timeout_dups"],
            "total_items": len(rsi_report["failure_registry"]),
            "lifecycle_metrics": rsi_report["rsi_lifecycle_metrics"],
            "cancellations": rsi_report["cancellations"],
        },
        "task_metrics": aggregate_multi_task_metrics(audits),
        "waste_leaderboard": aggregate_multi_waste_leaderboard(audits),
        "multi_agent_roi": multi_agent_roi.to_dict(),
        "failure_taxonomy_summary": failure_taxonomy.to_dict(),
        "goal_and_compaction_summary": goal_comp_appr.goal_and_compaction_summary(),
        "approval_summary": goal_comp_appr.approval_summary(),
        "context_attribution_summary": goal_comp_appr.context_attribution_summary(),
        "skills": dims.sorted_skills(),
        "mcp": dims.sorted_mcp(),
        "sessions": [
            {
                "id": d["session"]["id"],
                "title": d["session"]["title"],
                "created_at": d["session"]["created_at"],
                "task_archetype": d["session"].get("task_archetype", "general"),
                "xsgent_version": d["session"].get("xsgent_version", "unknown"),
                "harness_git_sha": d["session"].get("harness_git_sha"),
                "active_ms": d["timing"]["active_ms"],
                "tokens": d["tokens_and_cost"]["combined"]["total_tokens"],
                "cmd_total": d["commands"]["total"],
                "cmd_failed": d["commands"]["failed"] + d["commands"]["timeout"],
                "health_score": d["diagnostics"]["health_score"],
                "data_completeness": d["data_completeness"],
                "review_status": d["review"]["status"],
            }
            for d in audits
        ],
    }


@dataclass
class MultiAgentRoiAccumulator:
    """内聚的多会话协作 ROI 聚合状态对象（替代 32 参数散装函数）。"""

    subagent_sessions: int = 0
    subagent_total: int = 0
    subagent_completed: int = 0
    subagent_failed: int = 0
    subagent_timeout: int = 0
    subagent_cancelled: int = 0
    subagent_tokens_total: int = 0
    subagent_failure_codes: Counter[str] = field(default_factory=Counter)
    parent_reread_files_total: int = 0
    parent_reread_rates: list[float] = field(default_factory=list)
    sibling_overlap_files_total: int = 0
    swarm_sessions: int = 0
    swarm_tasks: int = 0
    swarm_tokens: int = 0
    swarm_costs_by_cur: dict[str, float] = field(default_factory=dict)
    swarm_task_durs: list[int] = field(default_factory=list)
    swarm_approvals: int = 0
    swarm_rejections: int = 0
    wt_used: int = 0
    wt_merged: int = 0
    wt_empty: int = 0
    wt_conflict: int = 0
    wt_abandoned: int = 0
    wt_oos: int = 0
    bm_signals: int = 0
    bm_router_calls: int = 0
    bm_router_tokens: int = 0
    bm_router_lats: list[int] = field(default_factory=list)
    bm_delivered: int = 0
    bm_injected: int = 0
    bm_stale: int = 0
    bm_pruned: int = 0
    bm_review_ok: int = 0
    bm_review_rej: int = 0

    def ingest(self, doc: dict[str, Any]) -> None:
        """吸纳单条会话审计文档中的多代理、Swarm、Worktree 与分支指标。"""
        sub_doc = doc.get("subagents") or {}
        sub_sum = sub_doc.get("summary") or {}
        tokens_and_cost = doc.get("tokens_and_cost") or {}
        s_cnt = int(sub_sum.get("count", 0) or 0)
        if s_cnt > 0:
            self.subagent_sessions += 1
        self.subagent_total += s_cnt
        self.subagent_completed += int(sub_sum.get("completed", 0) or 0)
        self.subagent_failed += int(sub_sum.get("failed", 0) or 0)
        self.subagent_timeout += int(sub_sum.get("timeout", 0) or 0)
        self.subagent_cancelled += int(sub_sum.get("cancelled", 0) or 0)
        self.subagent_tokens_total += int(
            (tokens_and_cost.get("subagents") or {}).get("total_tokens", 0) or 0
        )
        for node in sub_doc.get("tree") or ():
            if isinstance(node, dict) and node.get("failure_code"):
                self.subagent_failure_codes[str(node["failure_code"])] += 1
        dup_exp = sub_doc.get("duplicate_exploration") or {}
        self.parent_reread_files_total += int(dup_exp.get("parent_reread_files", 0) or 0)
        self.sibling_overlap_files_total += int(dup_exp.get("sibling_overlap_files", 0) or 0)
        if isinstance(dup_exp.get("parent_reread_rate"), int | float):
            self.parent_reread_rates.append(float(dup_exp["parent_reread_rate"]))
        wt_out = sub_doc.get("worktree_outcomes") or {}
        self.wt_used += int(wt_out.get("used", 0) or 0)
        self.wt_merged += int(wt_out.get("merged", 0) or 0)
        self.wt_empty += int(wt_out.get("empty_discarded", 0) or 0)
        self.wt_conflict += int(wt_out.get("conflict", 0) or 0)
        self.wt_abandoned += int(wt_out.get("abandoned", 0) or 0)
        self.wt_oos += int(wt_out.get("out_of_scope_count", 0) or 0)
        bm_doc = sub_doc.get("branch_metrics") or {}
        if isinstance(bm_doc, dict):
            self.bm_signals += int(bm_doc.get("signals_emitted", 0) or 0)
            rc = int(bm_doc.get("router_calls", 0) or 0)
            self.bm_router_calls += rc
            self.bm_router_tokens += int(bm_doc.get("router_tokens", 0) or 0)
            rl = bm_doc.get("router_avg_latency_ms")
            if isinstance(rl, int | float) and rc > 0:
                self.bm_router_lats.extend([int(rl)] * rc)
            self.bm_delivered += int(bm_doc.get("signals_delivered", 0) or 0)
            self.bm_injected += int(bm_doc.get("signals_injected", 0) or 0)
            self.bm_stale += int(bm_doc.get("branches_marked_stale", 0) or 0)
            self.bm_pruned += int(bm_doc.get("branches_pruned", 0) or 0)
            self.bm_review_ok += int(bm_doc.get("review_approvals", 0) or 0)
            self.bm_review_rej += int(bm_doc.get("review_rejections", 0) or 0)
        sw_info = sub_doc.get("swarm")
        if isinstance(sw_info, dict) and sw_info:
            self.swarm_sessions += 1
            self.swarm_tasks += int(sw_info.get("tasks_total", 0) or 0)
            self.swarm_approvals += int(sw_info.get("review_approvals", 0) or 0)
            self.swarm_rejections += int(sw_info.get("review_rejections", 0) or 0)
            self.swarm_tokens += int(
                (tokens_and_cost.get("subagents") or {}).get("total_tokens", 0) or 0
            )
            sub_cost_obj = tokens_and_cost.get("subagent_cost")
            if isinstance(sub_cost_obj, dict) and sub_cost_obj.get("total_cost") is not None:
                scur = str(sub_cost_obj.get("currency") or "USD")
                self.swarm_costs_by_cur[scur] = self.swarm_costs_by_cur.get(scur, 0.0) + float(
                    sub_cost_obj["total_cost"]
                )
            for titem in (doc.get("tasks") or {}).get("items") or ():
                if (
                    isinstance(titem, dict)
                    and titem.get("source") == "swarm"
                    and isinstance(titem.get("duration_ms"), int | float)
                ):
                    self.swarm_task_durs.append(int(titem["duration_ms"]))

    def to_dict(self) -> dict[str, Any]:
        """组装多会话协作 ROI 字典（保持既有字段名、精度与 null 语义不变）。"""
        total_fail_codes = sum(self.subagent_failure_codes.values())
        return {
            "subagent_sessions": self.subagent_sessions,
            "subagent_total": self.subagent_total,
            "subagent_completed": self.subagent_completed,
            "subagent_failed": self.subagent_failed,
            "subagent_timeout": self.subagent_timeout,
            "subagent_cancelled": self.subagent_cancelled,
            "subagent_tokens_total": self.subagent_tokens_total,
            "subagent_failure_codes": [
                {
                    "failure_code": code,
                    "count": cnt,
                    "share": round(cnt / total_fail_codes, 4),
                }
                for code, cnt in self.subagent_failure_codes.most_common(15)
            ],
            "parent_reread_files_total": self.parent_reread_files_total,
            "parent_reread_rate_avg": (
                round(sum(self.parent_reread_rates) / len(self.parent_reread_rates), 4)
                if self.parent_reread_rates
                else None
            ),
            "sibling_overlap_files_total": self.sibling_overlap_files_total,
            "swarm": {
                "sessions": self.swarm_sessions,
                "tasks_total": self.swarm_tasks,
                "total_tokens": self.swarm_tokens,
                "costs_by_currency": {
                    k: round(v, 6) for k, v in sorted(self.swarm_costs_by_cur.items())
                },
                "avg_task_duration_ms": (
                    round(sum(self.swarm_task_durs) / len(self.swarm_task_durs))
                    if self.swarm_task_durs
                    else None
                ),
                "review_approvals": self.swarm_approvals,
                "review_rejections": self.swarm_rejections,
            },
            "worktree_outcomes": {
                "used": self.wt_used,
                "merged": self.wt_merged,
                "empty_discarded": self.wt_empty,
                "conflict": self.wt_conflict,
                "abandoned": self.wt_abandoned,
                "out_of_scope_count": self.wt_oos,
                "merge_rate": round(self.wt_merged / self.wt_used, 4) if self.wt_used else None,
            },
            "branch_metrics": {
                "signals_emitted": self.bm_signals,
                "router_calls": self.bm_router_calls,
                "router_tokens": self.bm_router_tokens,
                "router_avg_latency_ms": (
                    round(sum(self.bm_router_lats) / len(self.bm_router_lats))
                    if self.bm_router_lats
                    else None
                ),
                "signals_delivered": self.bm_delivered,
                "signals_injected": self.bm_injected,
                "branches_marked_stale": self.bm_stale,
                "branches_pruned": self.bm_pruned,
                "review_approvals": self.bm_review_ok,
                "review_rejections": self.bm_review_rej,
            },
        }


@dataclass
class ContextAndDiscoveryAccumulator:
    """内聚的上下文 ROI、发现漏斗与命令过滤压缩聚合状态对象（0037 PR3）。"""

    unexpected_cold: int = 0
    ttl_cold: int = 0
    calls_trimmed: int = 0
    hard_trim_calls: int = 0
    hard_shortened_tools: int = 0
    rolling_fold_calls: int = 0
    rolling_fold_exposures: int = 0
    rolling_unique_outputs: int = 0
    unknown_trim_calls: int = 0
    dropped_turns: int = 0
    shortened_tools: int = 0
    comp_analyzed: int = 0
    pre_files: int = 0
    reread_files: int = 0
    token_steps: int = 0
    files_read: int = 0
    files_used: int = 0
    search_calls: int = 0
    empty_searches: int = 0
    followed_searches: int = 0
    mcp_call_invocations: int = 0
    deferred_builtin_calls: int = 0
    deferred_builtin_bypasses: int = 0
    symbol_calls: int = 0
    raw_explore_calls: int = 0
    compacted_count: int = 0
    recalled_count: int = 0
    raw_chars_total: int = 0
    compacted_chars_total: int = 0
    fallback_count: int = 0
    fallback_reasons: Counter[str] = field(default_factory=Counter)
    unrecalled_retry_suspects: int = 0

    def ingest(self, doc: dict[str, Any]) -> None:
        """从单会话审计文档中累计上下文效率、发现漏斗与命令过滤指标。"""
        ctx_d = doc.get("context_and_cache") or {}
        self.unexpected_cold += int(ctx_d.get("unexpected_cold_starts_count", 0) or 0)
        self.ttl_cold += int(ctx_d.get("ttl_cold_starts_count", 0) or 0)
        ct_d = ctx_d.get("context_trimmed") or {}
        self.calls_trimmed += int(ct_d.get("calls_trimmed", 0) or 0)
        self.hard_trim_calls += int(ct_d.get("hard_trim_calls", 0) or 0)
        self.hard_shortened_tools += int(ct_d.get("hard_shortened_tools_total", 0) or 0)
        self.rolling_fold_calls += int(ct_d.get("rolling_fold_calls", 0) or 0)
        self.rolling_fold_exposures += int(ct_d.get("rolling_fold_exposures", 0) or 0)
        self.rolling_unique_outputs += int(ct_d.get("rolling_unique_outputs", 0) or 0)
        self.unknown_trim_calls += int(ct_d.get("unknown_trim_calls", 0) or 0)
        self.dropped_turns += int(ct_d.get("dropped_turns_total", 0) or 0)
        self.shortened_tools += int(ct_d.get("shortened_tools_total", 0) or 0)
        pcr = ctx_d.get("post_compaction_reread") or {}
        self.comp_analyzed += int(pcr.get("compactions_analyzed", 0) or 0)
        self.pre_files += int(pcr.get("pre_files", 0) or 0)
        self.reread_files += int(pcr.get("reread_files", 0) or 0)
        self.token_steps += int(
            (ctx_d.get("residency_cost") or {}).get("total_token_steps", 0) or 0
        )
        re_d = ctx_d.get("read_efficiency") or {}
        self.files_read += int(re_d.get("files_read", 0) or 0)
        self.files_used += int(re_d.get("files_used", 0) or 0)

        tools_d = doc.get("tools") or {}
        df = tools_d.get("discovery_funnel") or {}
        self.search_calls += int(df.get("search_calls", 0) or 0)
        self.empty_searches += int(df.get("empty_searches", 0) or 0)
        self.followed_searches += int(df.get("searches_followed_by_call", 0) or 0)
        self.mcp_call_invocations += int(df.get("mcp_call_invocations", 0) or 0)
        self.deferred_builtin_calls += int(df.get("deferred_builtin_calls", 0) or 0)
        self.deferred_builtin_bypasses += int(df.get("deferred_builtin_bypasses", 0) or 0)
        sn = tools_d.get("symbol_nav") or {}
        self.symbol_calls += int(sn.get("symbol_calls", 0) or 0)
        self.raw_explore_calls += int(sn.get("raw_explore_calls", 0) or 0)

        cs = (doc.get("commands") or {}).get("compaction_stats") or {}
        self.compacted_count += int(cs.get("compacted_count", 0) or 0)
        self.recalled_count += int(cs.get("recalled_count", 0) or 0)
        self.raw_chars_total += int(cs.get("raw_chars_total", 0) or 0)
        self.compacted_chars_total += int(cs.get("compacted_chars_total", 0) or 0)
        self.fallback_count += int(cs.get("fallback_count", 0) or 0)
        for rk, rv in (cs.get("by_fallback_reason") or {}).items():
            self.fallback_reasons[str(rk)] += int(rv)
        self.unrecalled_retry_suspects += int(cs.get("unrecalled_retry_suspects", 0) or 0)

    def context_roi_summary(self) -> dict[str, Any]:
        cx_wasted = max(0, self.files_read - self.files_used)
        return {
            "unexpected_cold_starts": self.unexpected_cold,
            "ttl_cold_starts": self.ttl_cold,
            "calls_trimmed": self.calls_trimmed,
            "definition_version": "context-trim-v3",
            "hard_trim_calls": self.hard_trim_calls,
            "hard_shortened_tools_total": self.hard_shortened_tools,
            "rolling_fold_calls": self.rolling_fold_calls,
            "rolling_fold_exposures": self.rolling_fold_exposures,
            "rolling_unique_outputs": self.rolling_unique_outputs,
            "unknown_trim_calls": self.unknown_trim_calls,
            "dropped_turns_total": self.dropped_turns,
            "shortened_tools_total": self.shortened_tools,
            "compactions_analyzed": self.comp_analyzed,
            "pre_files": self.pre_files,
            "reread_files": self.reread_files,
            "post_compaction_reread_rate": (
                round(self.reread_files / self.pre_files, 4) if self.pre_files else None
            ),
            "total_token_steps": self.token_steps,
            "files_read": self.files_read,
            "files_used": self.files_used,
            "wasted_read_rate": round(cx_wasted / self.files_read, 4) if self.files_read else None,
        }

    def discovery_summary(self) -> dict[str, Any]:
        total_nav = self.symbol_calls + self.raw_explore_calls
        return {
            "search_calls": self.search_calls,
            "empty_searches": self.empty_searches,
            "empty_search_rate": (
                round(self.empty_searches / self.search_calls, 4) if self.search_calls else None
            ),
            "searches_followed_by_call": self.followed_searches,
            "search_to_call_rate": (
                round(self.followed_searches / self.search_calls, 4) if self.search_calls else None
            ),
            "mcp_call_invocations": self.mcp_call_invocations,
            "deferred_builtin_calls": self.deferred_builtin_calls,
            "deferred_builtin_bypasses": self.deferred_builtin_bypasses,
            "symbol_calls": self.symbol_calls,
            "raw_explore_calls": self.raw_explore_calls,
            "symbol_adoption_rate": (
                round(self.symbol_calls / total_nav, 4) if total_nav > 0 else None
            ),
        }

    def filter_roi_summary(self) -> dict[str, Any]:
        fl_saved = max(0, self.raw_chars_total - self.compacted_chars_total)
        return {
            "compacted_count": self.compacted_count,
            "recalled_count": self.recalled_count,
            "spill_recall_rate": (
                round(self.recalled_count / self.compacted_count, 4)
                if self.compacted_count
                else None
            ),
            "raw_chars_total": self.raw_chars_total,
            "compacted_chars_total": self.compacted_chars_total,
            "saved_chars_total": fl_saved,
            "est_saved_tokens": fl_saved // 3,
            "compression_ratio": (
                round(self.compacted_chars_total / self.raw_chars_total, 4)
                if self.raw_chars_total > 0
                else None
            ),
            "fallback_count": self.fallback_count,
            "by_fallback_reason": dict(self.fallback_reasons),
            "unrecalled_retry_suspects": self.unrecalled_retry_suspects,
        }
