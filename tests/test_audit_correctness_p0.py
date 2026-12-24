"""Wave 1B 审计引擎 P0 bug 修复、P1 未消费遥测归约与统一视图模型测试。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.session import SessionStore
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.charts_html import render_audit_html, render_multi_html
from xsgent.app.audit.charts_text import format_audit_text, format_multi_text
from xsgent.app.audit.cohort import compare_cohorts
from xsgent.app.audit.context_roi import (
    analyze_context_attribution,
    analyze_context_residency_and_reads,
    analyze_llm_reliability,
)
from xsgent.app.audit.economics import aggregate_tokens_and_cost
from xsgent.app.audit.exporter import render_audit_markdown
from xsgent.app.audit.multi_audit import aggregate_multi_audits
from xsgent.app.audit.review import build_review_payload
from xsgent.app.audit.rsi import compute_rsi_from_audits
from xsgent.app.audit.sensors import evaluate_findings
from xsgent.app.audit.tools_audit import aggregate_tools_and_commands
from xsgent.app.audit.view_model import build_audit_view_model, build_multi_audit_view_model
from xsgent.config import ModelPrice


def _append_event(path: Path, event: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def _price(model: str, inp: float = 1.0, out: float = 2.0) -> ModelPrice:
    return ModelPrice(
        model=model,
        currency="USD",
        input_per_million=inp,
        output_per_million=out,
        cached_input_per_million=inp * 0.1,
    )


def test_by_archetype_reads_hard_call_errors_and_legacy_fallback() -> None:
    """by_archetype.hard_error_rate 应优先读取 hard_call_errors，兼容旧快照 hard_errors。"""
    doc_new = {
        "session": {
            "id": "s1",
            "title": "s1",
            "created_at": "2026-12-01T10:00:00+00:00",
            "task_archetype": "bugfix",
        },
        "data_completeness": "full",
        "timing": {"active_ms": 1000},
        "tokens_and_cost": {
            "main": {"prompt_tokens": 100, "cached_tokens": 50, "total_tokens": 120},
            "combined": {"total_tokens": 120},
            "by_model": {},
        },
        "commands": {"total": 0, "ok": 0, "failed": 0, "timeout": 0, "records": []},
        "tools": {"total": 0, "errors": 0, "by_reason_code": {}},
        "skills": {"exposed": [], "used": []},
        "mcp": {"servers": []},
        "context_and_cache": {"cache_hit_rate": 0.5},
        "diagnostics": {"health_score": 90, "findings": []},
        "review": {"status": "unreviewed"},
        "model_behavior": {
            "m1": {"hard_call_errors": 3, "valid_tool_calls": 10},
        },
    }
    doc_legacy = {
        **doc_new,
        "session": {
            "id": "s2",
            "title": "s2",
            "created_at": "2026-12-01T11:00:00+00:00",
            "task_archetype": "refactor",
        },
        "model_behavior": {
            "m1": {"hard_errors": 1, "valid_tool_calls": 4},
        },
    }
    multi = aggregate_multi_audits([doc_new, doc_legacy])
    assert multi["by_archetype"]["bugfix"]["hard_error_rate"] == 0.3
    assert multi["by_archetype"]["refactor"]["hard_error_rate"] == 0.25


def test_economics_preserves_main_cost_with_subagents_and_isolates_aux() -> None:
    """有子代理时不得一刀切置空整会话成本；辅助 LLM 调用应与主会话隔离。"""
    events = [
        {
            "type": "usage",
            "purpose": "main",
            "prompt_tokens": 1000,
            "cached_tokens": 500,
            "completion_tokens": 100,
            "total_tokens": 1100,
        },
        {
            "type": "usage",
            "purpose": "title",
            "prompt_tokens": 200,
            "cached_tokens": 0,
            "completion_tokens": 20,
            "total_tokens": 220,
        },
    ]
    llm_events = [
        {
            "type": "llm/call",
            "model": "m-main",
            "purpose": "main",
            "protocol": "openai",
            "status": "ok",
            "duration_ms": 500,
            "usage": {
                "prompt_tokens": 1000,
                "cached_tokens": 500,
                "completion_tokens": 100,
                "total_tokens": 1100,
            },
        },
        {
            "type": "llm/call",
            "model": "m-main",
            "purpose": "title",
            "status": "ok",
            "duration_ms": 100,
            "usage": {
                "prompt_tokens": 200,
                "cached_tokens": 0,
                "completion_tokens": 20,
                "total_tokens": 220,
            },
        },
    ]
    # 情况 1：子代理未定价 -> 保留 main_cost，complete=False，main_complete=True
    sub_unpriced = [
        {
            "child_id": "c1",
            "model": "unknown-sub",
            "usage": {
                "prompt_tokens": 500,
                "cached_tokens": 0,
                "completion_tokens": 50,
                "total_tokens": 550,
            },
        }
    ]
    econ1 = aggregate_tokens_and_cost(events, llm_events, sub_unpriced, price=_price("m-main"))
    assert econ1["main"]["total_tokens"] == 1100
    assert econ1["aux"]["total_tokens"] == 220
    assert econ1["cache_hit_rate"] == 0.5
    assert econ1["main_cost"] is not None
    assert econ1["cost"] is not None
    assert econ1["cost"]["total_cost"] == pytest.approx(econ1["main_cost"]["total_cost"])
    assert econ1["subagent_cost"] is None
    assert econ1["aux_cost"] is not None
    assert econ1["cost_coverage"]["complete"] is False
    assert econ1["cost_coverage"]["main_complete"] is True
    assert econ1["cost_coverage"]["subagent_complete"] is False
    assert econ1["cost_coverage"]["subagent_unpriced_tokens"] == 550
    assert econ1["cost_coverage"]["unpriced_tokens"] == 550

    # 情况 2：子代理已定价 -> 合并 main_cost + subagent_cost，complete=True
    sub_priced = [
        {
            "child_id": "c2",
            "model": "m-main",
            "usage": {
                "prompt_tokens": 1000,
                "cached_tokens": 0,
                "completion_tokens": 100,
                "total_tokens": 1100,
            },
        }
    ]
    econ2 = aggregate_tokens_and_cost(events, llm_events, sub_priced, price=_price("m-main"))
    assert econ2["subagent_cost"] is not None
    assert econ2["cost_coverage"]["complete"] is True
    assert econ2["cost_coverage"]["subagent_complete"] is True
    assert econ2["cost_coverage"]["subagent_unpriced_tokens"] == 0
    assert econ2["cost"]["total_cost"] == pytest.approx(
        econ2["main_cost"]["total_cost"] + econ2["subagent_cost"]["total_cost"]
    )

    # 辅助调用不得污染 by_protocol["unknown"]
    rel = analyze_llm_reliability(llm_events)
    assert "unknown" not in rel["llm_reliability"]["by_protocol"]
    assert "openai" in rel["llm_reliability"]["by_protocol"]


def test_context_roi_failed_read_compaction_reset_and_attribution() -> None:
    """失败 read_file 不计入浪费读；多次压缩重置 pre_read_files；消费 context/snapshot 归因。"""
    events = [
        {
            "type": "context/snapshot",
            "system_prompt_tokens": 1000,
            "tools_schema_tokens": 400,
            "prefix_sections": [
                {"title": "System", "hash": "h1", "tokens": 600},
                {"title": "Rules", "hash": "r1", "tokens": 400},
            ],
        },
        {
            "type": "llm/call",
            "purpose": "main",
            "status": "ok",
            "usage": {"prompt_tokens": 2000, "cached_tokens": 1500},
        },
        # 失败的 read_file 不应计入 pre_read_files 或 all_read_files
        {
            "type": "tool/executed",
            "call_id": "r_bad",
            "tool": "read_file",
            "status": "failed",
            "target_paths": ["missing.py"],
            "output_chars": 30,
        },
        {
            "type": "tool/executed",
            "call_id": "r1",
            "tool": "read_file",
            "status": "ok",
            "target_paths": ["seg1.py"],
            "output_chars": 300,
        },
        {"type": "compaction", "trigger": "auto"},
        # 压缩后第 2 段：只读 seg2.py，不再包含 seg1.py
        {
            "type": "context/snapshot",
            "system_prompt_tokens": 1000,
            "tools_schema_tokens": 400,
            "prefix_sections": [
                {"title": "System", "hash": "h1", "tokens": 600},
                {"title": "Rules", "hash": "r2", "tokens": 450},
            ],
        },
        {
            "type": "llm/call",
            "purpose": "main",
            "status": "ok",
            "prefix_changed": True,
            "prefix_changed_sections": ["Rules"],
            "usage": {"prompt_tokens": 1800, "cached_tokens": 0},
        },
        {
            "type": "tool/executed",
            "call_id": "r2",
            "tool": "read_file",
            "status": "ok",
            "target_paths": ["seg2.py"],
            "output_chars": 300,
        },
        {"type": "compaction", "trigger": "auto"},
        {
            "type": "tool/executed",
            "call_id": "r2_again",
            "tool": "read_file",
            "status": "ok",
            "target_paths": ["seg2.py"],
            "output_chars": 300,
        },
    ]
    tool_events = [e for e in events if e["type"] == "tool/executed"]
    roi = analyze_context_residency_and_reads(events, tool_events, {})
    assert roi["read_efficiency"]["files_read"] == 2
    # seg1(1) + seg2(1)，不含 missing.py 与膨胀
    assert roi["post_compaction_reread"]["pre_files"] == 2
    assert roi["post_compaction_reread"]["reread_files"] == 1
    assert roi["post_compaction_reread"]["reread_rate"] == 0.5

    attr = analyze_context_attribution(events)
    assert attr["snapshots_count"] == 2
    assert attr["main_steps_observed"] == 2
    assert attr["system_prompt_token_steps"] == 2000
    assert attr["tools_schema_token_steps"] == 800
    assert attr["prefix_change_events"] == 1
    assert attr["cold_start_tokens_attributed"] == 1800
    assert attr["cold_start_by_section"] == [
        {"section": "Rules", "count": 1, "uncached_tokens": 1800}
    ]
    sec_map = {row["title"]: row for row in attr["prefix_sections"]}
    assert sec_map["Rules"]["change_count"] == 1
    assert sec_map["System"]["token_steps"] == 1200


def test_tools_cancelled_consistency_and_extra_fields() -> None:
    """cancelled 单独计入且不污染 errors / R04 / RSI TOOL_ERROR；聚合额外埋点字段。"""
    tool_events = [
        {
            "tool": "edit_file",
            "status": "ok",
            "args_bytes": 120,
            "output_chars": 50,
            "pre_hook_ms": 10,
            "post_hook_ms": 5,
            "sandbox_mode": "workspace-write",
        },
        {
            "tool": "edit_file",
            "status": "cancelled",
            "args_bytes": 80,
            "output_chars": 0,
        },
        {
            "tool": "edit_file",
            "status": "cancelled",
            "args_bytes": 80,
            "output_chars": 0,
        },
        {
            "tool": "run_command",
            "status": "cancelled",
            "args_bytes": 60,
            "output_chars": 0,
            "cmd": {"command_prefix": "pytest", "command_preview": "pytest -q"},
        },
        {
            "tool": "run_command",
            "status": "failed",
            "reason_code": "NONZERO_EXIT",
            "error_kind": "nonzero_exit",
            "repeat_count": 3,
            "escalated": True,
            "sandbox_mode": "danger-full-access",
            "args_bytes": 100,
            "output_chars": 200,
            "pre_hook_ms": 20,
            "post_hook_ms": 10,
            "cmd": {
                "command_prefix": "pytest",
                "command_preview": "pytest -q",
                "exit_code": 1,
                "spill_ref": "out-1",
            },
        },
    ]
    res = aggregate_tools_and_commands(
        [], tool_events, [], [], {}, defer_builtin_enabled=False
    )
    tools = res["tools"]
    cmds = res["commands"]
    assert tools["total"] == 5
    status_sum = (
        tools["ok"]
        + tools["failed"]
        + tools["timeout"]
        + tools["denied"]
        + tools["blocked"]
        + tools["cancelled"]
    )
    assert status_sum == tools["total"]
    assert tools["cancelled"] == 3
    assert tools["errors"] == 1

    edit_row = next(r for r in tools["by_tool"] if r["tool"] == "edit_file")
    assert edit_row["cancelled"] == 2
    assert edit_row["errors"] == 0

    pytest_row = next(r for r in cmds["by_prefix"] if r["prefix"] == "pytest")
    assert pytest_row["cancelled"] == 1
    assert pytest_row["failed"] == 1
    assert cmds["cancelled"] == 1
    assert cmds["compaction_stats"]["spill_recall_rate"] is None

    td = tools["telemetry_details"]
    assert td["repeat_calls"] == 1
    assert td["repeat_count_max"] == 3
    assert td["pre_hook_ms_total"] == 30
    assert td["post_hook_ms_total"] == 15
    assert td["args_bytes_total"] == 440
    assert td["escalated_calls"] == 1
    assert td["spill_ref_calls"] == 1
    assert tools["by_error_kind"] == {"nonzero_exit": 1}
    assert tools["by_sandbox_mode"]["danger-full-access"] == 1

    # R04 不得被 cancelled 误触发
    fake_audit = {
        "session": {"id": "s-cancel"},
        "tools": tools,
        "commands": cmds,
        "timing": {},
        "context_and_cache": {},
        "subagents": {},
        "mcp": {},
        "skills": {"exposed": [], "used": []},
        "tokens_and_cost": {"combined": {"total_tokens": 100}},
        "diagnostics": {"findings": []},
    }
    rids = {f["rule_id"] for f in evaluate_findings(fake_audit)["findings"]}
    assert "R04_EDIT_FRICTION" not in rids

    # RSI TOOL_ERROR 不得包含 cancelled 导致的 edit_file
    rsi = compute_rsi_from_audits([fake_audit])
    rsi_rules = {item["label"] for item in rsi["failure_registry"]}
    assert "TOOL_ERROR · edit_file" not in rsi_rules


def test_multi_cache_guard_zero_denom_none_cohort_and_renderers() -> None:
    """跨会话缓存防护排除缺失缓存会话；零分母返回 None；cohort 不把 None 强转 0；渲染不报错。"""
    s_complete = {
        "session": {
            "id": "s1",
            "title": "s1",
            "created_at": "2026-12-01T10:00:00+00:00",
            "task_archetype": "general",
        },
        "data_completeness": "full",
        "timing": {"active_ms": 1000},
        "tokens_and_cost": {
            "main": {"prompt_tokens": 1000, "cached_tokens": 800, "total_tokens": 1100},
            "combined": {"total_tokens": 1100},
            "by_model": {},
        },
        "commands": {"total": 0, "ok": 0, "failed": 0, "timeout": 0, "records": []},
        "tools": {"total": 0, "errors": 0, "by_reason_code": {}},
        "skills": {"exposed": [], "used": []},
        "mcp": {"servers": []},
        "context_and_cache": {"cache_hit_rate": 0.8},
        "diagnostics": {"health_score": None, "findings": []},
        "review": {"status": "unreviewed"},
        "model_behavior": {},
    }
    s_missing_cache = {
        **s_complete,
        "session": {
            "id": "s2",
            "title": "s2",
            "created_at": "2026-12-01T11:00:00+00:00",
            "task_archetype": "general",
        },
        "tokens_and_cost": {
            "main": {"prompt_tokens": 1000, "cached_tokens": 0, "total_tokens": 1100},
            "combined": {"total_tokens": 1100},
            "by_model": {},
        },
        "context_and_cache": {"cache_hit_rate": None},
        "diagnostics": {"health_score": 80, "findings": []},
    }
    multi = aggregate_multi_audits([s_complete, s_missing_cache])
    ov = multi["overall"]
    assert ov["cache_hit_rate"] == 0.8
    assert ov["cache_complete"] is False
    assert ov["cache_covered_sessions"] == 1
    assert ov["cmd_fail_rate"] is None
    assert ov["tool_error_rate"] is None
    assert multi["filter_roi_summary"]["spill_recall_rate"] is None
    assert multi["trend"][0]["cmd_fail_rate"] is None
    assert multi["trend"][0]["cache_hit_rate"] == 0.8

    # cohort 保留 None，绝不强转成 0 导致均值被拉成 40
    coh = compare_cohorts([s_complete], [s_missing_cache])
    assert coh["before"]["health_score_avg"] is None
    assert coh["after"]["health_score_avg"] == 80.0

    # 渲染器安全处理 None
    assert "—" in format_multi_text(multi)
    assert render_multi_html(multi)


def test_review_whitelist_and_structured_budget_trimming() -> None:
    """review 白名单覆盖新模块；超预算时结构化裁剪返回合法 JSON 且标记 truncated。"""
    big_audit = {
        "session": {"id": "s-rev", "cwd": "/repo"},
        "timing": {"active_ms": 5000},
        "tokens_and_cost": {"main": {"total_tokens": 1000}},
        "commands": {
            "total": 10,
            "by_prefix": [{"prefix": f"cmd{i}", "detail": "x" * 600} for i in range(40)],
            "records": [{"raw": "should_be_excluded"}],
        },
        "tools": {
            "total": 10,
            "by_tool": [{"tool": f"t{i}", "note": "y" * 500} for i in range(40)],
        },
        "subagents": {"summary": {"count": 0}},
        "skills": {"exposed": [], "used": []},
        "mcp": {"servers": []},
        "context_and_cache": {
            "cache_hit_rate": 0.5,
            "attribution": {"system_prompt_token_steps": 5000},
            "step_curve": [{"step": 1}],
        },
        "outcome_and_rework": {"edit_verify_loop": {"turns_with_edits": 2}},
        "llm_reliability": {"retries": {"total_retry_count": 1}},
        "tasks": {
            "summary": {"total_tasks": 2, "successful_tasks": 1},
            "items": [{"task_id": f"t{i}", "delivery_status": "not_delivered"} for i in range(30)],
        },
        "failure_taxonomy": {"llm": {"by_http_status": {"429": 2}}},
        "diagnostics": {"health_score": 76, "findings": []},
    }
    payload, text = build_review_payload(big_audit, max_chars=4_000)
    parsed = json.loads(text)  # 必须是合法 JSON
    assert len(text) <= 4_000 or parsed["_review_truncation"]["truncated"] is True
    assert parsed["_review_truncation"]["truncated"] is True
    assert "outcome_and_rework" in payload
    assert "llm_reliability" in payload
    assert "tasks" in payload
    assert "failure_taxonomy" in payload
    assert "context_attribution" in payload
    assert "records" not in payload.get("commands", {})


def test_p1_telemetry_taxonomy_goal_compaction_approval_friction_and_view_model(
    tmp_path: Path,
) -> None:
    """验证 P1 failure_taxonomy/goal_and_compaction/approval_summary/摩擦校准/view_model。"""
    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    p = store.path_for(s.id)
    events = [
        {"type": "session/model", "model": "fast-m"},
        {"type": "turn/started", "turn_id": "t1", "model": "fast-m"},
        {
            "type": "context/snapshot",
            "system_prompt_tokens": 800,
            "tools_schema_tokens": 300,
            "prefix_sections": [{"title": "Core", "hash": "c1", "tokens": 800}],
        },
        {
            "type": "llm/call",
            "turn_id": "t1",
            "model": "fast-m",
            "purpose": "main",
            "status": "error",
            "http_status": 429,
            "error_kind": "rate_limit",
            "retry_count": 2,
            "param_fallback_count": 1,
            "retry_reasons": ["http_429", "timeout"],
            "reasoning_effort": "high",
            "message_count": 6,
            "tool_schema_count": 12,
            "duration_ms": 400,
        },
        {"type": "llm/truncation_detected", "turn_id": "t1", "kind": "text", "attempt": 1},
        {
            "type": "llm/call",
            "turn_id": "t1",
            "model": "fast-m",
            "purpose": "main",
            "status": "ok",
            "finish_reason": "stop",
            "message_count": 8,
            "tool_schema_count": 12,
            "duration_ms": 300,
            "usage": {
                "prompt_tokens": 1000,
                "cached_tokens": 400,
                "completion_tokens": 100,
                "total_tokens": 1100,
            },
        },
        {
            "type": "llm/call",
            "turn_id": "t1",
            "model": "fast-m",
            "purpose": "main",
            "status": "cancelled",
            "duration_ms": 50,
        },
        # 正常工具成功之后切换模型不应误计为 model_escalation
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "call_id": "ok1",
            "tool": "read_file",
            "status": "ok",
            "output_chars": 100,
            "target_paths": ["a.py"],
        },
        {"type": "session/model", "model": "pro-m"},
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "call_id": "err1",
            "tool": "run_command",
            "status": "failed",
            "error_kind": "permission_denied",
            "reason_code": "SANDBOX_DENIED",
            "cmd": {"command_prefix": "rm", "command_preview": "rm foo"},
        },
        {
            "type": "hook/executed",
            "hook_name": "lint",
            "event": "PostToolUse",
            "duration_ms": 15,
            "output_chars": 240,
            "blocked": False,
            "timed_out": False,
        },
        {
            "type": "bg_job/completed",
            "job_id": "bg1",
            "status": "ok",
            "exit_code": 0,
            "duration_ms": 1200,
        },
        {
            "type": "skill/used",
            "skill_name": "s1",
            "channel": "tool_call",
            "ok": True,
            "body_chars": 1500,
        },
        {
            "type": "subagent/completed",
            "child_id": "sub1",
            "role": "coder",
            "status": "failed",
            "failure_code": "TIMEOUT",
            "partial_result_preserved": True,
            "wall_ms": 5000,
            "usage": {"prompt_tokens": 200, "completion_tokens": 50, "total_tokens": 250},
        },
        {
            "type": "goal/evaluated",
            "goal_id": "g1",
            "verdict": "not_met",
            "round": 1,
            "token_budget": {"used": 600, "limit": 1000},
        },
        {
            "type": "goal/evaluated",
            "goal_id": "g1",
            "verdict": "met",
            "round": 2,
            "token_budget": {"used": 1200, "limit": 1000},
        },
        {
            "type": "compaction/decided",
            "decision": "skipped",
            "reason": "below_threshold",
        },
        {
            "type": "compaction/decided",
            "decision": "done",
            "reason": "pressure",
            "tokens_before": 10000,
            "tokens_after": 3000,
            "summary_chars": 1800,
        },
        {
            "type": "approval/asked",
            "request_id": "ap1",
            "tool": "run_command",
            "requested_mode": "danger-full-access",
            "at": "2026-12-01T10:00:00+00:00",
        },
        {
            "type": "approval/decided",
            "request_id": "ap1",
            "outcome": "allow",
            "rule": "session_remember",
            "at": "2026-12-01T10:00:02+00:00",
        },
        {
            "type": "approval/asked",
            "request_id": "ap2",
            "tool": "run_command",
            "at": "2026-12-01T10:00:10+00:00",
        },
        {
            "type": "approval/decided",
            "request_id": "ap2",
            "outcome": "deny",
            "rule": "user_prompt",
            "at": "2026-12-01T10:00:20+00:00",
        },
        {
            "type": "turn/completed",
            "turn_id": "t1",
            "status": "failed",
            "error_code": "MAX_TURNS",
            "error_kind": "limit_exceeded",
            "counts": {"approvals_remembered": 1},
            "timing_ms": {
                "wall": 2000,
                "active": 2000,
                "approval_wait": 0,
                "unaccounted": 120,
                "harness_breakdown": {"context_assembly": 45},
            },
        },
        # 紧跟失败回合的切模型 -> 计 1 次 escalation
        {"type": "session/model", "model": "ultra-m"},
    ]
    for ev in events:
        _append_event(p, ev)

    doc = build_session_audit(store, s.id)

    # 摩擦校准：只计紧跟失败回合的那 1 次，且 1 次不触发 R18
    assert doc["outcome_and_rework"]["user_friction"]["model_escalations"] == 1
    assert "R18_USER_STEERING_FRICTION" not in {
        f["rule_id"] for f in doc["diagnostics"]["findings"]
    }

    ft = doc["failure_taxonomy"]
    assert ft["llm"]["by_http_status"] == {"429": 1}
    assert ft["llm"]["by_error_kind"] == {"rate_limit": 1}
    assert ft["llm"]["param_fallback_count"] == 1
    assert ft["llm"]["by_retry_reason"] == {"http_429": 1, "timeout": 1}
    assert ft["llm"]["by_reasoning_effort"] == {"high": 1}
    assert ft["llm"]["cancelled_calls"] == 1
    assert ft["llm"]["message_count_max"] == 8
    assert ft["llm"]["tool_schema_count_max"] == 12
    assert ft["truncation"]["total"] == 1
    assert ft["truncation"]["recovery_rate"] == 1.0
    assert ft["turns"]["by_error_code"] == {"MAX_TURNS": 1}
    assert ft["turns"]["unaccounted_ms_total"] == 120
    assert ft["turns"]["context_assembly_ms_total"] == 45
    assert ft["tools"]["by_error_kind"] == {"permission_denied": 1}
    assert ft["hooks"]["by_event"] == {"PostToolUse": 1}
    assert ft["hooks"]["output_chars_total"] == 240
    assert ft["bg_jobs"]["by_status"] == {"ok": 1}
    assert ft["subagents"]["by_failure_code"] == {"TIMEOUT": 1}
    assert ft["subagents"]["failed_with_partial_rate"] == 1.0
    assert ft["skills"]["body_chars_total"] == 1500

    gc = doc["goal_and_compaction"]
    assert gc["goal_evaluations"]["total"] == 2
    assert gc["goal_evaluations"]["by_verdict"] == {"not_met": 1, "met": 1}
    assert gc["goal_evaluations"]["max_round"] == 2
    assert gc["goal_evaluations"]["budget_overrun_count"] == 1
    assert gc["compaction_decisions"]["done"] == 1
    assert gc["compaction_decisions"]["skipped"] == 1
    assert gc["compaction_decisions"]["tokens_saved_total"] == 7000
    assert gc["compaction_decisions"]["avg_summary_chars"] == 1800.0

    appr = doc["approval_summary"]
    assert appr["total"] == 2
    assert appr["denied_count"] == 1
    assert appr["wait_p50_ms"] == 6000
    assert appr["wait_p90_ms"] == 10000
    assert appr["escalated_count"] == 1
    assert appr["escalated_success_rate"] == 1.0
    assert appr["approvals_remembered_hits"] == 1

    # 单会话统一视图模型
    vm = build_audit_view_model(doc)
    for sec_key in (
        "overview",
        "tasks_summary",
        "waste_leaderboard",
        "context_attribution",
        "failure_taxonomy",
        "goal_and_compaction",
        "approval_and_security",
        "multi_agent_roi",
        "cards",
    ):
        assert sec_key in vm
    assert "first_time_resolution_rate" in vm["tasks_summary"]
    assert "cost_per_successful_task" in vm["tasks_summary"]
    assert "false_completion_rate" in vm["tasks_summary"]

    # 跨会话 multi_agent_roi 与统一视图模型
    multi = aggregate_multi_audits([doc])
    ma = multi["multi_agent_roi"]
    assert ma["subagent_total"] == 1
    assert ma["subagent_failure_codes"][0]["failure_code"] == "TIMEOUT"
    mvm = build_multi_audit_view_model(multi)
    assert mvm["overview"]["kind"] == "multi"
    assert len(mvm["cards"]) >= 6

    # 单会话渲染器不抛异常
    assert format_audit_text(doc)
    assert render_audit_markdown(doc)
    assert render_audit_html(doc)


def test_truncation_not_recovered_on_bare_turn_completed() -> None:
    """截断后无 finish_reason != 'length' 的主 llm/call，不得因 turn/completed 误判恢复成功。"""
    from xsgent.app.audit.telemetry_insights import aggregate_failure_taxonomy

    events = [
        {"type": "llm/truncation_detected", "turn_id": "t1", "kind": "text", "attempt": 1},
        # 辅助调用不应被视为恢复
        {
            "type": "llm/call",
            "turn_id": "t1",
            "purpose": "title",
            "status": "ok",
            "finish_reason": "stop",
        },
        # 回合直接 completed，但无主 llm/call 成功续写
        {"type": "turn/completed", "turn_id": "t1", "status": "completed"},
    ]
    llm_events = [e for e in events if e["type"] == "llm/call"]
    turn_events = [e for e in events if e["type"] == "turn/completed"]
    ft = aggregate_failure_taxonomy(events, llm_events, turn_events, [], [], [], [], [])
    assert ft["truncation"]["total"] == 1
    assert ft["truncation"]["recovered_count"] == 0
    assert ft["truncation"]["recovery_rate"] == 0.0


def test_economics_currency_mismatch_marks_incomplete() -> None:
    """主会话与子代理币种不一致时，cost 仅保留主会话成本且 cost_coverage.complete 为 False。"""
    from xsgent.app.audit.economics import aggregate_tokens_and_cost

    events = [
        {
            "type": "usage",
            "purpose": "main",
            "prompt_tokens": 1000,
            "cached_tokens": 0,
            "completion_tokens": 100,
            "total_tokens": 1100,
        }
    ]
    llm_events = [
        {
            "type": "llm/call",
            "model": "m-usd",
            "purpose": "main",
            "status": "ok",
            "duration_ms": 200,
            "usage": {
                "prompt_tokens": 1000,
                "cached_tokens": 0,
                "completion_tokens": 100,
                "total_tokens": 1100,
            },
        }
    ]
    sub_cny = [
        {
            "child_id": "c-cny",
            "model": "m-cny",
            "usage": {
                "prompt_tokens": 500,
                "cached_tokens": 0,
                "completion_tokens": 50,
                "total_tokens": 550,
            },
        }
    ]
    # 临时通过 monkeypatch 注入跨币种费率
    import xsgent.app.audit.economics as econ_mod

    orig_prices = econ_mod.magpie_prices
    try:
        econ_mod.magpie_prices = lambda: {  # type: ignore[assignment]
            "m-usd": ModelPrice(
                model="m-usd",
                currency="USD",
                input_per_million=1.0,
                output_per_million=2.0,
            ),
            "m-cny": ModelPrice(
                model="m-cny",
                currency="CNY",
                input_per_million=7.0,
                output_per_million=14.0,
            ),
        }
        res = aggregate_tokens_and_cost(events, llm_events, sub_cny)
    finally:
        econ_mod.magpie_prices = orig_prices

    assert res["main_cost"] is not None
    assert res["subagent_cost"] is not None
    assert res["main_cost"]["currency"] == "USD"
    assert res["subagent_cost"]["currency"] == "CNY"
    assert res["cost"]["total_cost"] == pytest.approx(res["main_cost"]["total_cost"])
    assert res["cost_coverage"]["currency_mismatch"] is True
    assert res["cost_coverage"]["complete"] is False


def test_user_friction_ignores_aux_llm_calls(tmp_path: Path) -> None:
    """失败/取消回合后的 title/suggest 等辅助 llm/call 不得重置 bad 状态或覆盖主模型。"""
    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    p = store.path_for(s.id)
    events = [
        {"type": "session/model", "model": "main-fast"},
        {"type": "turn/started", "turn_id": "t1", "model": "main-fast"},
        {"type": "turn/completed", "turn_id": "t1", "status": "cancelled"},
        # 辅助调用使用不同模型且 status=ok，不应清除 bad 标记或覆盖 last_model_seen
        {
            "type": "llm/call",
            "turn_id": "t1",
            "model": "aux-title-model",
            "purpose": "title",
            "status": "ok",
        },
        # 紧接着切到更强主模型 -> 仍应计为 1 次 model_escalation
        {"type": "session/model", "model": "main-pro"},
    ]
    for ev in events:
        _append_event(p, ev)

    doc = build_session_audit(store, s.id)
    assert doc["outcome_and_rework"]["user_friction"]["model_escalations"] == 1


def test_first_time_resolution_rate_never_exceeds_one(tmp_path: Path) -> None:
    """大量 evaluable=False 且 delivered 的问答任务不得把一次解决率算超 100%。"""
    from xsgent.app.audit.outcome import _summarize_task_collection

    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    p = store.path_for(s.id)
    events: list[dict[str, Any]] = []
    # 5 个普通问答回合（delivered + not_applicable -> evaluable=False）
    for i in range(1, 6):
        tid = f"qa-{i}"
        events.extend(
            [
                {"type": "turn/started", "turn_id": tid, "model": "m1"},
                {
                    "type": "message",
                    "turn_id": tid,
                    "message": {"role": "user", "content": f"独立问题 {i} 解释一下"},
                },
                {
                    "type": "llm/call",
                    "turn_id": tid,
                    "model": "m1",
                    "purpose": "main",
                    "status": "ok",
                    "duration_ms": 100,
                },
                {
                    "type": "turn/completed",
                    "turn_id": tid,
                    "status": "completed",
                    "timing_ms": {"wall": 100, "active": 100, "approval_wait": 0},
                },
            ]
        )
    # 1 个可评估且失败的编辑验证回合（evaluable=True, delivered=False）
    events.extend(
        [
            {"type": "turn/started", "turn_id": "edit-1", "model": "m1"},
            {
                "type": "message",
                "turn_id": "edit-1",
                "message": {"role": "user", "content": "修改 foo.py 并跑测试"},
            },
            {
                "type": "tool/executed",
                "turn_id": "edit-1",
                "call_id": "e1",
                "tool": "edit_file",
                "status": "ok",
                "target_paths": ["foo.py"],
            },
            {
                "type": "tool/executed",
                "turn_id": "edit-1",
                "call_id": "v1",
                "tool": "run_command",
                "status": "failed",
                "cmd": {"command_prefix": "pytest", "is_verify": True, "exit_code": 1},
            },
            {
                "type": "turn/completed",
                "turn_id": "edit-1",
                "status": "completed",
                "timing_ms": {"wall": 200, "active": 200, "approval_wait": 0},
            },
        ]
    )
    for ev in events:
        _append_event(p, ev)

    doc = build_session_audit(store, s.id)
    tsum = doc["tasks"]["summary"]
    ftr = tsum["first_time_resolution_rate"]
    assert ftr["denominator"] == 1
    assert ftr["numerator"] == 0
    assert ftr["value"] == 0.0
    for item in doc["tasks"]["items"]:
        if not item["evaluable"]:
            assert item["first_time_resolved"] is False

    # 防御性校验：即使外部传入脏数据（evaluable=False, first_time_resolved=True），分子也不得越界
    dirty_summary = _summarize_task_collection(
        [
            {
                "source": "turn",
                "execution_status": "completed",
                "correctness": "unknown",
                "verification_status": "not_applicable",
                "constraint_compliance": "compliant",
                "user_acceptance": "unknown",
                "delivery_status": "delivered",
                "evaluable": False,
                "first_time_resolved": True,
            },
            {
                "source": "turn",
                "execution_status": "completed",
                "correctness": "correct",
                "verification_status": "verified_pass",
                "constraint_compliance": "compliant",
                "user_acceptance": "unknown",
                "delivery_status": "delivered",
                "evaluable": True,
                "first_time_resolved": True,
            },
        ],
        cost_dict=None,
        cost_coverage={"complete": False},
        total_tokens=0,
        false_completion_rate={"value": None},
    )
    dftr = dirty_summary["first_time_resolution_rate"]
    assert dftr["numerator"] == 1
    assert dftr["denominator"] == 1
    assert dftr["value"] == 1.0


