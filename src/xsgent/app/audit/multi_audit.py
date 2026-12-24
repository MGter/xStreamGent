"""跨会话聚合、横向切片、趋势与多会话汇总报告组装。"""

from __future__ import annotations

from collections import Counter
from typing import Any

from xsgent.app.audit.behavior import compute_behavior_metrics, merge_behavior
from xsgent.app.audit.context_roi import calibration_stats
from xsgent.app.audit.outcome import (
    aggregate_multi_task_metrics,
    aggregate_multi_waste_leaderboard,
)
from xsgent.app.audit.rsi import compute_rsi_from_audits
from xsgent.app.audit.sensors import skill_window_progress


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
) -> dict[str, Any]:
    """从已加载的单会话 ``audit`` 列表聚合跨会话报告（含 task_metrics 与 waste_leaderboard）。"""
    by_day: dict[str, dict[str, Any]] = {}
    reason_totals: Counter[str] = Counter()
    rule_totals: Counter[str] = Counter()
    skill_stats: dict[str, dict[str, Any]] = {}
    mcp_stats: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    model_reasons: dict[str, Counter[str]] = {}
    model_sessions: dict[str, set[str]] = {}
    model_days: dict[str, dict[str, dict[str, Any]]] = {}
    behavior: dict[str, Any] = {}
    arch_acc: dict[str, dict[str, Any]] = {}
    ver_acc: dict[str, dict[str, Any]] = {}
    proto_multi: dict[str, dict[str, Any]] = {}
    costs_by_currency: dict[str, float] = {}
    health_scores: list[int] = []
    cal_ratios_all: list[float] = []
    cal_by_model_all: dict[str, list[float]] = {}
    fl_fallback_reasons: Counter[str] = Counter()
    rel_fr_counts: Counter[str] = Counter()
    rel_fr_by_model: dict[str, Counter[str]] = {}

    full_sessions = legacy_sessions = reviewed_sessions = 0
    active_ms_total = active_sessions = tokens_total = 0
    main_prompt_total = main_cached_total = cmd_total = cmd_ok = cmd_failed = 0
    tool_total = tool_errors = findings_total = 0
    oc_turns_edits = oc_turns_verified = oc_first_pass_ok = oc_final_green = oc_fix_cycles = 0
    oc_gross_lines = oc_net_lines = oc_interjections = oc_rewinds = oc_escalations = 0
    oc_cancels = oc_cancels_early = oc_cancels_late = oc_thumbs_up = oc_thumbs_down = 0
    oc_has_net = False
    cx_unexpected_cold = cx_ttl_cold = cx_calls_trimmed = cx_dropped_turns = 0
    cx_shortened_tools = cx_comp_analyzed = cx_pre_files = cx_reread_files = 0
    cx_token_steps = cx_files_read = cx_files_used = 0
    ds_search = ds_empty = ds_followed = ds_mcp_call = 0
    ds_def_calls = ds_def_bypasses = ds_sym_calls = ds_raw_explore = 0
    fl_compacted = fl_recalled = fl_raw_chars = fl_comp_chars = fl_fallback = 0
    fl_unrecalled_suspects = 0
    rel_calls = rel_errors = rel_retries = rel_backoff_ms = rel_retried_calls = 0

    for doc in audits:
        sess = doc.get("session") or {}
        sid = sess["id"]
        if doc.get("data_completeness") == "full":
            full_sessions += 1
        else:
            legacy_sessions += 1
        if (doc.get("review") or {}).get("status", "unreviewed") != "unreviewed":
            reviewed_sessions += 1
        raw_hs = doc["diagnostics"].get("health_score")
        hs_s = int(raw_hs) if isinstance(raw_hs, int | float) else None
        if hs_s is not None:
            health_scores.append(hs_s)
        findings_total += len(doc["diagnostics"]["findings"])

        am = doc["timing"].get("active_ms")
        if isinstance(am, int | float):
            active_ms_total += int(am)
            active_sessions += 1
        tok_s = int(doc["tokens_and_cost"]["combined"]["total_tokens"])
        p_tok_s = int(doc["tokens_and_cost"]["main"]["prompt_tokens"])
        c_tok_s = int(doc["tokens_and_cost"]["main"]["cached_tokens"])
        cmd_t_s = int(doc["commands"]["total"])
        cmd_f_s = int(doc["commands"]["failed"]) + int(doc["commands"]["timeout"])
        tokens_total += tok_s
        main_cached_total += c_tok_s
        main_prompt_total += p_tok_s
        cmd_total += cmd_t_s
        cmd_ok += int(doc["commands"]["ok"])
        cmd_failed += cmd_f_s
        tool_total += int(doc["tools"]["total"])
        tool_errors += int(doc["tools"]["errors"])

        merge_behavior(behavior, doc["model_behavior"])
        day = str(sess.get("created_at") or "")[:10] or "unknown"
        for name, metrics in doc["tokens_and_cost"]["by_model"].items():
            group = by_model.setdefault(name, {"price": metrics["price"], "cost": None})
            model_sessions.setdefault(name, set()).add(sid)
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
                costs_by_currency[cur] = costs_by_currency.get(cur, 0.0) + float(
                    metrics["cost"].get("total_cost", 0.0)
                )
            mday = model_days.setdefault(name, {}).setdefault(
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
                model_reasons.setdefault(str(mname), Counter())[str(rc)] += 1
        for mname in doc["model_behavior"]:
            model_sessions.setdefault(mname, set()).add(sid)

        d = by_day.setdefault(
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
        d["findings_count"] += len(doc["diagnostics"]["findings"])

        for rc, cnt in doc["tools"]["by_reason_code"].items():
            if rc not in ("OK", "READ_DEDUP_HIT"):
                reason_totals[rc] += int(cnt)
        for fd in doc["diagnostics"]["findings"]:
            rule_totals[fd["rule_id"]] += int(fd.get("count", 1))
        for sk in doc["skills"]["exposed"]:
            srow = skill_stats.setdefault(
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
            srow = skill_stats.setdefault(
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
            mrow = mcp_stats.setdefault(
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

        arch = str(sess.get("task_archetype") or "general")
        ver = str(sess.get("xsgent_version") or "unknown")
        sha = sess.get("harness_git_sha")
        ver_key = f"{ver}@{sha}" if sha else ver
        oc = doc.get("outcome_and_rework") or {}
        evl = oc.get("edit_verify_loop") or {}
        churn = oc.get("edit_churn") or {}
        fr = oc.get("user_friction") or {}
        lr = doc.get("llm_reliability") or {}
        lr_ret = lr.get("retries") or {}
        lr_fr = lr.get("finish_reasons") or {}
        t_edits = int(evl.get("turns_with_edits", 0) or 0)
        t_ver = int(evl.get("turns_with_edits_verified", 0) or 0)
        fp_ok = int(evl.get("first_pass_verify_ok", 0) or 0)
        fg_ok = int(evl.get("final_verify_green_turns", 0) or 0)
        beh_doc = doc.get("model_behavior") or {}
        hard_err = sum(
            int(b.get("hard_errors", 0) or 0) for b in beh_doc.values() if isinstance(b, dict)
        )
        valid_calls = sum(
            int(b.get("valid_tool_calls", 0) or 0) for b in beh_doc.values() if isinstance(b, dict)
        )

        aa = arch_acc.setdefault(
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

        va = ver_acc.setdefault(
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
        va["turns_edits"] += t_edits
        va["turns_verified"] += t_ver
        va["first_pass_ok"] += fp_ok
        va["cmd_total"] += cmd_t_s
        va["cmd_failed"] += cmd_f_s
        va["retry_count"] += int(lr_ret.get("total_retry_count", 0) or 0)
        if hs_s is not None:
            va["hs_sum"] += hs_s
            va["hs_cnt"] += 1

        oc_turns_edits += t_edits
        oc_turns_verified += t_ver
        oc_first_pass_ok += fp_ok
        oc_final_green += fg_ok
        oc_fix_cycles += int(evl.get("fix_cycles", 0) or 0)
        oc_gross_lines += int(churn.get("gross_lines_changed", 0) or 0)
        if churn.get("net_lines_changed") is not None:
            oc_has_net = True
            oc_net_lines += int(churn["net_lines_changed"])
        oc_interjections += int(fr.get("interjections", 0) or 0)
        oc_rewinds += int(fr.get("rewinds", 0) or 0)
        oc_escalations += int(fr.get("model_escalations", 0) or 0)
        oc_cancels += int(fr.get("cancellations_total", 0) or 0)
        oc_cancels_early += int(fr.get("cancellations_early", 0) or 0)
        oc_cancels_late += int(fr.get("cancellations_late", 0) or 0)
        oc_thumbs_up += int(fr.get("thumbs_up", 0) or 0)
        oc_thumbs_down += int(fr.get("thumbs_down", 0) or 0)

        ctx_d = doc.get("context_and_cache") or {}
        cx_unexpected_cold += int(ctx_d.get("unexpected_cold_starts_count", 0) or 0)
        cx_ttl_cold += int(ctx_d.get("ttl_cold_starts_count", 0) or 0)
        ct_d = ctx_d.get("context_trimmed") or {}
        cx_calls_trimmed += int(ct_d.get("calls_trimmed", 0) or 0)
        cx_dropped_turns += int(ct_d.get("dropped_turns_total", 0) or 0)
        cx_shortened_tools += int(ct_d.get("shortened_tools_total", 0) or 0)
        pcr = ctx_d.get("post_compaction_reread") or {}
        cx_comp_analyzed += int(pcr.get("compactions_analyzed", 0) or 0)
        cx_pre_files += int(pcr.get("pre_files", 0) or 0)
        cx_reread_files += int(pcr.get("reread_files", 0) or 0)
        cx_token_steps += int((ctx_d.get("residency_cost") or {}).get("total_token_steps", 0) or 0)
        re_d = ctx_d.get("read_efficiency") or {}
        cx_files_read += int(re_d.get("files_read", 0) or 0)
        cx_files_used += int(re_d.get("files_used", 0) or 0)

        df = (doc.get("tools") or {}).get("discovery_funnel") or {}
        ds_search += int(df.get("search_calls", 0) or 0)
        ds_empty += int(df.get("empty_searches", 0) or 0)
        ds_followed += int(df.get("searches_followed_by_call", 0) or 0)
        ds_mcp_call += int(df.get("mcp_call_invocations", 0) or 0)
        ds_def_calls += int(df.get("deferred_builtin_calls", 0) or 0)
        ds_def_bypasses += int(df.get("deferred_builtin_bypasses", 0) or 0)
        sn = (doc.get("tools") or {}).get("symbol_nav") or {}
        ds_sym_calls += int(sn.get("symbol_calls", 0) or 0)
        ds_raw_explore += int(sn.get("raw_explore_calls", 0) or 0)

        cs = (doc.get("commands") or {}).get("compaction_stats") or {}
        fl_compacted += int(cs.get("compacted_count", 0) or 0)
        fl_recalled += int(cs.get("recalled_count", 0) or 0)
        fl_raw_chars += int(cs.get("raw_chars_total", 0) or 0)
        fl_comp_chars += int(cs.get("compacted_chars_total", 0) or 0)
        fl_fallback += int(cs.get("fallback_count", 0) or 0)
        for rk, rv in (cs.get("by_fallback_reason") or {}).items():
            fl_fallback_reasons[str(rk)] += int(rv)
        fl_unrecalled_suspects += int(cs.get("unrecalled_retry_suspects", 0) or 0)

        rel_retries += int(lr_ret.get("total_retry_count", 0) or 0)
        rel_backoff_ms += int(lr_ret.get("total_retry_backoff_ms", 0) or 0)
        rel_retried_calls += int(lr_ret.get("retried_calls", 0) or 0)
        for fk, fv in (lr_fr.get("counts") or {}).items():
            rel_fr_counts[str(fk)] += int(fv)
        for fm, fdict in (lr_fr.get("by_model") or {}).items():
            if isinstance(fdict, dict):
                mc = rel_fr_by_model.setdefault(str(fm), Counter())
                for fk, fv in fdict.items():
                    mc[str(fk)] += int(fv)

        for req in doc.get("requests") or ():
            if not isinstance(req, dict):
                continue
            rel_calls += 1
            if req.get("status") == "error":
                rel_errors += 1
            proto = str(req.get("protocol") or "unknown")
            pm = proto_multi.setdefault(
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
                    cal_ratios_all.append(ratio)
                    cal_by_model_all.setdefault(str(req.get("model") or "unknown"), []).append(
                        ratio
                    )

    model_names, model_details = build_model_details(
        by_model, behavior, model_sessions, model_days, model_reasons
    )
    skill_progress = skill_window_progress([doc["skills"] for doc in audits])
    findings = skill_progress["findings"]
    for fd in findings:
        rule_totals[fd["rule_id"]] += fd["count"]

    rsi_report = compute_rsi_from_audits(
        audits,
        since_days=since_days,
        cwd=cwd_key,
        include_benign_cmds=include_benign_cmds,
    )
    trend = [
        {
            "day": day,
            "sessions": d["sessions"],
            "avg_active_ms": (
                round(d["active_ms_total"] / d["active_sessions"]) if d["active_sessions"] else None
            ),
            "cmd_fail_rate": round(d["cmd_failed"] / d["cmd_total"], 4) if d["cmd_total"] else 0.0,
            "cache_hit_rate": (
                round(d["cached_tokens"] / d["prompt_tokens"], 4) if d["prompt_tokens"] else None
            ),
            "tokens_total": d["tokens_total"],
            "findings_count": d["findings_count"],
        }
        for day in sorted(by_day)
        for d in (by_day[day],)
    ]
    by_archetype = {
        arch: {
            "archetype": arch,
            "sessions": aa["sessions"],
            "avg_active_ms": (
                round(aa["active_ms_sum"] / aa["active_cnt"]) if aa["active_cnt"] else None
            ),
            "avg_tokens": round(aa["tokens_sum"] / aa["sessions"]) if aa["sessions"] else None,
            "verify_coverage_rate": (
                round(aa["turns_verified"] / aa["turns_edits"], 4) if aa["turns_edits"] else None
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
        for arch, aa in sorted(arch_acc.items(), key=lambda kv: -kv[1]["sessions"])
    }
    by_harness_version = {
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
                round(va["cached_sum"] / va["prompt_sum"], 4) if va["prompt_sum"] else None
            ),
            "verify_coverage_rate": (
                round(va["turns_verified"] / va["turns_edits"], 4) if va["turns_edits"] else None
            ),
            "first_pass_verify_rate": (
                round(va["first_pass_ok"] / va["turns_verified"], 4)
                if va["turns_verified"]
                else None
            ),
            "cmd_fail_rate": (
                round(va["cmd_failed"] / va["cmd_total"], 4) if va["cmd_total"] else 0.0
            ),
            "retry_count": va["retry_count"],
            "health_score_avg": round(va["hs_sum"] / va["hs_cnt"], 1) if va["hs_cnt"] else None,
        }
        for vk, va in sorted(ver_acc.items(), key=lambda kv: -kv[1]["sessions"])
    }
    fl_saved = max(0, fl_raw_chars - fl_comp_chars)
    cx_wasted = max(0, cx_files_read - cx_files_used)

    return {
        "schema_version": "1.2",
        "scope": {
            "since_days": since_days,
            "cwd": cwd_key,
            "archetype": archetype,
            "session_count": len(audits),
        },
        "overall": {
            "session_count": len(audits),
            "full_sessions": full_sessions,
            "legacy_sessions": legacy_sessions,
            "reviewed_sessions": reviewed_sessions,
            "active_ms_total": active_ms_total,
            "avg_active_ms": round(active_ms_total / active_sessions) if active_sessions else None,
            "tokens_total": tokens_total,
            "prompt_tokens": main_prompt_total,
            "cached_tokens": main_cached_total,
            "cache_hit_rate": (
                round(main_cached_total / main_prompt_total, 4) if main_prompt_total else None
            ),
            "cmd_total": cmd_total,
            "cmd_ok": cmd_ok,
            "cmd_failed": cmd_failed,
            "cmd_fail_rate": round(cmd_failed / cmd_total, 4) if cmd_total else 0.0,
            "tool_total": tool_total,
            "tool_errors": tool_errors,
            "tool_error_rate": round(tool_errors / tool_total, 4) if tool_total else 0.0,
            "findings_total": findings_total,
            "health_score_avg": (
                round(sum(health_scores) / len(health_scores), 1) if health_scores else None
            ),
            "costs_by_currency": {k: round(v, 6) for k, v in sorted(costs_by_currency.items())},
            "models_count": len(model_names),
        },
        "by_archetype": by_archetype,
        "by_harness_version": by_harness_version,
        "by_protocol": summarize_protocol_buckets(proto_multi),
        "outcome_summary": {
            "turns_with_edits": oc_turns_edits,
            "turns_with_edits_verified": oc_turns_verified,
            "verify_coverage_rate": (
                round(oc_turns_verified / oc_turns_edits, 4) if oc_turns_edits else None
            ),
            "first_pass_verify_ok": oc_first_pass_ok,
            "first_pass_verify_rate": (
                round(oc_first_pass_ok / oc_turns_verified, 4) if oc_turns_verified else None
            ),
            "final_verify_green_turns": oc_final_green,
            "final_verify_green_rate": (
                round(oc_final_green / oc_turns_verified, 4) if oc_turns_verified else None
            ),
            "fix_cycles": oc_fix_cycles,
            "gross_lines_changed": oc_gross_lines,
            "net_lines_changed": oc_net_lines if oc_has_net else None,
            "churn_ratio": (
                round(oc_gross_lines / oc_net_lines, 2)
                if oc_has_net and oc_net_lines > 0
                else None
            ),
            "interjections": oc_interjections,
            "rewinds": oc_rewinds,
            "model_escalations": oc_escalations,
            "cancellations_total": oc_cancels,
            "cancellations_early": oc_cancels_early,
            "cancellations_late": oc_cancels_late,
            "thumbs_up": oc_thumbs_up,
            "thumbs_down": oc_thumbs_down,
        },
        "context_roi_summary": {
            "unexpected_cold_starts": cx_unexpected_cold,
            "ttl_cold_starts": cx_ttl_cold,
            "calls_trimmed": cx_calls_trimmed,
            "dropped_turns_total": cx_dropped_turns,
            "shortened_tools_total": cx_shortened_tools,
            "compactions_analyzed": cx_comp_analyzed,
            "pre_files": cx_pre_files,
            "reread_files": cx_reread_files,
            "post_compaction_reread_rate": (
                round(cx_reread_files / cx_pre_files, 4) if cx_pre_files else None
            ),
            "total_token_steps": cx_token_steps,
            "files_read": cx_files_read,
            "files_used": cx_files_used,
            "wasted_read_rate": round(cx_wasted / cx_files_read, 4) if cx_files_read else None,
        },
        "discovery_summary": {
            "search_calls": ds_search,
            "empty_searches": ds_empty,
            "empty_search_rate": round(ds_empty / ds_search, 4) if ds_search else None,
            "searches_followed_by_call": ds_followed,
            "search_to_call_rate": round(ds_followed / ds_search, 4) if ds_search else None,
            "mcp_call_invocations": ds_mcp_call,
            "deferred_builtin_calls": ds_def_calls,
            "deferred_builtin_bypasses": ds_def_bypasses,
            "symbol_calls": ds_sym_calls,
            "raw_explore_calls": ds_raw_explore,
            "symbol_adoption_rate": (
                round(ds_sym_calls / (ds_sym_calls + ds_raw_explore), 4)
                if (ds_sym_calls + ds_raw_explore) > 0
                else None
            ),
        },
        "filter_roi_summary": {
            "compacted_count": fl_compacted,
            "recalled_count": fl_recalled,
            "spill_recall_rate": round(fl_recalled / fl_compacted, 4) if fl_compacted else 0.0,
            "raw_chars_total": fl_raw_chars,
            "compacted_chars_total": fl_comp_chars,
            "saved_chars_total": fl_saved,
            "est_saved_tokens": fl_saved // 3,
            "compression_ratio": (
                round(fl_comp_chars / fl_raw_chars, 4) if fl_raw_chars > 0 else None
            ),
            "fallback_count": fl_fallback,
            "by_fallback_reason": dict(fl_fallback_reasons),
            "unrecalled_retry_suspects": fl_unrecalled_suspects,
        },
        "estimator_calibration": {
            **calibration_stats(cal_ratios_all),
            "by_model": {m: calibration_stats(rs) for m, rs in sorted(cal_by_model_all.items())},
        },
        "llm_reliability_summary": {
            "total_calls": rel_calls,
            "total_errors": rel_errors,
            "total_retry_count": rel_retries,
            "total_retry_backoff_ms": rel_backoff_ms,
            "retried_calls": rel_retried_calls,
            "finish_reasons": {
                "counts": dict(rel_fr_counts),
                "length_truncations": int(rel_fr_counts.get("length", 0)),
                "by_model": {m: dict(c) for m, c in sorted(rel_fr_by_model.items())},
            },
        },
        "skill_window": {
            "valid_sessions": skill_progress["valid_sessions"],
            "available_sessions": skill_progress["available_sessions"],
            "required_sessions": skill_progress["required_sessions"],
        },
        "trend": trend,
        "model_behavior": behavior,
        "by_model": by_model,
        "model_details": model_details,
        "top_reason_codes": dict(reason_totals.most_common(20)),
        "cross_session_findings": findings,
        "top_rules": dict(rule_totals.most_common(20)),
        "failure_registry": rsi_report["failure_registry"],
        "rsi_summary": {
            "suppressed_commands": rsi_report["suppressed_commands"],
            "suppressed_timeout_dups": rsi_report["suppressed_timeout_dups"],
            "total_items": len(rsi_report["failure_registry"]),
            "lifecycle_metrics": rsi_report["rsi_lifecycle_metrics"],
        },
        "task_metrics": aggregate_multi_task_metrics(audits),
        "waste_leaderboard": aggregate_multi_waste_leaderboard(audits),
        "skills": sorted(skill_stats.values(), key=lambda x: (-x["calls"], -x["tax_tokens"])),
        "mcp": sorted(mcp_stats.values(), key=lambda x: (-x["calls"], -x["tax_tokens"])),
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
