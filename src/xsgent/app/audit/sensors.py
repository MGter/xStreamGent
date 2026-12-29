"""Harness 质量自动审核：12 条确定性坏味道规则（设计 0010 §8.2）。

纯函数扫描归约后的 ``audit`` 字典，毫秒级、零模型开销。
每条检出结果携带 ``rsi_class``（``C-tool`` / ``C-filter`` / ``B-skill`` / ``B-prompt`` /
``B-mcp`` / ``config``），直接喂给 RSI 失败登记表。
"""

from __future__ import annotations

from typing import Any

from xsgent.agent.toolchain.replay import build_signature

_SEVERITY_PENALTY = {"high": 12, "medium": 6, "low": 2}


def _finding(
    rule_id: str,
    severity: str,
    category: str,
    rsi_class: str,
    summary: str,
    suggested_fix: str,
    *,
    evidence_refs: list[str] | None = None,
    count: int = 1,
) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "severity": severity,
        "category": category,
        "rsi_class": rsi_class,
        "count": count,
        "summary": summary,
        "suggested_fix": suggested_fix,
        "evidence_refs": list(evidence_refs or ())[:10],
    }


def evaluate_findings(audit: dict[str, Any]) -> dict[str, Any]:
    """对单会话审计文档运行 R01–R18，返回 ``{health_score, findings}``。"""
    findings: list[dict[str, Any]] = []
    commands = audit.get("commands", {})
    cmd_records: list[dict[str, Any]] = list(commands.get("records", ()))
    tools = audit.get("tools", {})
    timing = audit.get("timing", {})
    ctx = audit.get("context_and_cache", {})
    subagents = audit.get("subagents", {})
    mcp = audit.get("mcp", {})
    tokens_cost = audit.get("tokens_and_cost", {})

    # R01: 命令超时或接近默认超时 (80%)
    r01_refs: list[str] = []
    for rec in cmd_records:
        timed_out = bool(rec.get("timed_out"))
        dur_ms = rec.get("exec_ms")
        tout = rec.get("timeout_seconds")
        near_timeout = (
            isinstance(dur_ms, int | float)
            and isinstance(tout, int | float)
            and tout > 0
            and dur_ms >= tout * 1000 * 0.8
        )
        if timed_out or near_timeout:
            r01_refs.append(f"{rec.get('call_id', '?')}:{rec.get('command_prefix', 'cmd')}")
    if r01_refs:
        findings.append(
            _finding(
                "R01_CMD_TIMEOUT",
                "high",
                "reliability",
                "C-tool",
                f"检测到 {len(r01_refs)} 次命令超时或接近超时上限（≥80%）。",
                "对长构建/测试/媒体任务自动提示使用 background=true 或提高该类命令默认超时。",
                evidence_refs=r01_refs,
                count=len(r01_refs),
            )
        )

    # R02: 同一命令前缀连续非零退出 >= 3 次
    # B3：仅前缀相同不足以判重复，加入 argv 指纹、失败签名、相关文件版本与环境
    streak_key: tuple[str, ...] | None = None
    streak_len = 0
    r02_hits: list[str] = []
    for rec in cmd_records:
        prefix = str(rec.get("command_prefix") or "cmd")
        failed = rec.get("status") in ("failed", "timeout")
        if failed:
            ec_raw = rec.get("exit_code")
            sig = build_signature(
                prefix,
                exit_code=ec_raw if isinstance(ec_raw, int) else None,
                output=str(
                    rec.get("error_line") or rec.get("output") or rec.get("command_preview") or ""
                ),
                rule=rec.get("reason_code"),
            )
            key: tuple[str, ...] | None = (
                prefix,
                str(rec.get("argv") or rec.get("command_preview") or ""),
                sig.fingerprint(),
                str(rec.get("model") or ""),
                str(rec.get("file_versions") or ""),
            )
        else:
            key = None
        if key is not None and key == streak_key:
            streak_len += 1
        elif key is not None:
            streak_key = key
            streak_len = 1
        else:
            streak_key = None
            streak_len = 0
        if streak_len == 3:
            r02_hits.append(prefix)
    if r02_hits:
        findings.append(
            _finding(
                "R02_CMD_RETRY_LOOP",
                "high",
                "efficiency",
                "C-filter",
                f"命令前缀连续失败 ≥3 次：{', '.join(r02_hits[:5])}。",
                "检查对应编译/测试摘要规则包是否保留了关键根因错误，或补充项目指纹构建命令。",
                evidence_refs=r02_hits,
                count=len(r02_hits),
            )
        )

    # R03: RepeatGuard 警告或止损
    rep_warn = int(tools.get("repeat_warnings", 0))
    rep_stop = int(tools.get("repeat_stops", 0))
    if rep_warn > 0 or rep_stop > 0:
        findings.append(
            _finding(
                "R03_REPEAT_GUARD",
                "high",
                "loop_guard",
                "C-tool",
                f"触发重复调用警告 {rep_warn} 次、止损 {rep_stop} 次。",
                "审查反复失败工具的报错文案，补充明确且可执行的下一步提示。",
                count=rep_warn + rep_stop,
            )
        )

    # R04: 编辑/写入摩擦率 > 20%
    edit_calls = 0
    edit_errors = 0
    edit_reasons = {
        "EDIT_NOT_FOUND",
        "EDIT_NOT_UNIQUE",
        "FILE_UNREAD_BEFORE_WRITE",
        "FILE_STALE_MTIME",
    }
    by_reason = tools.get("by_reason_code", {})
    for row in tools.get("by_tool", ()):
        if row.get("tool") in ("edit_file", "multi_edit", "write_file"):
            edit_calls += int(row.get("calls", 0))
            edit_errors += int(row.get("errors", 0))
    friction_count = sum(int(by_reason.get(code, 0)) for code in edit_reasons)
    if edit_calls >= 3 and (edit_errors / edit_calls > 0.2 or friction_count >= 2):
        findings.append(
            _finding(
                "R04_EDIT_FRICTION",
                "medium",
                "tool_ux",
                "C-tool",
                f"edit_file/multi_edit/write_file 失败 {edit_errors}/{edit_calls}"
                f"（摩擦码 {friction_count} 次）。",
                "加强先读后改提示或优化符号级编辑与行号引导。",
                count=max(edit_errors, friction_count),
            )
        )

    # R05: 沙箱拒绝/不可用摩擦
    sandbox_count = (
        int(by_reason.get("SANDBOX_DENIED", 0))
        + int(by_reason.get("SANDBOX_UNAVAILABLE", 0))
        + int(by_reason.get("SANDBOX_RUNNER_FAILURE", 0))
    )
    if sandbox_count >= 2:
        findings.append(
            _finding(
                "R05_SANDBOX_FRICTION",
                "medium",
                "sandbox",
                "config",
                f"沙箱拦截或后端异常共 {sandbox_count} 次。",
                "检查工作区可写根配置、沙箱后端健康状态与升权提示说明。",
                count=sandbox_count,
            )
        )

    # R06: 前缀缓存抖动或命中率偏低（过滤 ttl_expiry 自然过期，消除长思考误报）
    prefix_breaks = [b for b in ctx.get("prefix_breaks", ()) if b.get("scope") == "within_turn"]
    cold = [c for c in ctx.get("same_model_cold_starts", []) if c.get("cause") != "ttl_expiry"]
    cache_rate = ctx.get("cache_hit_rate")
    main_calls = int(tokens_cost.get("by_purpose", {}).get("main", {}).get("calls", 0))
    if (
        len(cold) >= 2
        or len(prefix_breaks) >= 2
        or (isinstance(cache_rate, int | float) and main_calls >= 5 and cache_rate < 0.4)
    ):
        rate_str = f"{cache_rate:.0%}" if isinstance(cache_rate, int | float) else "未知"
        findings.append(
            _finding(
                "R06_CACHE_THRASHING",
                "medium",
                "cost",
                "C-tool",
                f"整体缓存命中率 {rate_str}，同轮前缀变化 {len(prefix_breaks)} 次，"
                f"跨轮异常冷启动 {len(cold)} 次。",
                "检查变动段（如动态注入内容）是否破坏了系统提示词从稳定到易变的排序。",
                evidence_refs=[str(b.get("sections", "")) for b in prefix_breaks[:5]]
                + [str(c.get("turn_id")) for c in cold[:5]],
                count=max(len(prefix_breaks) + len(cold), 1),
            )
        )

    # R07: 日志精简规则包回读率过高 (>50%)
    comp_stats = commands.get("compaction_stats", {})
    by_pack = comp_stats.get("by_pack", {})
    for pack, info in by_pack.items():
        if not isinstance(info, dict):
            continue
        compacted = int(info.get("count", 0))
        recalled = int(info.get("recalled", 0))
        if compacted >= 2 and recalled / compacted > 0.5:
            findings.append(
                _finding(
                    "R07_SPILL_RECALL_HIGH",
                    "medium",
                    "context",
                    "C-filter",
                    f"规则包 {pack} 精简 {compacted} 次后被回读 {recalled} 次（>{50}%）。",
                    f"优化 output_filter.py 的 {pack} 规则，避免丢弃模型后续排查必需的错误行。",
                    evidence_refs=[pack],
                    count=recalled,
                )
            )

    # R08: 压缩震荡或子代理压缩空转
    compactions = list(ctx.get("compactions", ()))
    stall_count = int(by_reason.get("SUBAGENT_COMPACTION_STALL", 0))
    if len(compactions) >= 3 or stall_count > 0:
        findings.append(
            _finding(
                "R08_COMPACTION_CHURN",
                "high",
                "context",
                "B-prompt",
                f"上下文压缩 {len(compactions)} 次，子代理压缩空转 {stall_count} 次。",
                "缩小单任务/子代理范围，并检查是否存在超大工具输出反复撑爆上下文。",
                count=len(compactions) + stall_count,
            )
        )

    # R09：旧日志缺少逐服务器成本时，不用全量成本替代。
    unused = set(mcp.get("unused_servers", ()))
    costs = {
        row["name"]: int(row.get("schema_tokens") or 0) + int(row.get("instructions_tokens") or 0)
        for row in mcp.get("servers", ())
        if row.get("name") in unused and not row.get("calls")
    }
    names = sorted((n for n in costs if costs[n] > 0), key=lambda n: -costs[n])
    tax = sum(costs[n] for n in names)
    if main_calls >= 5 and tax >= 800:
        findings.append(
            _finding(
                "R09_DEAD_CONTEXT_TAX",
                "medium",
                "cost",
                "B-mcp",
                f"{len(names)} 个零调用 MCP 服务器合计 {tax} tokens：{', '.join(names[:5])}。",
                "按需启用或拆分子代理 mcp_servers 白名单。",
                evidence_refs=names,
                count=len(names),
            )
        )

    # R10: 子代理负 ROI（失败/超时/极短冷启动）
    sub_summary = subagents.get("summary", {})
    sub_fail = int(sub_summary.get("failed", 0)) + int(sub_summary.get("timeout", 0))
    if sub_fail > 0:
        findings.append(
            _finding(
                "R10_SUBAGENT_NEG_ROI",
                "medium",
                "delegation",
                "B-prompt",
                f"子代理失败/超时共 {sub_fail} 次（成功 {sub_summary.get('completed', 0)} 次）。",
                "拆小派发任务、核对 write_scopes 重叠情况，或为重任务显式调大超时与推理档位。",
                count=sub_fail,
            )
        )

    # R11: 非命令工具超大输出 (>12K 字符)
    # 旧审计只有最大值，每类工具只能确认至少一次。
    bloat_counts = {
        str(row.get("tool")): int(row.get("large_output_calls", 1))
        for row in tools.get("by_tool", ())
        if row.get("tool") != "run_command" and int(row.get("max_output_chars", 0)) > 12_000
    }
    bloat_tools = list(bloat_counts)
    if bloat_tools:
        findings.append(
            _finding(
                "R11_TOOL_OUTPUT_BLOAT",
                "medium",
                "context",
                "C-tool",
                f"非命令工具单次输出超过 12K 字符：{', '.join(bloat_tools[:5])}。",
                "为相关工具（尤其 MCP 返回）增加分页、摘要过滤或留底回读机制。",
                evidence_refs=bloat_tools,
                count=sum(bloat_counts.values()),
            )
        )
        findings[-1]["large_output_by_tool"] = bloat_counts

    # R12: 审批等待占比过高 (>30%)
    turn_wall = timing.get("turn_wall_ms")
    appr_wait = timing.get("approval_wait_ms")
    if (
        isinstance(turn_wall, int | float)
        and isinstance(appr_wait, int | float)
        and turn_wall >= 5_000
        and appr_wait / turn_wall > 0.3
    ):
        findings.append(
            _finding(
                "R12_APPROVAL_BOTTLENECK",
                "low",
                "ux",
                "config",
                f"审批等待占回合墙钟 {appr_wait / turn_wall:.0%}（{appr_wait / 1000:.1f}s）。",
                "对常用可信 MCP 工具配置 trusted_tools，或在安全边界内使用会话级审批记忆。",
            )
        )

    # R13 (context-trim-v3): 仅对真实硬裁剪（包括硬缩短）触发告警，
    # 正常旧工具输出滚动折叠拆为 info 级信号 R13B，避免噪音淹没真问题（设计 0043 A01）。
    raw_ctx_trim = ctx.get("context_trimmed")
    ctx_trim: dict[str, Any] = raw_ctx_trim if isinstance(raw_ctx_trim, dict) else {}
    calls_trimmed = int(ctx_trim.get("calls_trimmed", 0) or 0)
    hard_trim_calls = int(ctx_trim.get("hard_trim_calls", 0) or 0)
    rolling_fold_calls = int(ctx_trim.get("rolling_fold_calls", 0) or 0)
    shortened_tools = int(ctx_trim.get("shortened_tools_total", 0) or 0)
    rolling_exposures = int(ctx_trim.get("rolling_fold_exposures", 0) or 0)
    rolling_unique = int(ctx_trim.get("rolling_unique_outputs", 0) or 0)
    unknown_trim_calls = int(ctx_trim.get("unknown_trim_calls", 0) or 0)
    hard_shortened = int(ctx_trim.get("hard_shortened_tools_total", 0) or 0)
    dropped_turns = int(ctx_trim.get("dropped_turns_total", 0) or 0)
    dropped_messages = int(ctx_trim.get("dropped_messages_total", 0) or 0)
    if hard_trim_calls >= 1 or dropped_turns >= 1 or dropped_messages >= 1:
        hard_count = max(hard_trim_calls, dropped_turns + dropped_messages)
        findings.append(
            _finding(
                "R13_SILENT_CONTEXT_TRIM",
                "medium",
                "context",
                "C-tool",
                f"真实硬裁剪上下文 {max(hard_trim_calls, 1)} 次（丢弃轮次 {dropped_turns} 轮、"
                f"丢弃消息 {dropped_messages} 条；硬缩短 {hard_shortened} 条）。",
                "提前触发结构化压缩或降低单工具返回体上限，避免静默丢弃导致模型丢失关键事实。",
                count=hard_count,
            )
        )
    if rolling_fold_calls >= 5 or rolling_exposures >= 10:
        findings.append(
            _finding(
                "R13B_ROLLING_TOOL_FOLD",
                "info",
                "context",
                "C-tool",
                f"正常滚动折叠曝光 {rolling_exposures} 处（{rolling_unique} 个已识别唯一输出，"
                f"涉及 {rolling_fold_calls} 次调用）。",
                "属于常规上下文滚动折叠，无需按硬裁剪告警处理。",
                count=rolling_unique or rolling_fold_calls,
            )
        )

    if unknown_trim_calls or (
        calls_trimmed and shortened_tools and not ctx_trim.get("definition_version")
    ):
        findings.append(
            _finding(
                "R13C_LEGACY_TRIM_UNKNOWN",
                "info",
                "context",
                "C-tool",
                "历史裁剪遥测缺少滚动与硬缩短的分离字段，无法确认丢失或独立折叠次数。",
                "用新版本遥测复核；不要按重复曝光计作硬裁剪告警。",
                count=unknown_trim_calls or calls_trimmed,
            )
        )

    # R14: 压缩失忆（压缩后立即重读大量旧文件）
    raw_reread = ctx.get("post_compaction_reread")
    reread: dict[str, Any] = raw_reread if isinstance(raw_reread, dict) else {}
    reread_files = int(reread.get("reread_files", 0) or 0)
    reread_rate = reread.get("reread_rate")
    if reread_files >= 2 and isinstance(reread_rate, int | float) and reread_rate >= 0.4:
        sample_files = [str(x) for x in reread.get("sample_files") or ()]
        findings.append(
            _finding(
                "R14_COMPACTION_AMNESIA",
                "medium",
                "context",
                "B-prompt",
                f"压缩后 10 步内重读 {reread_files} 个已读文件（重读率 {reread_rate:.0%}）。",
                "改进压缩摘要提示词，保留关键文件路径、行号与已验证结论，减少失忆式重读。",
                evidence_refs=sample_files[:10],
                count=reread_files,
            )
        )

    # R15: 模型输出被 max_tokens 截断
    raw_llm_rel = audit.get("llm_reliability")
    llm_rel: dict[str, Any] = raw_llm_rel if isinstance(raw_llm_rel, dict) else {}
    raw_fr_doc = llm_rel.get("finish_reasons")
    fr_doc: dict[str, Any] = raw_fr_doc if isinstance(raw_fr_doc, dict) else {}
    raw_fr_counts = fr_doc.get("counts")
    fr_counts: dict[str, Any] = raw_fr_counts if isinstance(raw_fr_counts, dict) else {}
    length_truncs = int(
        fr_doc.get("length_truncations", 0)
        or fr_counts.get("length", 0)
        or fr_doc.get("length", 0)
        or 0
    )
    if length_truncs >= 1:
        trunc_models = [
            m
            for m, cnts in (fr_doc.get("by_model") or {}).items()
            if isinstance(cnts, dict) and int(cnts.get("length", 0) or 0) > 0
        ]
        findings.append(
            _finding(
                "R15_OUTPUT_TRUNCATION",
                "high",
                "reliability",
                "config",
                f"检测到 {length_truncs} 次模型输出被长度上限截断（finish_reason=length）。",
                "调大 max_tokens 配置，或引导模型分步写入大文件/拆分工具调用参数。",
                evidence_refs=trunc_models[:5],
                count=length_truncs,
            )
        )

    # R16: 编辑未验证或高频返工 Churn
    raw_outcome = audit.get("outcome_and_rework")
    outcome: dict[str, Any] = raw_outcome if isinstance(raw_outcome, dict) else {}
    raw_evl = outcome.get("edit_verify_loop")
    evl: dict[str, Any] = raw_evl if isinstance(raw_evl, dict) else {}
    raw_churn = outcome.get("edit_churn")
    churn: dict[str, Any] = raw_churn if isinstance(raw_churn, dict) else {}
    turns_with_edits = int(evl.get("turns_with_edits", 0) or 0)
    turns_verified = int(evl.get("turns_with_edits_verified", 0) or 0)
    verify_cov = evl.get("verify_coverage_rate")
    fix_cycles = int(evl.get("fix_cycles", 0) or 0)
    gross_lines = int(churn.get("gross_lines_changed", 0) or 0)
    churn_ratio = churn.get("churn_ratio")

    r16_parts: list[str] = []
    r16_count = 0
    if turns_with_edits >= 2 and isinstance(verify_cov, int | float) and verify_cov < 0.5:
        r16_parts.append(f"编辑回合验证覆盖 {turns_verified}/{turns_with_edits} ({verify_cov:.0%})")
        r16_count += max(1, turns_with_edits - turns_verified)
    if isinstance(churn_ratio, int | float) and churn_ratio >= 3.0 and gross_lines >= 80:
        r16_parts.append(f"返工比 Churn {churn_ratio:.2f}x（毛改 {gross_lines} 行）")
        r16_count += 1
    if fix_cycles >= 3:
        r16_parts.append(f"验证失败→修改循环 {fix_cycles} 次")
        r16_count += fix_cycles
    if r16_parts:
        findings.append(
            _finding(
                "R16_UNVERIFIED_OR_CHURNING_EDITS",
                "medium",
                "quality",
                "B-prompt",
                "；".join(r16_parts) + "。",
                "强化先规划再修改与改后必验证提示词，必要时先定位根因再批量修改。",
                evidence_refs=[
                    str(item.get("path") or "")
                    for item in (churn.get("repeat_edited_files") or ())[:5]
                    if isinstance(item, dict) and item.get("path")
                ],
                count=max(r16_count, 1),
            )
        )

    # R17: 输出过滤漏报/回退嫌疑
    unrecalled_suspects = int(comp_stats.get("unrecalled_retry_suspects", 0) or 0)
    fallback_count = int(comp_stats.get("fallback_count", 0) or 0)
    if unrecalled_suspects >= 2 or fallback_count >= 2:
        fb_reasons = [str(k) for k in (comp_stats.get("by_fallback_reason") or {})]
        findings.append(
            _finding(
                "R17_FILTER_UNDERREPORT_SUSPECT",
                "medium",
                "context",
                "C-filter",
                f"命令输出精简疑似漏报重试 {unrecalled_suspects} 次，"
                f"过滤器回退 {fallback_count} 次。",
                "审查 output_filter 对应规则包，检查是否截断了关键报错或触发了安全回退。",
                evidence_refs=fb_reasons[:5],
                count=unrecalled_suspects + fallback_count,
            )
        )

    # R18: 用户介入纠偏摩擦（提高阈值，避免单次正常模型切换或单次普通补充误报）
    raw_friction = outcome.get("user_friction")
    friction: dict[str, Any] = raw_friction if isinstance(raw_friction, dict) else {}
    interjections = int(friction.get("interjections", 0) or 0)
    model_escalations = int(friction.get("model_escalations", 0) or 0)
    # 取消时长不能证明用户在纠偏。
    if interjections + model_escalations >= 3 or model_escalations >= 2:
        parts = []
        if interjections:
            parts.append(f"回合中插话 {interjections} 次")
        if model_escalations:
            parts.append(f"出错后切模型救场 {model_escalations} 次")
        findings.append(
            _finding(
                "R18_USER_STEERING_FRICTION",
                "medium",
                "ux",
                "B-prompt",
                "检测到明显用户纠偏摩擦：" + "、".join(parts) + "。",
                "检查提示词对齐与默认推理档位，减少模型跑偏导致的人工插话、救场与长等待取消。",
                count=interjections + model_escalations,
            )
        )

    # 数据不足（无 token、无工具调用、无命令记录）时无法评分，避免 0 token 会话拉高均值
    total_tokens = int((tokens_cost.get("combined") or {}).get("total_tokens", 0) or 0)
    tool_total = int(tools.get("total", 0) or 0)
    cmd_total = len(cmd_records)
    if total_tokens == 0 and tool_total == 0 and cmd_total == 0 and not findings:
        return {"health_score": None, "unscorable": True, "findings": findings}
    penalty = sum(_SEVERITY_PENALTY.get(item["severity"], 0) for item in findings)
    score = max(0, min(100, 100 - penalty))
    return {"health_score": score, "unscorable": False, "findings": findings}


SKILL_WINDOW = 30


def skill_window_progress(skills: list[dict[str, Any]]) -> dict[str, Any]:
    """返回有效 Skill 暴露快照的窗口进度（跳过没有 exposed 的 legacy 会话）。"""
    valid = [doc for doc in skills if doc.get("exposed")]
    return {
        "valid_sessions": min(len(valid), SKILL_WINDOW),
        "available_sessions": len(valid),
        "required_sessions": SKILL_WINDOW,
        "findings": evaluate_skill_window(valid),
    }


def evaluate_skill_window(skills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按修改时间从新到旧传入各会话的 skills，要求完整窗口内持续暴露。"""
    window = skills[:SKILL_WINDOW]
    if len(window) < SKILL_WINDOW:
        return []
    used = {row["name"] for doc in window for row in doc.get("used", ())}
    totals: dict[str, int] = {}
    for index, doc in enumerate(window):
        exposed = {row["name"]: int(row.get("desc_tokens") or 0) for row in doc.get("exposed", ())}
        totals = {
            name: totals.get(name, 0) + cost
            for name, cost in exposed.items()
            if cost > 0 and name not in used and (not index or name in totals)
        }
    tax = sum(totals.values()) / SKILL_WINDOW
    if tax < 300:
        return []
    names = sorted(totals, key=lambda name: -totals[name])
    return [
        _finding(
            "R09_DEAD_CONTEXT_TAX",
            "low",
            "cost",
            "B-skill",
            f"最近 {SKILL_WINDOW} 个会话持续暴露且从未使用的 Skill 共 {len(names)} 个，"
            f"描述平均占用 {tax:.0f} tokens（{', '.join(names[:5])}）。",
            "缩短描述或按项目启用 Skill。",
            evidence_refs=names,
            count=len(names),
        )
    ]
