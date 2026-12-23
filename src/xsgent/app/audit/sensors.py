"""Harness 质量自动审核：12 条确定性坏味道规则（设计 0010 §8.2）。

纯函数扫描归约后的 ``audit`` 字典，毫秒级、零模型开销。
每条检出结果携带 ``rsi_class``（``C-tool`` / ``C-filter`` / ``B-skill`` / ``B-prompt`` /
``B-mcp`` / ``config``），直接喂给 RSI 失败登记表。
"""

from __future__ import annotations

from typing import Any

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
    """对单会话审计文档运行 R01–R12，返回 ``{health_score, findings}``。"""
    findings: list[dict[str, Any]] = []
    commands = audit.get("commands", {})
    cmd_records: list[dict[str, Any]] = list(commands.get("records", ()))
    tools = audit.get("tools", {})
    timing = audit.get("timing", {})
    ctx = audit.get("context_and_cache", {})
    subagents = audit.get("subagents", {})
    skills = audit.get("skills", {})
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
    streak_prefix = ""
    streak_len = 0
    r02_hits: list[str] = []
    for rec in cmd_records:
        prefix = str(rec.get("command_prefix") or "cmd")
        failed = rec.get("status") in ("failed", "timeout")
        if failed and prefix == streak_prefix:
            streak_len += 1
        elif failed:
            streak_prefix = prefix
            streak_len = 1
        else:
            streak_prefix = ""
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
        if row.get("tool") in ("edit_file", "write_file"):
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
                f"edit_file/write_file 失败 {edit_errors}/{edit_calls}"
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

    # R06: 前缀缓存抖动或命中率偏低
    prefix_breaks = list(ctx.get("prefix_breaks", ()))
    cache_rate = ctx.get("cache_hit_rate")
    main_calls = int(tokens_cost.get("by_purpose", {}).get("main", {}).get("calls", 0))
    if len(prefix_breaks) >= 2 or (
        isinstance(cache_rate, int | float) and main_calls >= 5 and cache_rate < 0.4
    ):
        rate_str = f"{cache_rate:.0%}" if isinstance(cache_rate, int | float) else "未知"
        findings.append(
            _finding(
                "R06_CACHE_THRASHING",
                "medium",
                "cost",
                "C-tool",
                f"前缀缓存命中率偏低（{rate_str}），前缀变化 {len(prefix_breaks)} 次。",
                "检查变动段（如动态注入内容）是否破坏了系统提示词从稳定到易变的排序。",
                evidence_refs=[str(b.get("sections", "")) for b in prefix_breaks[:5]],
                count=max(len(prefix_breaks), 1),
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

    # R09: 零使用暴露税（Skill / MCP）
    unused_skills = list(skills.get("unused_exposed", ()))
    unused_mcp = list(mcp.get("unused_servers", ()))
    total_mcp_tax = int(mcp.get("total_schema_tokens_avg", 0)) + int(
        mcp.get("total_instructions_tokens_avg", 0)
    )
    if main_calls >= 5 and (unused_mcp or len(unused_skills) >= 3):
        if unused_mcp:
            findings.append(
                _finding(
                    "R09_DEAD_CONTEXT_TAX",
                    "medium" if total_mcp_tax >= 800 else "low",
                    "context",
                    "B-mcp",
                    f"{len(unused_mcp)} 个已连接 MCP 服务器零调用：{', '.join(unused_mcp[:5])}。",
                    "按需启用或拆分子代理 mcp_servers 白名单，减少每轮固定 Schema 上下文税。",
                    evidence_refs=unused_mcp,
                    count=len(unused_mcp),
                )
            )
        if len(unused_skills) >= 3:
            findings.append(
                _finding(
                    "R09_DEAD_CONTEXT_TAX",
                    "low",
                    "context",
                    "B-skill",
                    f"{len(unused_skills)} 个暴露的 Skill 零使用"
                    f"（示例：{', '.join(unused_skills[:5])}）。",
                    "优化 Skill description 触发词，或停用长期不用的 Skill 精简目录。",
                    evidence_refs=unused_skills[:8],
                    count=len(unused_skills),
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
    bloat_tools = [
        str(row.get("tool"))
        for row in tools.get("by_tool", ())
        if row.get("tool") != "run_command" and int(row.get("max_output_chars", 0)) > 12_000
    ]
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
                count=len(bloat_tools),
            )
        )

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

    penalty = sum(_SEVERITY_PENALTY.get(item["severity"], 0) for item in findings)
    score = max(0, min(100, 100 - penalty))
    return {"health_score": score, "findings": findings}
