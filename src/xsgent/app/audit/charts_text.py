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
    lines = [
        f"会话审计：{title} [{sess['id']}]",
        f"  数据完整度：{audit['data_completeness']} · 健康分：{diag['health_score']}/100 · "
        f"审核状态：{audit['review']['status']}",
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
            f"（{cs['spill_recall_rate']:.0%}）"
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
    lines = [
        f"跨会话审计总览（会话数：{scope['session_count']}{comp_suffix}{window_suffix}）",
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
            f"命令失败率 {overall.get('cmd_fail_rate', 0.0):.0%} · 费用 {cost_text}"
        )
        sw = multi.get("skill_window") or {}
        if sw:
            lines.append(
                f"  健康分均值：{overall.get('health_score_avg', '—')} · "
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
        fail_series = [float(t["cmd_fail_rate"]) * 100 for t in trend]
        lines.append(f"  Token 趋势：{_sparkline(tokens_series)}")
        lines.append(f"  命令失败率：{_sparkline(fail_series)}")
        for t in trend[-14:]:
            hr = f"{t['cache_hit_rate']:.0%}" if t["cache_hit_rate"] is not None else "—"
            lines.append(
                f"  {t['day']}  {t['sessions']:>2}会话 · 均主动 {_ms(t['avg_active_ms'])} · "
                f"失败率 {t['cmd_fail_rate']:4.0%} · 缓存 {hr:>3} · 发现 {t['findings_count']}"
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
    if by_model and details:
        for mname, d in details.items():
            lines.append("")
            lines.extend(_format_single_model_text(mname, d))
    return "\n".join(lines)
