"""CLI / TUI 字符图表格式化（设计 0010 §7.3）。"""

from __future__ import annotations

from typing import Any

from xsgent.app.audit.behavior import behavior_lines
from xsgent.status import format_elapsed

_BAR_GLYPHS = ("█", "▓", "▒", "░")
_SPARKS = "▁▂▃▄▅▆▇█"


def _ms(value: int | float | None) -> str:
    if value is None:
        return "未记录"
    return format_elapsed(float(value) / 1000.0, precise=True)


def _pct(value: int | float | None, digits: int = 0) -> str:
    if not isinstance(value, int | float):
        return "—"
    return f"{float(value) * 100:.{digits}f}%"


def _ratio_x(value: int | float | None) -> str:
    if not isinstance(value, int | float):
        return "—"
    return f"{float(value):.2f}×"


def _version_label(version: Any, sha: Any) -> str:
    parts: list[str] = []
    if version and str(version) != "unknown":
        parts.append(str(version))
    if sha:
        parts.append(f"@{sha}")
    return "".join(parts)


def _outcome_text_lines(audit: dict[str, Any]) -> list[str]:
    oc = audit.get("outcome_and_rework") or {}
    evl = oc.get("edit_verify_loop") or {}
    churn = oc.get("edit_churn") or {}
    fr = oc.get("user_friction") or {}
    has_evl = bool(
        evl.get("turns_with_edits") or evl.get("verify_runs") or evl.get("syntax_errors_caught")
    )
    has_churn = bool(churn.get("total_edits") or churn.get("gross_lines_changed"))
    has_fr = bool(
        fr.get("interjections")
        or fr.get("rewinds")
        or fr.get("model_escalations")
        or fr.get("cancellations_total")
        or fr.get("thumbs_up")
        or fr.get("thumbs_down")
    )
    if not (has_evl or has_churn or has_fr):
        return []
    out = ["", "结果质量与返工："]
    if has_evl:
        out.append(
            f"  Edit→Verify：编辑回合 {evl.get('turns_with_edits', 0)} · "
            f"已验证 {evl.get('turns_with_edits_verified', 0)}"
            f"（覆盖 {_pct(evl.get('verify_coverage_rate'))}）· "
            f"首过 {_pct(evl.get('first_pass_verify_rate'))} · "
            f"终绿 {_pct(evl.get('final_verify_green_rate'))}"
        )
        extra: list[str] = []
        if evl.get("fix_cycles"):
            extra.append(f"修错循环 {evl['fix_cycles']} 次（{evl.get('fix_cycle_steps', 0)} 步）")
        if evl.get("syntax_errors_caught"):
            avg_fix = evl.get("syntax_fix_steps_avg")
            avg_txt = f"{avg_fix:.1f} 步" if isinstance(avg_fix, int | float) else "—"
            extra.append(f"语法错误拦截 {evl['syntax_errors_caught']} 次（均修 {avg_txt}）")
        if extra:
            out.append("  " + " · ".join(extra))
    if has_churn:
        net = churn.get("net_lines_changed")
        net_txt = f"{net}" if net is not None else "—"
        out.append(
            f"  Edit Churn：{churn.get('edited_files_count', 0)} 文件 / "
            f"{churn.get('total_edits', 0)} 次编辑"
            f"（单文件峰值 {churn.get('max_edits_single_file', 0)}）· "
            f"毛改 {churn.get('gross_lines_changed', 0)} 行 / 净改 {net_txt} 行 · "
            f"返工比 {_ratio_x(churn.get('churn_ratio'))}"
        )
        repeats = churn.get("repeat_edited_files") or []
        if repeats:
            rep_txt = ", ".join(f"{r['path']}×{r['edits']}" for r in repeats[:5])
            out.append(f"  高频反复编辑：{rep_txt}")
    if has_fr:
        out.append(
            f"  用户摩擦：插话 {fr.get('interjections', 0)} · "
            f"回退 {fr.get('rewinds', 0)}（{_pct(fr.get('rewind_rate'))}）· "
            f"换模型救场 {fr.get('model_escalations', 0)} · "
            f"取消 {fr.get('cancellations_total', 0)}"
            f"（早 {fr.get('cancellations_early', 0)} / 晚 {fr.get('cancellations_late', 0)}）· "
            f"评价 👍{fr.get('thumbs_up', 0)}/👎{fr.get('thumbs_down', 0)}"
        )
    return out


def _context_roi_text_lines(audit: dict[str, Any]) -> list[str]:
    ctx = audit.get("context_and_cache") or {}
    pcr = ctx.get("post_compaction_reread") or {}
    res = ctx.get("residency_cost") or {}
    re_d = ctx.get("read_efficiency") or {}
    ct = ctx.get("context_trimmed") or {}
    cal = ctx.get("token_estimator_calibration") or {}
    ttl_n = int(ctx.get("ttl_cold_starts_count", 0) or 0)
    unexp_n = int(ctx.get("unexpected_cold_starts_count", 0) or 0)

    has_any = any(
        [
            pcr.get("compactions_analyzed"),
            pcr.get("reread_files"),
            res.get("total_token_steps"),
            re_d.get("files_read"),
            ct.get("calls_trimmed"),
            cal.get("samples"),
            ttl_n,
            unexp_n,
        ]
    )
    if not has_any:
        return []
    out = ["", "上下文 ROI 与估算校准："]
    if ttl_n or unexp_n:
        out.append(f"  同模型冷启动：异常失效 {unexp_n} 次 · TTL 自然过期 {ttl_n} 次")
    if pcr.get("compactions_analyzed") or pcr.get("reread_files"):
        samples = ", ".join((pcr.get("sample_files") or [])[:5])
        s_tail = f"（例：{samples}）" if samples else ""
        out.append(
            f"  压缩后重读：分析 {pcr.get('compactions_analyzed', 0)} 次压缩 · "
            f"重读 {pcr.get('reread_files', 0)}/{pcr.get('pre_files', 0)}"
            f"（{_pct(pcr.get('reread_rate'))}）{s_tail}"
        )
    if re_d.get("files_read"):
        out.append(
            f"  读取消费效率：已读 {re_d.get('files_read', 0)} · "
            f"已用 {re_d.get('files_used', 0)} · "
            f"未消费 {re_d.get('wasted_read_files', 0)}（{_pct(re_d.get('wasted_read_rate'))}）"
        )
    if ct.get("calls_trimmed"):
        out.append(
            f"  静默裁剪：{ct.get('calls_trimmed', 0)} 次调用 · "
            f"丢弃回合 {ct.get('dropped_turns_total', 0)} · "
            f"缩短工具 {ct.get('shortened_tools_total', 0)} · "
            f"丢弃消息 {ct.get('dropped_messages_total', 0)}"
        )
    if cal.get("samples"):
        bias = cal.get("mean_bias_pct")
        bias_txt = f"{bias:+.1f}%" if isinstance(bias, int | float) else "—"
        out.append(
            f"  Token 估算校准：{cal['samples']} 样本 · "
            f"P50 {_ratio_x(cal.get('ratio_p50'))} · "
            f"P95 {_ratio_x(cal.get('ratio_p95'))} · 均偏 {bias_txt}"
        )
    if res.get("total_token_steps"):
        out.append(f"  驻留成本（Token-Steps）：总计 {int(res['total_token_steps']):,}")
        for row in (res.get("by_tool") or [])[:5]:
            out.append(
                f"    {row['tool']:<20} {int(row['token_steps']):>10,} tok·step"
                f"（{row['calls']} 次，均驻留 {row['avg_surviving_steps']:.1f} 步）"
            )
    return out


def _discovery_filter_text_lines(audit: dict[str, Any]) -> list[str]:
    tools = audit.get("tools") or {}
    df = tools.get("discovery_funnel") or {}
    sn = tools.get("symbol_nav") or {}
    cs = (audit.get("commands") or {}).get("compaction_stats") or {}
    has_df = any(
        df.get(k)
        for k in (
            "search_calls",
            "mcp_call_invocations",
            "deferred_builtin_calls",
            "deferred_builtin_bypasses",
        )
    )
    has_cs = any(
        cs.get(k) for k in ("raw_chars_total", "fallback_count", "unrecalled_retry_suspects")
    )
    has_sn = bool(sn.get("symbol_calls") or sn.get("raw_explore_calls"))
    if not (has_df or has_cs or has_sn):
        return []
    out = ["", "工具发现、输出过滤与符号导航："]
    if has_df:
        out.append(
            f"  发现漏斗：搜索 {df.get('search_calls', 0)}（空搜 {df.get('empty_searches', 0)}，"
            f"{_pct(df.get('empty_search_rate'))}）· "
            f"转化调用 {df.get('searches_followed_by_call', 0)}"
            f"（{_pct(df.get('search_to_call_rate'))}）· "
            f"mcp_call {df.get('mcp_call_invocations', 0)} · "
            f"延迟内置调用 {df.get('deferred_builtin_calls', 0)} · "
            f"绕走 Shell {df.get('deferred_builtin_bypasses', 0)}"
        )
    if has_cs:
        fb_reasons = cs.get("by_fallback_reason") or {}
        fb_txt = ", ".join(f"{k}:{v}" for k, v in fb_reasons.items())
        fb_tail = f"（{fb_txt}）" if fb_txt else ""
        out.append(
            f"  输出过滤 ROI：原始 {int(cs.get('raw_chars_total', 0)):,} 字 → "
            f"精简 {int(cs.get('compacted_chars_total', 0)):,} 字 · "
            f"净省 {int(cs.get('est_saved_tokens', 0)):,} tok"
            f"（压缩比 {_pct(cs.get('compression_ratio'))}）· "
            f"回退 {cs.get('fallback_count', 0)}{fb_tail} · "
            f"漏报嫌疑 {cs.get('unrecalled_retry_suspects', 0)}"
        )
    if has_sn:
        out.append(
            f"  符号导航：符号工具 {sn.get('symbol_calls', 0)} 次 · "
            f"原始探索 {sn.get('raw_explore_calls', 0)} 次 · "
            f"采纳率 {_pct(sn.get('symbol_adoption_rate'))}"
        )
    return out


def _llm_reliability_text_lines(audit: dict[str, Any]) -> list[str]:
    lr = audit.get("llm_reliability") or {}
    fr = lr.get("finish_reasons") or {}
    rt = lr.get("retries") or {}
    bp = lr.get("by_protocol") or {}
    counts = fr.get("counts") or {}
    if not (rt.get("total_retry_count") or counts or bp):
        return []
    out = ["", "LLM 可靠性："]
    if rt.get("total_retry_count") or rt.get("retried_calls"):
        out.append(
            f"  重试：总计 {rt.get('total_retry_count', 0)} 次"
            f"（涉及 {rt.get('retried_calls', 0)} 次调用）· "
            f"退避耗时 {_ms(rt.get('total_retry_backoff_ms', 0))}"
        )
    if counts:
        dist = " · ".join(f"{k}:{v}" for k, v in sorted(counts.items(), key=lambda kv: -kv[1]))
        trunc = int(fr.get("length_truncations", 0) or 0)
        out.append(f"  finish_reason：{dist}（length 截断 {trunc}）")
    if bp:
        for proto, row in bp.items():
            out.append(
                f"  协议 {proto:<18} {row.get('calls', 0):>3}次 · 错 {row.get('errors', 0)} · "
                f"重试 {row.get('retries', 0)} ({_ms(row.get('retry_backoff_ms', 0))}) · "
                f"均TTFT {_ms(row.get('avg_ttft_ms'))} · 均耗 {_ms(row.get('avg_duration_ms'))} · "
                f"缓存 {_pct(row.get('cache_hit_rate'))}"
            )
    return out


def _collab_text_lines(audit: dict[str, Any]) -> list[str]:
    subs = audit.get("subagents") or {}
    dup = subs.get("duplicate_exploration") or {}
    wt = subs.get("worktree_outcomes") or {}
    sw = subs.get("swarm") or {}
    has_dup = bool(dup.get("parent_reread_files") or dup.get("sibling_overlap_files"))
    has_wt = bool(wt.get("used"))
    has_sw_v2 = any(
        sw.get(k) is not None
        for k in (
            "queue_wait_ms_avg",
            "tasks_rejected_once",
            "tasks_reapproved",
            "worker_idle_ratio",
            "avg_attempts_per_task",
        )
    )
    if not (has_dup or has_wt or has_sw_v2):
        return []
    out = ["", "协作与 Worktree："]
    if has_dup:
        out.append(
            f"  重复探索：父重读子文件 {dup.get('parent_reread_files', 0)}"
            f"（{_pct(dup.get('parent_reread_rate'))}）· "
            f"兄弟重叠 {dup.get('sibling_overlap_files', 0)}"
            f"（{_pct(dup.get('sibling_overlap_rate'))}）"
        )
    if has_wt:
        out.append(
            f"  Worktree 结局（共 {wt.get('used', 0)}）："
            f"merged {wt.get('merged', 0)} · "
            f"empty_discarded {wt.get('empty_discarded', 0)} · "
            f"conflict {wt.get('conflict', 0)} · "
            f"abandoned {wt.get('abandoned', 0)} · "
            f"越界文件 {wt.get('out_of_scope_count', 0)}"
        )
    if has_sw_v2:
        out.append(
            f"  蜂群调度：均排队 {_ms(sw.get('queue_wait_ms_avg'))} · "
            f"被打回任务 {sw.get('tasks_rejected_once', 0)} / "
            f"再通过 {sw.get('tasks_reapproved', 0)}"
            f"（{_pct(sw.get('reapproval_rate'))}）· "
            f"空闲率 {_pct(sw.get('worker_idle_ratio'))} · "
            f"均尝试 {sw.get('avg_attempts_per_task', '—')}"
        )
    return out


def _stacked_bar(parts: list[tuple[str, int]], width: int = 32) -> str:
    total = sum(max(0, v) for _, v in parts)
    if total <= 0:
        return "·" * width
    chars: list[str] = []
    used = 0
    for idx, (_, val) in enumerate(parts):
        if val <= 0:
            continue
        span = round(val / total * width)
        if span == 0 and used < width:
            span = 1
        glyph = _BAR_GLYPHS[idx % len(_BAR_GLYPHS)]
        take = min(span, width - used)
        chars.append(glyph * take)
        used += take
    if used < width:
        chars.append("·" * (width - used))
    return "".join(chars)


def _sparkline(values: list[float]) -> str:
    if not values:
        return ""
    lo, hi = min(values), max(values)
    span = hi - lo
    if span <= 0:
        return _SPARKS[3] * len(values)
    return "".join(
        _SPARKS[min(len(_SPARKS) - 1, int((v - lo) / span * (len(_SPARKS) - 1)))] for v in values
    )


def format_audit_text(audit: dict[str, Any], *, full: bool = False) -> str:
    """将单会话 ``audit`` 字典渲染成紧凑、带 Unicode 图表的终端报告。"""
    sess = audit["session"]
    timing = audit["timing"]
    tc = audit["tokens_and_cost"]
    cmds = audit["commands"]
    tools = audit["tools"]
    subs = audit["subagents"]
    skills = audit["skills"]
    mcp = audit["mcp"]
    ctx = audit["context_and_cache"]
    diag = audit["diagnostics"]

    title = sess.get("title") or sess["id"]
    meta_parts = [
        f"数据完整度：{audit['data_completeness']}",
        f"健康分：{diag['health_score']}/100"
        if diag.get("health_score") is not None
        else "健康分：—",
        f"审核状态：{audit['review']['status']}",
    ]
    if sess.get("task_archetype"):
        meta_parts.append(f"任务类型：{sess['task_archetype']}")
    ver_label = _version_label(sess.get("xsgent_version"), sess.get("harness_git_sha"))
    if ver_label:
        meta_parts.append(f"版本：{ver_label}")
    lines = [
        f"会话审计：{title} [{sess['id']}]",
        "  " + " · ".join(meta_parts),
        "",
    ]

    # 时间分布
    lines.append(
        f"整体时间分布（主动 {_ms(timing['active_ms'])} · "
        f"审批等待 {_ms(timing['approval_wait_ms'])} · "
        f"会话跨度 {_ms(timing['session_span_ms'])}）"
    )
    br = timing.get("exclusive_breakdown_ms") or {}
    if br and (timing.get("active_ms") or 0) > 0:
        llm_ms = (
            br.get("llm_ttft", 0)
            + br.get("llm_reasoning", 0)
            + br.get("llm_generation", 0)
            + br.get("llm_retry", 0)
        )
        tool_ms = sum(v for k, v in br.items() if k.startswith("tool_"))
        harn_ms = sum(v for k, v in br.items() if k.startswith("harness_"))
        other_ms = br.get("overhead", 0)
        denom = max(1, llm_ms + tool_ms + harn_ms + other_ms)
        lines.append(
            "  ["
            + _stacked_bar(
                [("LLM", llm_ms), ("工具", tool_ms), ("Harness", harn_ms), ("其他", other_ms)]
            )
            + "]"
        )
        lines.append(
            f"  █ LLM {llm_ms / denom:5.1%} ({_ms(llm_ms)}: "
            f"首字 {_ms(br.get('llm_ttft', 0))} / 思考 {_ms(br.get('llm_reasoning', 0))} / "
            f"生成 {_ms(br.get('llm_generation', 0))})"
        )
        lines.append(
            f"  ▓ 工具 {tool_ms / denom:5.1%} ({_ms(tool_ms)} 墙钟 / "
            f"{_ms(timing['cumulative_ms']['tool'])} 累计, "
            f"并发 {timing['speedup']['tool_parallel']:.2f}×)"
        )
        lines.append(
            f"  ▒ Harness {harn_ms / denom:5.1%} ({_ms(harn_ms)}: "
            f"压缩 {_ms(br.get('harness_compaction', 0))} / "
            f"验收 {_ms(br.get('harness_goal_eval', 0))} / "
            f"钩子 {_ms(br.get('harness_hooks', 0))})"
        )
    else:
        lines.append("  （旧会话未持久化主动耗时明细）")

    # Token 与缓存
    combined = tc["combined"]
    hit = ctx.get("cache_hit_rate")
    hit_text = f"{hit:.0%}" if isinstance(hit, int | float) else "—"
    lines.append("")
    lines.append(
        f"用量与缓存：合计 {combined['total_tokens']:,} tokens "
        f"(主 {tc['main']['total_tokens']:,} / 子 {tc['subagents']['total_tokens']:,}) · "
        f"缓存命中 {hit_text} · 前缀变动 {len(ctx['prefix_breaks'])} 次 · "
        f"压缩 {len(ctx['compactions'])} 次"
    )
    for name, row in tc.get("by_model", {}).items():
        cost = row.get("cost")
        amount = f"{cost['currency']} {cost['total_cost']:.6f}" if cost else "—"
        lines.append(
            f"  {name} · {row['calls']} 次 · 失败 {row.get('errors', 0)} · "
            f"工具调用 {row.get('tool_calls', 0)} · {row['total_tokens']:,} tok · {amount}"
        )
    lines.extend(behavior_lines(audit.get("model_behavior", {})))
    if tc.get("cost"):
        c = tc["cost"]
        lines.append(f"  估算费用：{c['currency']} {c['total_cost']:.6f}")

    # 命令执行
    lines.append("")
    lines.append(
        f"命令执行（共 {cmds['total']} 次 · ✓{cmds['ok']} · ✗{cmds['failed']} · "
        f"⏱{cmds['timeout']} · 拒{cmds['denied']} · 拦{cmds['blocked']}）"
    )
    for row in cmds["by_prefix"][: (20 if full else 8)]:
        p50 = _ms(row["p50_ms"]) if row["p50_ms"] is not None else "—"
        mx = _ms(row["max_ms"]) if row["max_ms"] is not None else "—"
        ec_text = ", ".join(f"{k}×{v}" for k, v in row["exit_codes"].items())
        suffix = f"  [exit: {ec_text}]" if ec_text else ""
        lines.append(
            f"  {row['prefix']:<20} {row['calls']:>3}次  "
            f"✓{row['ok']} ✗{row['failed']} ⏱{row['timeout']}  "
            f"P50 {p50:>6}  Max {mx:>6}{suffix}"
        )
    cs = cmds["compaction_stats"]
    if cs["compacted_count"]:
        lines.append(
            f"  输出精简：{cs['compacted_count']} 次 · 回读 {cs['recalled_count']} 次"
            f"（{_pct(cs.get('spill_recall_rate'))}）"
        )

    # 子代理
    ss = subs["summary"]
    if ss["count"] or subs.get("swarm"):
        lines.append("")
        lines.append(
            f"子代理（共 {ss['count']} · 完成 {ss['completed']} · 失败 {ss['failed']} · "
            f"超时 {ss['timeout']} · worktree {ss['worktree_used']}）"
        )
        for role in subs["by_role"][:8]:
            lines.append(
                f"  {role['role']:<16} {role['count']:>2}次 · 失败 {role['failed']} · "
                f"{role['total_tokens']:,} tok · {_ms(role['wall_ms_total'])}"
            )
        if subs.get("swarm"):
            sw = subs["swarm"]
            lines.append(
                f"  蜂群：任务 {sw.get('tasks_total', 0)} · 通过 {sw.get('review_approvals', 0)} · "
                f"退回 {sw.get('review_rejections', 0)}"
            )

    # Skill & MCP
    lines.append("")
    lines.append(
        f"Skill & MCP（暴露税：Skills {skills['exposed_prompt_tokens_avg']:,} tok · "
        f"MCP Schema {mcp['total_schema_tokens_avg']:,} tok + "
        f"说明 {mcp['total_instructions_tokens_avg']:,} tok）"
    )
    for sk in skills["used"][:10]:
        ch = ", ".join(f"{k}:{v}" for k, v in sk["channels"].items())
        lines.append(f"  Skill {sk['name']:<16} {sk['calls']:>3}次 ({ch}) · 错 {sk['errors']}")
    if skills["unused_exposed"]:
        lines.append(f"  未使用 Skill：{', '.join(skills['unused_exposed'][:10])}")
    for srv in mcp["servers"][:10]:
        avg = _ms(srv["avg_ms"]) if srv["avg_ms"] is not None else "—"
        lines.append(
            f"  MCP   {srv['name']:<16} {srv['calls']:>3}次 · 错 {srv['errors']} · "
            f"均耗时 {avg} · 税 {srv['schema_tokens'] + srv['instructions_tokens']} tok"
        )

    # 0013 增量观测区块（有数据时展示，无数据时静默跳过）
    lines.extend(_outcome_text_lines(audit))
    lines.extend(_context_roi_text_lines(audit))
    lines.extend(_discovery_filter_text_lines(audit))
    lines.extend(_llm_reliability_text_lines(audit))
    lines.extend(_collab_text_lines(audit))

    # 审核发现
    if diag["findings"]:
        lines.append("")
        lines.append(f"自动审核发现（{len(diag['findings'])} 条）：")
        for fd in diag["findings"][: (20 if full else 10)]:
            lines.append(
                f"  [{fd['severity'].upper():<6}] {fd['rule_id']} "
                f"({fd['rsi_class']}): {fd['summary']}"
            )
            if full:
                lines.append(f"           建议：{fd['suggested_fix']}")
    else:
        lines.append("")
        lines.append("自动审核发现：无明显 Harness 坏味道。")

    if tools["total"] and full:
        lines.append("")
        lines.append(
            f"工具明细（共 {tools['total']} 次 · 错 {tools['errors']} · "
            f"去重 {tools['dedup_reads']} · 语法检查命中 {tools['syntax_errors_caught']}）："
        )
        for row in tools["by_tool"][:20]:
            p50 = _ms(row["p50_ms"]) if row["p50_ms"] is not None else "—"
            lines.append(
                f"  {row['tool']:<22} {row['calls']:>3}次 · ✓{row['ok']} ✗{row['errors']} · "
                f"P50 {p50:>6} · {row['output_chars']:,} 字"
            )

    return "\n".join(lines)


def _format_single_model_text(name: str, detail: dict[str, Any]) -> list[str]:
    """渲染单个模型的请求、行为、工具与命令明细。"""
    p_tok = int(detail.get("prompt_tokens", 0) or 0)
    hit = detail.get("cache_hit_rate")
    hit_text = f"{hit:.0%}" if isinstance(hit, int | float) else "—"
    cost = detail.get("cost")
    cost_text = f"{cost['currency']} {cost['total_cost']:.6f}" if cost else "未定价"
    cpt = detail.get("cost_per_tool")
    cpt_text = f"{cost['currency']} {cpt:.4f}" if cost and isinstance(cpt, int | float) else "—"
    lines = [
        f"模型详情：{name}",
        f"  请求 {detail.get('calls', 0)} 次（失败 {detail.get('errors', 0)} · "
        f"工具调用 {detail.get('tool_calls', 0)}） · 会话 {detail.get('sessions', 0)} · "
        f"均耗时 {_ms(detail.get('avg_duration_ms'))}",
        f"  Token {detail.get('total_tokens', 0):,}（输入 {p_tok:,} · "
        f"缓存 {detail.get('cached_tokens', 0):,} · 命中 {hit_text}） · "
        f"估算费用 {cost_text}（$/工具 {cpt_text}）",
    ]
    beh = detail.get("behavior")
    if isinstance(beh, dict):
        lines.extend("  " + line for line in behavior_lines({name: beh})[1:])
    reasons = detail.get("top_reason_codes") or {}
    if reasons:
        lines.append(
            "  失败原因码：" + " · ".join(f"{k} ×{v}" for k, v in list(reasons.items())[:8])
        )
    return lines


def format_multi_text(
    multi: dict[str, Any],
    *,
    model: str | None = None,
    by_model: bool = False,
) -> str:
    """跨会话统计的字符趋势视图：默认总体概览 + 模型一行对比，可按模型下钻展开。"""
    scope = multi["scope"]
    overall = multi.get("overall") or {}
    details: dict[str, dict[str, Any]] = multi.get("model_details") or {}

    if model is not None:
        if model not in details:
            known = ", ".join(details) if details else "无"
            return f"未找到模型 `{model}` 的跨会话统计（可选：{known}）。"
        return "\n".join(_format_single_model_text(model, details[model]))

    full_n = overall.get("full_sessions")
    legacy_n = overall.get("legacy_sessions")
    comp_suffix = f" · full {full_n} / legacy {legacy_n}" if full_n is not None else ""
    window_suffix = f" · 近 {scope['since_days']:g} 天" if scope["since_days"] else ""
    arch_suffix = f" · 类型 {scope['archetype']}" if scope.get("archetype") else ""
    lines = [
        f"跨会话审计总览（会话数：{scope['session_count']}{comp_suffix}{window_suffix}{arch_suffix}）",
        "",
    ]
    if overall:
        hit = overall.get("cache_hit_rate")
        hit_text = f"{hit:.0%}" if isinstance(hit, int | float) else "—"
        costs = overall.get("costs_by_currency") or {}
        cost_text = ", ".join(f"{cur} {val:.4f}" for cur, val in costs.items()) if costs else "—"
        lines.append(
            f"  总体：主动均耗时 {_ms(overall.get('avg_active_ms'))} · "
            f"总 Token {overall.get('tokens_total', 0):,} · 缓存命中 {hit_text} · "
            f"命令失败率 {_pct(overall.get('cmd_fail_rate'))} · 费用 {cost_text}"
        )
        sw = multi.get("skill_window") or {}
        hs_avg = overall.get("health_score_avg")
        hs_text = str(hs_avg) if hs_avg is not None else "—"
        if sw:
            lines.append(
                f"  健康分均值：{hs_text} · "
                f"发现 {overall.get('findings_total', 0)} 条 · "
                f"已审核 {overall.get('reviewed_sessions', 0)}/{scope['session_count']} · "
                f"Skill 窗口 {sw.get('valid_sessions', 0)}/{sw.get('required_sessions', 30)}"
            )
    if details:
        lines.append("")
        lines.append("模型横向对比（用 --model <name> 或 --by-model 展开明细）：")
        for mname, d in details.items():
            beh = d.get("behavior") or {}
            bm = d.get("behavior_metrics") or {}
            tr = int(beh.get("tool_requests", 0) or 0)
            par_pct = f"{beh.get('parallel_requests', 0) / tr:.0%}" if tr else "—"
            todo_pct = (
                f"{bm['todo_only_rate']:.0%}" if bm.get("todo_only_rate") is not None else "—"
            )
            tpr = (
                f"{bm['tools_per_tool_request']:.2f}"
                if bm.get("tools_per_tool_request") is not None
                else "—"
            )
            lpt = _ms(bm.get("llm_ms_per_tool"))
            reas_pct = (
                f"{bm['reasoning_token_share']:.0%}"
                if bm.get("reasoning_token_share") is not None
                else "—"
            )
            hit = d.get("cache_hit_rate")
            hit_text = f"{hit:.0%}" if isinstance(hit, int | float) else "—"
            cost = d.get("cost")
            cost_text = f"{cost['currency']} {cost['total_cost']:.4f}" if cost else "—"
            cpt = d.get("cost_per_tool")
            cpt_text = (
                f"{cost['currency']} {cpt:.4f}" if cost and isinstance(cpt, int | float) else "—"
            )
            lines.append(
                f"  {mname:<26} 请求 {d.get('calls', 0):>4} · 工具/步 {tpr:>4} · "
                f"LLM/工具 {lpt:>6} · 缓存 {hit_text:>3} · 并行 {par_pct:>3} · "
                f"纯todo {todo_pct:>3} · 思考 {reas_pct:>3} · {cost_text} ({cpt_text}/工具)"
            )
    trend = multi["trend"]
    if trend:
        lines.append("")
        tokens_series = [float(t["tokens_total"]) for t in trend]
        fail_series = [
            float(t["cmd_fail_rate"]) * 100
            for t in trend
            if isinstance(t.get("cmd_fail_rate"), int | float)
        ]
        lines.append(f"  Token 趋势：{_sparkline(tokens_series)}")
        lines.append(f"  命令失败率：{_sparkline(fail_series)}")
        for t in trend[-14:]:
            hr = f"{t['cache_hit_rate']:.0%}" if t["cache_hit_rate"] is not None else "—"
            fr_s = _pct(t.get("cmd_fail_rate"))
            lines.append(
                f"  {t['day']}  {t['sessions']:>2}会话 · 均主动 {_ms(t['avg_active_ms'])} · "
                f"失败率 {fr_s:>4} · 缓存 {hr:>3} · 发现 {t['findings_count']}"
            )
    registry = multi.get("failure_registry") or []
    if registry:
        lines.append("")
        lines.append("RSI 失败登记表（Top 8）：")
        for item in registry[:8]:
            label = item.get("label") or item["rule_id"]
            lines.append(
                f"  [{item['priority_score']:>5}] {item['rsi_class']:<8} {label:<26} "
                f"({item['affected_sessions']}会话/{item['occurrences']}次) {item['summary']}"
            )
    if multi["top_reason_codes"]:
        lines.append("")
        lines.append("高频失败原因码：")
        for rc, cnt in list(multi["top_reason_codes"].items())[:10]:
            lines.append(f"  {rc:<28} {cnt:>4}")
    if multi["top_rules"]:
        lines.append("")
        lines.append("高频审核规则：")
        for rule, cnt in list(multi["top_rules"].items())[:10]:
            lines.append(f"  {rule:<28} {cnt:>4}")

    # 0013 跨会话切片与 ROI 总览
    by_arch = multi.get("by_archetype") or {}
    if by_arch:
        lines.append("")
        lines.append("任务类型分布（Archetype）：")
        for arch, row in by_arch.items():
            lines.append(
                f"  {arch:<22} {row.get('sessions', 0):>3}会话 · "
                f"均耗 {_ms(row.get('avg_active_ms')):>6} · "
                f"均tok {int(row.get('avg_tokens') or 0):>8,} · "
                f"验证覆盖 {_pct(row.get('verify_coverage_rate')):>4} · "
                f"首过 {_pct(row.get('first_pass_verify_rate')):>4} · "
                f"健康 {row.get('health_score_avg', '—')}"
            )

    by_ver = multi.get("by_harness_version") or {}
    if by_ver:
        lines.append("")
        lines.append("Harness 版本切片：")
        for vkey, row in by_ver.items():
            lines.append(
                f"  {vkey:<22} {row.get('sessions', 0):>3}会话 · "
                f"缓存 {_pct(row.get('cache_hit_rate')):>4} · "
                f"验证覆盖 {_pct(row.get('verify_coverage_rate')):>4} · "
                f"首过 {_pct(row.get('first_pass_verify_rate')):>4} · "
                f"失败 {_pct(row.get('cmd_fail_rate')):>4} · "
                f"重试 {row.get('retry_count', 0)} · "
                f"健康 {row.get('health_score_avg', '—')}"
            )

    by_proto = multi.get("by_protocol") or {}
    if by_proto:
        lines.append("")
        lines.append("协议可靠性：")
        for proto, row in by_proto.items():
            lines.append(
                f"  {proto:<22} {row.get('calls', 0):>4}次 · 错 {row.get('errors', 0)} · "
                f"重试 {row.get('retries', 0)} ({_ms(row.get('retry_backoff_ms', 0))}) · "
                f"均TTFT {_ms(row.get('avg_ttft_ms'))} · 均耗 {_ms(row.get('avg_duration_ms'))} · "
                f"缓存 {_pct(row.get('cache_hit_rate'))}"
            )

    oc_s = multi.get("outcome_summary") or {}
    cx_s = multi.get("context_roi_summary") or {}
    ds_s = multi.get("discovery_summary") or {}
    fl_s = multi.get("filter_roi_summary") or {}
    cal_s = multi.get("estimator_calibration") or {}
    lr_s = multi.get("llm_reliability_summary") or {}
    roi_lines: list[str] = []
    if oc_s.get("turns_with_edits") or oc_s.get("interjections") or oc_s.get("cancellations_total"):
        roi_lines.append(
            f"  结果与返工：验证覆盖 {_pct(oc_s.get('verify_coverage_rate'))} · "
            f"首过 {_pct(oc_s.get('first_pass_verify_rate'))} · "
            f"Churn {_ratio_x(oc_s.get('churn_ratio'))} · "
            f"修错循环 {oc_s.get('fix_cycles', 0)} · "
            f"插话 {oc_s.get('interjections', 0)} · "
            f"换模型救场 {oc_s.get('model_escalations', 0)} · "
            f"取消 {oc_s.get('cancellations_total', 0)}"
        )
    if (
        cx_s.get("pre_files")
        or cx_s.get("files_read")
        or cx_s.get("calls_trimmed")
        or cx_s.get("total_token_steps")
        or cx_s.get("unexpected_cold_starts")
        or cx_s.get("ttl_cold_starts")
    ):
        roi_lines.append(
            f"  上下文 ROI：压缩后重读 {_pct(cx_s.get('post_compaction_reread_rate'))} · "
            f"未消费读取 {_pct(cx_s.get('wasted_read_rate'))} · "
            f"Token-Steps {int(cx_s.get('total_token_steps', 0)):,} · "
            f"静默裁剪 {cx_s.get('calls_trimmed', 0)} · "
            f"冷启动 异常{cx_s.get('unexpected_cold_starts', 0)}"
            f"/TTL{cx_s.get('ttl_cold_starts', 0)}"
        )
    if ds_s.get("search_calls") or ds_s.get("symbol_calls") or ds_s.get("deferred_builtin_calls"):
        roi_lines.append(
            f"  工具发现与符号：空搜 {_pct(ds_s.get('empty_search_rate'))} · "
            f"搜索转化 {_pct(ds_s.get('search_to_call_rate'))} · "
            f"绕走 Shell {ds_s.get('deferred_builtin_bypasses', 0)} · "
            f"符号采纳 {_pct(ds_s.get('symbol_adoption_rate'))}"
        )
    if (
        fl_s.get("raw_chars_total")
        or fl_s.get("fallback_count")
        or fl_s.get("unrecalled_retry_suspects")
    ):
        roi_lines.append(
            f"  输出过滤 ROI：净省 {int(fl_s.get('est_saved_tokens', 0)):,} tok"
            f"（压缩比 {_pct(fl_s.get('compression_ratio'))}）· "
            f"回读 {_pct(fl_s.get('spill_recall_rate'))} · "
            f"回退 {fl_s.get('fallback_count', 0)} · "
            f"漏报嫌疑 {fl_s.get('unrecalled_retry_suspects', 0)}"
        )
    if cal_s.get("samples"):
        bias = cal_s.get("mean_bias_pct")
        bias_txt = f"{bias:+.1f}%" if isinstance(bias, int | float) else "—"
        roi_lines.append(
            f"  估算校准：{cal_s['samples']} 样本 · P50 {_ratio_x(cal_s.get('ratio_p50'))} · "
            f"P95 {_ratio_x(cal_s.get('ratio_p95'))} · 均偏 {bias_txt}"
        )
    if lr_s.get("total_retry_count") or (lr_s.get("finish_reasons") or {}).get(
        "length_truncations"
    ):
        trunc = int((lr_s.get("finish_reasons") or {}).get("length_truncations", 0) or 0)
        roi_lines.append(
            f"  LLM 可靠性：重试 {lr_s.get('total_retry_count', 0)} 次"
            f"（{_ms(lr_s.get('total_retry_backoff_ms', 0))}）· "
            f"length 截断 {trunc} 次"
        )
    if roi_lines:
        lines.append("")
        lines.append("结果与上下文 ROI 总览：")
        lines.extend(roi_lines)

    if by_model and details:
        for mname, d in details.items():
            lines.append("")
            lines.extend(_format_single_model_text(mname, d))
    return "\n".join(lines)
