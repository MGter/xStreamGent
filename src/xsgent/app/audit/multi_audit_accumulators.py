"""跨会话审计聚合的内聚累加器模块（0038 38-R1）。

将原 793 行 ``aggregate_multi_audits()`` 按领域拆分为 4 个独立累加器：
- ``FailureTaxonomyAccumulator``：失败分类学（LLM / 截断 / 回合 / 工具 / 钩子 / 后台任务 / 子代理）
- ``GoalCompactionApprovalAccumulator``：目标评估、上下文压缩、审批汇总与上下文归因
- ``OutcomeAndReliabilityAccumulator``：结果返工、LLM 可靠性、协议分桶与估算器校准
- ``DimensionBreakdownAccumulator``：总体指标、按天/模型/任务类型/版本切片、Skill 与 MCP 统计
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from xsgent.app.audit.behavior import merge_behavior
from xsgent.app.audit.context_roi import calibration_stats


@dataclass
class FailureTaxonomyAccumulator:
    """跨会话 P1 失败分类学聚合。"""

    http_status: Counter[str] = field(default_factory=Counter)
    llm_err_kind: Counter[str] = field(default_factory=Counter)
    retry_reasons: Counter[str] = field(default_factory=Counter)
    turn_err_code: Counter[str] = field(default_factory=Counter)
    turn_err_kind: Counter[str] = field(default_factory=Counter)
    tool_err_kind: Counter[str] = field(default_factory=Counter)
    param_fallback_total: int = 0
    llm_cancelled: int = 0
    trunc_total: int = 0
    trunc_recovered: int = 0
    unaccounted_ms: int = 0
    ctx_assembly_ms: int = 0
    hook_output_chars: int = 0
    bg_total: int = 0
    bg_by_status: Counter[str] = field(default_factory=Counter)
    sub_partial_preserved: int = 0

    def ingest(self, doc: dict[str, Any]) -> None:
        ft_doc = doc.get("failure_taxonomy") or {}
        ft_llm = ft_doc.get("llm") or {}
        for k, v in (ft_llm.get("by_http_status") or {}).items():
            self.http_status[str(k)] += int(v)
        for k, v in (ft_llm.get("by_error_kind") or {}).items():
            self.llm_err_kind[str(k)] += int(v)
        for k, v in (ft_llm.get("by_retry_reason") or {}).items():
            self.retry_reasons[str(k)] += int(v)
        self.param_fallback_total += int(ft_llm.get("param_fallback_count", 0) or 0)
        self.llm_cancelled += int(ft_llm.get("cancelled_calls", 0) or 0)
        ft_trunc = ft_doc.get("truncation") or {}
        self.trunc_total += int(ft_trunc.get("total", 0) or 0)
        self.trunc_recovered += int(ft_trunc.get("recovered_count", 0) or 0)
        ft_turns = ft_doc.get("turns") or {}
        for k, v in (ft_turns.get("by_error_code") or {}).items():
            self.turn_err_code[str(k)] += int(v)
        for k, v in (ft_turns.get("by_error_kind") or {}).items():
            self.turn_err_kind[str(k)] += int(v)
        self.unaccounted_ms += int(ft_turns.get("unaccounted_ms_total", 0) or 0)
        self.ctx_assembly_ms += int(ft_turns.get("context_assembly_ms_total", 0) or 0)
        for k, v in ((ft_doc.get("tools") or {}).get("by_error_kind") or {}).items():
            self.tool_err_kind[str(k)] += int(v)
        self.hook_output_chars += int((ft_doc.get("hooks") or {}).get("output_chars_total", 0) or 0)
        ft_bg = ft_doc.get("bg_jobs") or {}
        self.bg_total += int(ft_bg.get("total", 0) or 0)
        for k, v in (ft_bg.get("by_status") or {}).items():
            self.bg_by_status[str(k)] += int(v)
        self.sub_partial_preserved += int(
            (ft_doc.get("subagents") or {}).get("partial_result_preserved_count", 0) or 0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "llm": {
                "by_http_status": dict(self.http_status),
                "by_error_kind": dict(self.llm_err_kind),
                "by_retry_reason": dict(self.retry_reasons),
                "param_fallback_count": self.param_fallback_total,
                "cancelled_calls": self.llm_cancelled,
            },
            "truncation": {
                "total": self.trunc_total,
                "recovered_count": self.trunc_recovered,
                "recovery_rate": (
                    round(self.trunc_recovered / self.trunc_total, 4) if self.trunc_total else None
                ),
            },
            "turns": {
                "by_error_code": dict(self.turn_err_code),
                "by_error_kind": dict(self.turn_err_kind),
                "unaccounted_ms_total": self.unaccounted_ms,
                "context_assembly_ms_total": self.ctx_assembly_ms,
            },
            "tools": {"by_error_kind": dict(self.tool_err_kind)},
            "hooks": {"output_chars_total": self.hook_output_chars},
            "bg_jobs": {"total": self.bg_total, "by_status": dict(self.bg_by_status)},
            "subagents": {"partial_result_preserved_count": self.sub_partial_preserved},
        }


@dataclass
class GoalCompactionApprovalAccumulator:
    """跨会话目标评估、自动压缩、审批汇总与上下文归因聚合。"""

    goal_total: int = 0
    goal_overruns: int = 0
    goal_verdicts: Counter[str] = field(default_factory=Counter)
    comp_total: int = 0
    comp_done: int = 0
    comp_skipped: int = 0
    comp_failed: int = 0
    comp_reasons: Counter[str] = field(default_factory=Counter)
    comp_before: int = 0
    comp_after: int = 0
    appr_total: int = 0
    appr_denied: int = 0
    appr_cancelled: int = 0
    appr_remembered: int = 0
    appr_esc_total: int = 0
    appr_esc_ok: int = 0
    appr_by_outcome: Counter[str] = field(default_factory=Counter)
    appr_by_rule: Counter[str] = field(default_factory=Counter)
    ca_sys_token_steps: int = 0
    ca_tools_token_steps: int = 0
    ca_prefix_changes: int = 0
    ca_cold_tokens: int = 0
    ca_cold_by_section: dict[str, dict[str, Any]] = field(default_factory=dict)

    def ingest(self, doc: dict[str, Any]) -> None:
        gc_doc = doc.get("goal_and_compaction") or {}
        ge = gc_doc.get("goal_evaluations") or {}
        self.goal_total += int(ge.get("total", 0) or 0)
        self.goal_overruns += int(ge.get("budget_overrun_count", 0) or 0)
        for k, v in (ge.get("by_verdict") or {}).items():
            self.goal_verdicts[str(k)] += int(v)
        cd = gc_doc.get("compaction_decisions") or {}
        self.comp_total += int(cd.get("total", 0) or 0)
        self.comp_done += int(cd.get("done", 0) or 0)
        self.comp_skipped += int(cd.get("skipped", 0) or 0)
        self.comp_failed += int(cd.get("failed", 0) or 0)
        self.comp_before += int(cd.get("tokens_before_total", 0) or 0)
        self.comp_after += int(cd.get("tokens_after_total", 0) or 0)
        for k, v in (cd.get("by_reason") or {}).items():
            self.comp_reasons[str(k)] += int(v)

        ap = doc.get("approval_summary") or {}
        self.appr_total += int(ap.get("total", 0) or 0)
        self.appr_denied += int(ap.get("denied_count", 0) or 0)
        self.appr_cancelled += int(ap.get("cancelled_count", 0) or 0)
        self.appr_remembered += int(ap.get("approvals_remembered_hits", 0) or 0)
        self.appr_esc_total += int(ap.get("escalated_count", 0) or 0)
        self.appr_esc_ok += int(ap.get("escalated_success_count", 0) or 0)
        for k, v in (ap.get("by_outcome") or {}).items():
            self.appr_by_outcome[str(k)] += int(v)
        for k, v in (ap.get("by_rule") or {}).items():
            self.appr_by_rule[str(k)] += int(v)

        ca = (doc.get("context_and_cache") or {}).get("attribution") or {}
        self.ca_sys_token_steps += int(ca.get("system_prompt_token_steps", 0) or 0)
        self.ca_tools_token_steps += int(ca.get("tools_schema_token_steps", 0) or 0)
        self.ca_prefix_changes += int(ca.get("prefix_change_events", 0) or 0)
        self.ca_cold_tokens += int(ca.get("cold_start_tokens_attributed", 0) or 0)
        for cs_row in ca.get("cold_start_by_section") or ():
            if isinstance(cs_row, dict) and cs_row.get("section"):
                sec_name = str(cs_row["section"])
                sec_slot = self.ca_cold_by_section.setdefault(
                    sec_name, {"section": sec_name, "count": 0, "uncached_tokens": 0}
                )
                sec_slot["count"] += int(cs_row.get("count", 0) or 0)
                sec_slot["uncached_tokens"] += int(cs_row.get("uncached_tokens", 0) or 0)

    def goal_and_compaction_summary(self) -> dict[str, Any]:
        return {
            "goal_evaluations": {
                "total": self.goal_total,
                "by_verdict": dict(self.goal_verdicts),
                "budget_overrun_count": self.goal_overruns,
            },
            "compaction_decisions": {
                "total": self.comp_total,
                "done": self.comp_done,
                "skipped": self.comp_skipped,
                "failed": self.comp_failed,
                "by_reason": dict(self.comp_reasons),
                "tokens_before_total": self.comp_before,
                "tokens_after_total": self.comp_after,
                "tokens_saved_total": max(0, self.comp_before - self.comp_after),
            },
        }

    def approval_summary(self) -> dict[str, Any]:
        return {
            "total": self.appr_total,
            "by_outcome": dict(self.appr_by_outcome),
            "by_rule": dict(self.appr_by_rule),
            "denied_count": self.appr_denied,
            "cancelled_count": self.appr_cancelled,
            "approvals_remembered_hits": self.appr_remembered,
            "escalated_count": self.appr_esc_total,
            "escalated_success_count": self.appr_esc_ok,
            "escalated_success_rate": (
                round(self.appr_esc_ok / self.appr_esc_total, 4) if self.appr_esc_total else None
            ),
        }

    def context_attribution_summary(self) -> dict[str, Any]:
        return {
            "system_prompt_token_steps": self.ca_sys_token_steps,
            "tools_schema_token_steps": self.ca_tools_token_steps,
            "prefix_change_events": self.ca_prefix_changes,
            "cold_start_tokens_attributed": self.ca_cold_tokens,
            "cold_start_by_section": sorted(
                self.ca_cold_by_section.values(),
                key=lambda x: (-x["uncached_tokens"], -x["count"], x["section"]),
            ),
        }


@dataclass
class OutcomeAndReliabilityAccumulator:
    """跨会话结果/返工、LLM 可靠性、协议分桶与估算器校准聚合。"""

    turns_edits: int = 0
    turns_verified: int = 0
    first_pass_ok: int = 0
    final_green: int = 0
    fix_cycles: int = 0
    gross_lines: int = 0
    net_lines: int = 0
    has_net: bool = False
    interjections: int = 0
    rewinds: int = 0
    escalations: int = 0
    cancels: int = 0
    cancels_early: int = 0
    cancels_late: int = 0
    thumbs_up: int = 0
    thumbs_down: int = 0
    rel_calls: int = 0
    rel_errors: int = 0
    rel_retries: int = 0
    rel_backoff_ms: int = 0
    rel_retried_calls: int = 0
    rel_fr_counts: Counter[str] = field(default_factory=Counter)
    rel_fr_by_model: dict[str, Counter[str]] = field(default_factory=dict)
    proto_multi: dict[str, dict[str, Any]] = field(default_factory=dict)
    cal_ratios_all: list[float] = field(default_factory=list)
    cal_by_model_all: dict[str, list[float]] = field(default_factory=dict)

    def ingest(self, doc: dict[str, Any]) -> None:
        oc = doc.get("outcome_and_rework") or {}
        evl = oc.get("edit_verify_loop") or {}
        churn = oc.get("edit_churn") or {}
        fr = oc.get("user_friction") or {}
        lr = doc.get("llm_reliability") or {}
        lr_ret = lr.get("retries") or {}
        lr_fr = lr.get("finish_reasons") or {}

        self.turns_edits += int(evl.get("turns_with_edits", 0) or 0)
        self.turns_verified += int(evl.get("turns_with_edits_verified", 0) or 0)
        self.first_pass_ok += int(evl.get("first_pass_verify_ok", 0) or 0)
        self.final_green += int(evl.get("final_verify_green_turns", 0) or 0)
        self.fix_cycles += int(evl.get("fix_cycles", 0) or 0)
        self.gross_lines += int(churn.get("gross_lines_changed", 0) or 0)
        if churn.get("net_lines_changed") is not None:
            self.has_net = True
            self.net_lines += int(churn["net_lines_changed"])
        self.interjections += int(fr.get("interjections", 0) or 0)
        self.rewinds += int(fr.get("rewinds", 0) or 0)
        self.escalations += int(fr.get("model_escalations", 0) or 0)
        self.cancels += int(fr.get("cancellations_total", 0) or 0)
        self.cancels_early += int(fr.get("cancellations_early", 0) or 0)
        self.cancels_late += int(fr.get("cancellations_late", 0) or 0)
        self.thumbs_up += int(fr.get("thumbs_up", 0) or 0)
        self.thumbs_down += int(fr.get("thumbs_down", 0) or 0)

        self.rel_retries += int(lr_ret.get("total_retry_count", 0) or 0)
        self.rel_backoff_ms += int(lr_ret.get("total_retry_backoff_ms", 0) or 0)
        self.rel_retried_calls += int(lr_ret.get("retried_calls", 0) or 0)
        for fk, fv in (lr_fr.get("counts") or {}).items():
            self.rel_fr_counts[str(fk)] += int(fv)
        for fm, fdict in (lr_fr.get("by_model") or {}).items():
            if isinstance(fdict, dict):
                mc = self.rel_fr_by_model.setdefault(str(fm), Counter())
                for fk, fv in fdict.items():
                    mc[str(fk)] += int(fv)

        for req in doc.get("requests") or ():
            if not isinstance(req, dict):
                continue
            self.rel_calls += 1
            if req.get("status") == "error":
                self.rel_errors += 1
            if str(req.get("purpose") or "main") != "main":
                continue
            proto = str(req.get("protocol") or "unknown")
            pm = self.proto_multi.setdefault(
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
            pm["calls"] += 1
            if req.get("status") == "error":
                pm["errors"] += 1
            pm["retries"] += int(req.get("retry_count", 0) or 0)
            pm["retry_backoff_ms"] += int(req.get("retry_backoff_ms", 0) or 0)
            if isinstance(req.get("ttft_ms"), int | float):
                pm["ttft_sum"] += int(req["ttft_ms"])
                pm["ttft_cnt"] += 1
            if isinstance(req.get("duration_ms"), int | float):
                pm["dur_sum"] += int(req["duration_ms"])
                pm["dur_cnt"] += 1
            u = req.get("usage")
            if isinstance(u, dict) and u.get("prompt_tokens"):
                pm["prompt_tokens"] += int(u.get("prompt_tokens", 0) or 0)
                if u.get("cached_tokens") is None:
                    pm["cache_complete"] = False
                else:
                    pm["cached_tokens"] += int(u.get("cached_tokens", 0) or 0)
                est_t = req.get("estimated_prompt_tokens")
                if isinstance(est_t, int | float) and est_t > 0:
                    ratio = float(est_t) / float(u["prompt_tokens"])
                    self.cal_ratios_all.append(ratio)
                    self.cal_by_model_all.setdefault(str(req.get("model") or "unknown"), []).append(
                        ratio
                    )

    def outcome_summary(self) -> dict[str, Any]:
        return {
            "turns_with_edits": self.turns_edits,
            "turns_with_edits_verified": self.turns_verified,
            "verify_coverage_rate": (
                round(self.turns_verified / self.turns_edits, 4) if self.turns_edits else None
            ),
            "first_pass_verify_ok": self.first_pass_ok,
            "first_pass_verify_rate": (
                round(self.first_pass_ok / self.turns_verified, 4) if self.turns_verified else None
            ),
            "final_verify_green_turns": self.final_green,
            "final_verify_green_rate": (
                round(self.final_green / self.turns_verified, 4) if self.turns_verified else None
            ),
            "fix_cycles": self.fix_cycles,
            "gross_lines_changed": self.gross_lines,
            "net_lines_changed": self.net_lines if self.has_net else None,
            "churn_ratio": (
                round(self.gross_lines / self.net_lines, 2)
                if self.has_net and self.net_lines > 0
                else None
            ),
            "interjections": self.interjections,
            "rewinds": self.rewinds,
            "model_escalations": self.escalations,
            "cancellations_total": self.cancels,
            "cancellations_early": self.cancels_early,
            "cancellations_late": self.cancels_late,
            "thumbs_up": self.thumbs_up,
            "thumbs_down": self.thumbs_down,
        }

    def estimator_calibration(self) -> dict[str, Any]:
        return {
            **calibration_stats(self.cal_ratios_all),
            "by_model": {
                m: calibration_stats(rs) for m, rs in sorted(self.cal_by_model_all.items())
            },
        }

    def llm_reliability_summary(self) -> dict[str, Any]:
        return {
            "total_calls": self.rel_calls,
            "total_errors": self.rel_errors,
            "total_retry_count": self.rel_retries,
            "total_retry_backoff_ms": self.rel_backoff_ms,
            "retried_calls": self.rel_retried_calls,
            "finish_reasons": {
                "counts": dict(self.rel_fr_counts),
                "length_truncations": int(self.rel_fr_counts.get("length", 0)),
                "by_model": {m: dict(c) for m, c in sorted(self.rel_fr_by_model.items())},
            },
        }


@dataclass
class DimensionBreakdownAccumulator:
    """总体汇总、按天/模型/任务类型/版本横向切片、Skill 与 MCP 统计累加器。"""

    by_day: dict[str, dict[str, Any]] = field(default_factory=dict)
    reason_totals: Counter[str] = field(default_factory=Counter)
    rule_totals: Counter[str] = field(default_factory=Counter)
    skill_stats: dict[str, dict[str, Any]] = field(default_factory=dict)
    mcp_stats: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_model: dict[str, dict[str, Any]] = field(default_factory=dict)
    model_reasons: dict[str, Counter[str]] = field(default_factory=dict)
    model_sessions: dict[str, set[str]] = field(default_factory=dict)
    model_days: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    behavior: dict[str, Any] = field(default_factory=dict)
    arch_acc: dict[str, dict[str, Any]] = field(default_factory=dict)
    ver_acc: dict[str, dict[str, Any]] = field(default_factory=dict)
    costs_by_currency: dict[str, float] = field(default_factory=dict)
    health_scores: list[int] = field(default_factory=list)

    full_sessions: int = 0
    legacy_sessions: int = 0
    reviewed_sessions: int = 0
    active_ms_total: int = 0
    active_sessions: int = 0
    tokens_total: int = 0
    main_prompt_total: int = 0
    main_cached_total: int = 0
    cache_prompt_total: int = 0
    cache_cached_total: int = 0
    prompt_sessions: int = 0
    cache_covered_sessions: int = 0
    cmd_total: int = 0
    cmd_ok: int = 0
    cmd_failed: int = 0
    tool_total: int = 0
    tool_errors: int = 0
    findings_total: int = 0

    def ingest(self, doc: dict[str, Any]) -> None:
        sess = doc.get("session") or {}
        sid = sess["id"]
        if doc.get("data_completeness") == "full":
            self.full_sessions += 1
        else:
            self.legacy_sessions += 1
        if (doc.get("review") or {}).get("status", "unreviewed") != "unreviewed":
            self.reviewed_sessions += 1
        raw_hs = doc["diagnostics"].get("health_score")
        hs_s = int(raw_hs) if isinstance(raw_hs, int | float) else None
        if hs_s is not None:
            self.health_scores.append(hs_s)
        self.findings_total += len(doc["diagnostics"]["findings"])

        am = doc["timing"].get("active_ms")
        if isinstance(am, int | float):
            self.active_ms_total += int(am)
            self.active_sessions += 1
        tok_s = int(doc["tokens_and_cost"]["combined"]["total_tokens"])
        p_tok_s = int(doc["tokens_and_cost"]["main"]["prompt_tokens"])
        c_tok_s = int(doc["tokens_and_cost"]["main"]["cached_tokens"])
        cmd_t_s = int(doc["commands"]["total"])
        cmd_f_s = int(doc["commands"]["failed"]) + int(doc["commands"]["timeout"])
        self.tokens_total += tok_s
        self.main_cached_total += c_tok_s
        self.main_prompt_total += p_tok_s
        sess_cache_rate = (doc.get("context_and_cache") or {}).get("cache_hit_rate")
        sess_cache_complete = isinstance(sess_cache_rate, int | float)
        if p_tok_s > 0:
            self.prompt_sessions += 1
            if sess_cache_complete:
                self.cache_covered_sessions += 1
                self.cache_prompt_total += p_tok_s
                self.cache_cached_total += c_tok_s
        self.cmd_total += cmd_t_s
        self.cmd_ok += int(doc["commands"]["ok"])
        self.cmd_failed += cmd_f_s
        self.tool_total += int(doc["tools"]["total"])
        self.tool_errors += int(doc["tools"]["errors"])

        merge_behavior(self.behavior, doc["model_behavior"])
        day = str(sess.get("created_at") or "")[:10] or "unknown"
        self._ingest_models(doc, sid, day)
        self._ingest_day(
            doc, day, am, cmd_t_s, cmd_f_s, tok_s, c_tok_s, p_tok_s, sess_cache_complete
        )
        self._ingest_skills_and_mcp(doc)
        self._ingest_archetype_and_version(
            doc, sess, am, tok_s, p_tok_s, c_tok_s, sess_cache_complete, cmd_t_s, cmd_f_s, hs_s
        )

    def _ingest_models(self, doc: dict[str, Any], sid: str, day: str) -> None:
        for name, metrics in doc["tokens_and_cost"]["by_model"].items():
            group = self.by_model.setdefault(name, {"price": metrics["price"], "cost": None})
            self.model_sessions.setdefault(name, set()).add(sid)
            for key, value in metrics.items():
                if isinstance(value, int):
                    group[key] = group.get(key, 0) + value
            if metrics["cost"]:
                cur = str(metrics["cost"]["currency"])
                subtotal = group["cost"] or {"currency": cur}
                for key, value in metrics["cost"].items():
                    if key != "currency":
                        subtotal[key] = subtotal.get(key, 0.0) + value
                group["cost"] = subtotal
                self.costs_by_currency[cur] = self.costs_by_currency.get(cur, 0.0) + float(
                    metrics["cost"].get("total_cost", 0.0)
                )
            mday = self.model_days.setdefault(name, {}).setdefault(
                day,
                {
                    "day": day,
                    "calls": 0,
                    "errors": 0,
                    "tokens_total": 0,
                    "prompt_tokens": 0,
                    "cached_tokens": 0,
                    "duration_ms": 0,
                },
            )
            mday["calls"] += int(metrics.get("calls", 0))
            mday["errors"] += int(metrics.get("errors", 0))
            mday["tokens_total"] += int(metrics.get("total_tokens", 0))
            mday["prompt_tokens"] += int(metrics.get("prompt_tokens", 0))
            mday["cached_tokens"] += int(metrics.get("cached_tokens", 0))
            mday["duration_ms"] += int(metrics.get("duration_ms", 0))

        for rec in doc["commands"]["records"]:
            mname = rec.get("model")
            rc = rec.get("reason_code")
            if mname and rc and rc not in ("OK", "READ_DEDUP_HIT"):
                self.model_reasons.setdefault(str(mname), Counter())[str(rc)] += 1
        for mname in doc["model_behavior"]:
            self.model_sessions.setdefault(mname, set()).add(sid)

    def _ingest_day(
        self,
        doc: dict[str, Any],
        day: str,
        am: Any,
        cmd_t_s: int,
        cmd_f_s: int,
        tok_s: int,
        c_tok_s: int,
        p_tok_s: int,
        sess_cache_complete: bool,
    ) -> None:
        d = self.by_day.setdefault(
            day,
            {
                "day": day,
                "sessions": 0,
                "active_ms_total": 0,
                "active_sessions": 0,
                "cmd_total": 0,
                "cmd_failed": 0,
                "tokens_total": 0,
                "cached_tokens": 0,
                "prompt_tokens": 0,
                "cache_cached_tokens": 0,
                "cache_prompt_tokens": 0,
                "findings_count": 0,
            },
        )
        d["sessions"] += 1
        if isinstance(am, int | float):
            d["active_ms_total"] += int(am)
            d["active_sessions"] += 1
        d["cmd_total"] += cmd_t_s
        d["cmd_failed"] += cmd_f_s
        d["tokens_total"] += tok_s
        d["cached_tokens"] += c_tok_s
        d["prompt_tokens"] += p_tok_s
        if p_tok_s > 0 and sess_cache_complete:
            d["cache_cached_tokens"] += c_tok_s
            d["cache_prompt_tokens"] += p_tok_s
        d["findings_count"] += len(doc["diagnostics"]["findings"])

    def _ingest_skills_and_mcp(self, doc: dict[str, Any]) -> None:
        for rc, cnt in doc["tools"]["by_reason_code"].items():
            if rc not in ("OK", "READ_DEDUP_HIT"):
                self.reason_totals[rc] += int(cnt)
        for fd in doc["diagnostics"]["findings"]:
            self.rule_totals[fd["rule_id"]] += int(fd.get("count", 1))
        for sk in doc["skills"]["exposed"]:
            srow = self.skill_stats.setdefault(
                sk["name"],
                {
                    "name": sk["name"],
                    "exposed_sessions": 0,
                    "used_sessions": 0,
                    "calls": 0,
                    "tax_tokens": 0,
                },
            )
            srow["exposed_sessions"] += 1
            srow["tax_tokens"] += int(sk.get("desc_tokens", 0) or 0)
        for sk in doc["skills"]["used"]:
            srow = self.skill_stats.setdefault(
                sk["name"],
                {
                    "name": sk["name"],
                    "exposed_sessions": 0,
                    "used_sessions": 0,
                    "calls": 0,
                    "tax_tokens": 0,
                },
            )
            srow["used_sessions"] += 1
            srow["calls"] += int(sk.get("calls", 0) or 0)
        for ms in doc["mcp"]["servers"]:
            mrow = self.mcp_stats.setdefault(
                ms["name"],
                {
                    "name": ms["name"],
                    "exposed_sessions": 0,
                    "used_sessions": 0,
                    "calls": 0,
                    "errors": 0,
                    "tax_tokens": 0,
                },
            )
            mrow["exposed_sessions"] += 1
            mrow["tax_tokens"] += int(ms.get("schema_tokens", 0) or 0) + int(
                ms.get("instructions_tokens", 0) or 0
            )
            if ms.get("calls", 0):
                mrow["used_sessions"] += 1
                mrow["calls"] += int(ms["calls"])
                mrow["errors"] += int(ms.get("errors", 0))

    def _ingest_archetype_and_version(
        self,
        doc: dict[str, Any],
        sess: dict[str, Any],
        am: Any,
        tok_s: int,
        p_tok_s: int,
        c_tok_s: int,
        sess_cache_complete: bool,
        cmd_t_s: int,
        cmd_f_s: int,
        hs_s: int | None,
    ) -> None:
        arch = str(sess.get("task_archetype") or "general")
        ver = str(sess.get("xsgent_version") or "unknown")
        sha = sess.get("harness_git_sha")
        ver_key = f"{ver}@{sha}" if sha else ver
        evl = (doc.get("outcome_and_rework") or {}).get("edit_verify_loop") or {}
        lr_ret = (doc.get("llm_reliability") or {}).get("retries") or {}
        t_edits = int(evl.get("turns_with_edits", 0) or 0)
        t_ver = int(evl.get("turns_with_edits_verified", 0) or 0)
        fp_ok = int(evl.get("first_pass_verify_ok", 0) or 0)
        beh_doc = doc.get("model_behavior") or {}
        hard_err = 0
        for b in beh_doc.values():
            if not isinstance(b, dict):
                continue
            raw_hc = b.get("hard_call_errors")
            if isinstance(raw_hc, int | float) and not isinstance(raw_hc, bool):
                hard_err += int(raw_hc)
            else:
                hard_err += int(b.get("hard_errors", 0) or 0)
        valid_calls = sum(
            int(b.get("valid_tool_calls", 0) or 0) for b in beh_doc.values() if isinstance(b, dict)
        )

        aa = self.arch_acc.setdefault(
            arch,
            {
                "sessions": 0,
                "active_ms_sum": 0,
                "active_cnt": 0,
                "tokens_sum": 0,
                "turns_edits": 0,
                "turns_verified": 0,
                "first_pass_ok": 0,
                "hard_errors": 0,
                "valid_calls": 0,
                "hs_sum": 0,
                "hs_cnt": 0,
            },
        )
        aa["sessions"] += 1
        if isinstance(am, int | float):
            aa["active_ms_sum"] += int(am)
            aa["active_cnt"] += 1
        aa["tokens_sum"] += tok_s
        aa["turns_edits"] += t_edits
        aa["turns_verified"] += t_ver
        aa["first_pass_ok"] += fp_ok
        aa["hard_errors"] += hard_err
        aa["valid_calls"] += valid_calls
        if hs_s is not None:
            aa["hs_sum"] += hs_s
            aa["hs_cnt"] += 1

        va = self.ver_acc.setdefault(
            ver_key,
            {
                "xsgent_version": ver,
                "harness_git_sha": sha,
                "sessions": 0,
                "active_ms_sum": 0,
                "active_cnt": 0,
                "tokens_sum": 0,
                "prompt_sum": 0,
                "cached_sum": 0,
                "cache_prompt_sum": 0,
                "cache_cached_sum": 0,
                "turns_edits": 0,
                "turns_verified": 0,
                "first_pass_ok": 0,
                "cmd_total": 0,
                "cmd_failed": 0,
                "retry_count": 0,
                "hs_sum": 0,
                "hs_cnt": 0,
            },
        )
        va["sessions"] += 1
        if isinstance(am, int | float):
            va["active_ms_sum"] += int(am)
            va["active_cnt"] += 1
        va["tokens_sum"] += tok_s
        va["prompt_sum"] += p_tok_s
        va["cached_sum"] += c_tok_s
        if p_tok_s > 0 and sess_cache_complete:
            va["cache_prompt_sum"] += p_tok_s
            va["cache_cached_sum"] += c_tok_s
        va["turns_edits"] += t_edits
        va["turns_verified"] += t_ver
        va["first_pass_ok"] += fp_ok
        va["cmd_total"] += cmd_t_s
        va["cmd_failed"] += cmd_f_s
        va["retry_count"] += int(lr_ret.get("total_retry_count", 0) or 0)
        if hs_s is not None:
            va["hs_sum"] += hs_s
            va["hs_cnt"] += 1

    def build_trend(self) -> list[dict[str, Any]]:
        return [
            {
                "day": day,
                "sessions": d["sessions"],
                "avg_active_ms": (
                    round(d["active_ms_total"] / d["active_sessions"])
                    if d["active_sessions"]
                    else None
                ),
                "cmd_fail_rate": (
                    round(d["cmd_failed"] / d["cmd_total"], 4) if d["cmd_total"] else None
                ),
                "cache_hit_rate": (
                    round(d["cache_cached_tokens"] / d["cache_prompt_tokens"], 4)
                    if d["cache_prompt_tokens"]
                    else None
                ),
                "tokens_total": d["tokens_total"],
                "findings_count": d["findings_count"],
            }
            for day in sorted(self.by_day)
            for d in (self.by_day[day],)
        ]

    def build_by_archetype(self) -> dict[str, dict[str, Any]]:
        return {
            arch: {
                "archetype": arch,
                "sessions": aa["sessions"],
                "avg_active_ms": (
                    round(aa["active_ms_sum"] / aa["active_cnt"]) if aa["active_cnt"] else None
                ),
                "avg_tokens": round(aa["tokens_sum"] / aa["sessions"]) if aa["sessions"] else None,
                "verify_coverage_rate": (
                    round(aa["turns_verified"] / aa["turns_edits"], 4)
                    if aa["turns_edits"]
                    else None
                ),
                "first_pass_verify_rate": (
                    round(aa["first_pass_ok"] / aa["turns_verified"], 4)
                    if aa["turns_verified"]
                    else None
                ),
                "hard_error_rate": (
                    round(aa["hard_errors"] / aa["valid_calls"], 4) if aa["valid_calls"] else None
                ),
                "health_score_avg": round(aa["hs_sum"] / aa["hs_cnt"], 1) if aa["hs_cnt"] else None,
            }
            for arch, aa in sorted(self.arch_acc.items(), key=lambda kv: -kv[1]["sessions"])
        }

    def build_by_harness_version(self) -> dict[str, dict[str, Any]]:
        return {
            vk: {
                "key": vk,
                "xsgent_version": va["xsgent_version"],
                "harness_git_sha": va["harness_git_sha"],
                "sessions": va["sessions"],
                "avg_active_ms": (
                    round(va["active_ms_sum"] / va["active_cnt"]) if va["active_cnt"] else None
                ),
                "avg_tokens": round(va["tokens_sum"] / va["sessions"]) if va["sessions"] else None,
                "cache_hit_rate": (
                    round(va["cache_cached_sum"] / va["cache_prompt_sum"], 4)
                    if va["cache_prompt_sum"]
                    else None
                ),
                "verify_coverage_rate": (
                    round(va["turns_verified"] / va["turns_edits"], 4)
                    if va["turns_edits"]
                    else None
                ),
                "first_pass_verify_rate": (
                    round(va["first_pass_ok"] / va["turns_verified"], 4)
                    if va["turns_verified"]
                    else None
                ),
                "cmd_fail_rate": (
                    round(va["cmd_failed"] / va["cmd_total"], 4) if va["cmd_total"] else None
                ),
                "retry_count": va["retry_count"],
                "health_score_avg": round(va["hs_sum"] / va["hs_cnt"], 1) if va["hs_cnt"] else None,
            }
            for vk, va in sorted(self.ver_acc.items(), key=lambda kv: -kv[1]["sessions"])
        }

    def build_overall(self, *, session_count: int, models_count: int) -> dict[str, Any]:
        return {
            "session_count": session_count,
            "full_sessions": self.full_sessions,
            "legacy_sessions": self.legacy_sessions,
            "reviewed_sessions": self.reviewed_sessions,
            "active_ms_total": self.active_ms_total,
            "avg_active_ms": (
                round(self.active_ms_total / self.active_sessions)
                if self.active_sessions
                else None
            ),
            "tokens_total": self.tokens_total,
            "prompt_tokens": self.main_prompt_total,
            "cached_tokens": self.main_cached_total,
            "cache_hit_rate": (
                round(self.cache_cached_total / self.cache_prompt_total, 4)
                if self.cache_prompt_total
                else None
            ),
            "cache_covered_sessions": self.cache_covered_sessions,
            "cache_complete": (
                (self.cache_covered_sessions == self.prompt_sessions)
                if self.prompt_sessions
                else True
            ),
            "cmd_total": self.cmd_total,
            "cmd_ok": self.cmd_ok,
            "cmd_failed": self.cmd_failed,
            "cmd_fail_rate": (
                round(self.cmd_failed / self.cmd_total, 4) if self.cmd_total else None
            ),
            "tool_total": self.tool_total,
            "tool_errors": self.tool_errors,
            "tool_error_rate": (
                round(self.tool_errors / self.tool_total, 4) if self.tool_total else None
            ),
            "findings_total": self.findings_total,
            "health_score_avg": (
                round(sum(self.health_scores) / len(self.health_scores), 1)
                if self.health_scores
                else None
            ),
            "costs_by_currency": {
                k: round(v, 6) for k, v in sorted(self.costs_by_currency.items())
            },
            "models_count": models_count,
        }

    def build_model_details_via(
        self,
        builder: Callable[
            [
                dict[str, dict[str, Any]],
                dict[str, Any],
                dict[str, set[str]],
                dict[str, dict[str, dict[str, Any]]],
                dict[str, Counter[str]],
            ],
            tuple[list[str], dict[str, dict[str, Any]]],
        ],
    ) -> tuple[list[str], dict[str, dict[str, Any]]]:
        return builder(
            self.by_model,
            self.behavior,
            self.model_sessions,
            self.model_days,
            self.model_reasons,
        )

    def sorted_skills(self) -> list[dict[str, Any]]:
        return sorted(self.skill_stats.values(), key=lambda x: (-x["calls"], -x["tax_tokens"]))

    def sorted_mcp(self) -> list[dict[str, Any]]:
        return sorted(self.mcp_stats.values(), key=lambda x: (-x["calls"], -x["tax_tokens"]))
