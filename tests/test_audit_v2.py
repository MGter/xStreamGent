"""设计 0013 Phase 2（L3 审计归约、R06/R13–R18 规则、RSI、Cohort 对比与脱敏）单元测试。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.session import SessionStore
from xsgent.app.audit import (
    build_cohort_comparison,
    build_multi_session_audit,
    build_rsi_report,
    build_session_audit,
    classify_task_archetype,
    compare_cohorts,
    evaluate_findings,
    format_cohort_text,
    redact_obj,
)


def _append_event(path: Path, payload: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


def test_version_and_archetype_classification(tmp_path: Path) -> None:
    """历史会话无版本号时标 unknown，不被当前运行 __version__ 覆盖；archetype 规则准确。"""
    store = SessionStore(tmp_path / "sessions")
    s_old = store.create(tmp_path)
    p = store.path_for(s_old.id)
    # 模拟历史 meta（无 xsgent_version / harness_git_sha）
    lines = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line]
    lines[0].pop("xsgent_version", None)
    lines[0].pop("harness_git_sha", None)
    p.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    doc_old = build_session_audit(store, s_old.id)
    assert doc_old["schema_version"] == "1.2"
    assert doc_old["session"]["xsgent_version"] == "unknown"
    assert doc_old["session"]["harness_git_sha"] is None
    assert doc_old["session"]["harness"] == {}

    # 显式 meta + turn/completed harness 覆盖
    s_new = store.create(tmp_path)
    p_new = store.path_for(s_new.id)
    lines_n = [json.loads(line) for line in p_new.read_text(encoding="utf-8").splitlines() if line]
    lines_n[0]["xsgent_version"] = "0.9.9"
    lines_n[0]["harness_git_sha"] = "abc1234"
    p_new.write_text("\n".join(json.dumps(x) for x in lines_n) + "\n", encoding="utf-8")
    _append_event(
        p_new,
        {
            "type": "turn/completed",
            "turn_id": "t1",
            "harness": {
                "xsgent_version": "0.9.9",
                "harness_git_sha": "abc1234",
                "protocol": "anthropic",
                "defer_builtin_tools": True,
                "prompt_hash": "ph1",
                "tools_hash": "th1",
            },
            "timing_ms": {"wall": 1000, "active": 1000, "approval_wait": 0},
        },
    )
    doc_new = build_session_audit(store, s_new.id)
    assert doc_new["session"]["xsgent_version"] == "0.9.9"
    assert doc_new["session"]["harness_git_sha"] == "abc1234"
    assert doc_new["session"]["harness"]["protocol"] == "anthropic"
    assert doc_new["session"]["harness"]["prompt_hash"] == "ph1"

    # classify_task_archetype 全部 8 个原型桶
    assert classify_task_archetype({"has_swarm": True}) == "swarm_orchestration"
    assert classify_task_archetype({"subagent_count": 3}) == "swarm_orchestration"
    assert classify_task_archetype({"tool_names": ["media_probe"]}) == "media_analysis"
    assert classify_task_archetype({"filter_packs": ["media-log"]}) == "media_analysis"
    assert classify_task_archetype({"cmd_previews": ["ffmpeg -i a.mp4 b.mp4"]}) == "media_analysis"
    assert classify_task_archetype({"tool_names": ["ssh_exec"]}) == "remote_ops"
    assert (
        classify_task_archetype({"cmd_prefix_calls": {"ssh": 3, "ls": 1}, "cmd_total": 4})
        == "remote_ops"
    )
    assert classify_task_archetype({"cmd_prefixes": ["pytest"], "fix_cycles": 1}) == "build_debug"
    assert classify_task_archetype({"edited_files_count": 4}) == "multi_file_refactor"
    assert classify_task_archetype({"edited_files_count": 2}) == "single_file_edit"
    assert (
        classify_task_archetype({"edited_files_count": 0, "read_or_search_calls": 2})
        == "qa_research"
    )
    assert classify_task_archetype({}) == "general"


def test_outcome_and_rework_loop_churn_and_friction(tmp_path: Path) -> None:
    """Edit→Verify 闭环、首次验证通过率、修错循环、Edit Churn 与用户摩擦。"""
    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    p = store.path_for(s.id)

    events = [
        {"type": "session/model", "model": "fast-m"},
        {"type": "turn/started", "turn_id": "t1"},
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "step": 1,
            "call_id": "e1",
            "tool": "edit_file",
            "status": "ok",
            "target_paths": ["src/a.py"],
            "edit": {"added_lines": 20, "removed_lines": 10},
            "syntax_error_detected": True,
        },
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "step": 2,
            "call_id": "v1",
            "tool": "run_command",
            "status": "failed",
            "reason_code": "NONZERO_EXIT",
            "cmd": {"command_prefix": "pytest", "is_verify": True, "exit_code": 1},
        },
        # 错误后升级切换模型 → 计为 1 次 model_escalation
        {"type": "session/model", "model": "strong-m"},
        {"type": "turn/interjection", "turn_id": "t1", "step": 3, "chars": 15},
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "step": 3,
            "call_id": "e2",
            "tool": "edit_file",
            "status": "ok",
            "target_paths": ["src/a.py"],
            "edit": {"added_lines": 15, "removed_lines": 15},
        },
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "step": 4,
            "call_id": "e3",
            "tool": "edit_file",
            "status": "ok",
            "target_paths": ["src/a.py"],
            "edit": {"added_lines": 5, "removed_lines": 5},
        },
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "step": 5,
            "call_id": "v2",
            "tool": "run_command",
            "status": "ok",
            "cmd": {"command_prefix": "pytest", "is_verify": True, "exit_code": 0},
        },
        {
            "type": "turn/completed",
            "turn_id": "t1",
            "status": "completed",
            "timing_ms": {"wall": 5000, "active": 5000, "approval_wait": 0},
            "git_net_diff": {"files": 1, "added": 10, "removed": 10},
        },
        # 第二回合：编辑后首次验证直接通过
        {
            "type": "tool/executed",
            "turn_id": "t2",
            "step": 1,
            "call_id": "e4",
            "tool": "write_file",
            "status": "ok",
            "target_paths": ["src/b.py"],
            "edit": {"added_lines": 10, "removed_lines": 0},
        },
        {
            "type": "tool/executed",
            "turn_id": "t2",
            "step": 2,
            "call_id": "v3",
            "tool": "run_command",
            "status": "ok",
            "cmd": {"command_prefix": "pytest", "is_verify": True, "exit_code": 0},
        },
        {
            "type": "turn/completed",
            "turn_id": "t2",
            "status": "cancelled",
            "timing_ms": {"wall": 35000, "active": 35000, "approval_wait": 0},
        },
        {
            "type": "turn/completed",
            "turn_id": "t3",
            "status": "cancelled",
            "timing_ms": {"wall": 2000, "active": 2000, "approval_wait": 0},
        },
        {"type": "feedback", "raw_index": 0, "rating": "up"},
        {"type": "feedback", "raw_index": 1, "rating": "down"},
        {"type": "feedback", "raw_index": 1, "rating": "up"},
    ]
    for ev in events:
        _append_event(p, ev)

    doc = build_session_audit(store, s.id)
    evl = doc["outcome_and_rework"]["edit_verify_loop"]
    assert evl["turns_with_edits"] == 2
    assert evl["turns_with_edits_verified"] == 2
    assert evl["verify_coverage_rate"] == 1.0
    assert evl["verify_runs"] == 3
    assert evl["first_pass_verify_ok"] == 1
    assert evl["first_pass_verify_rate"] == 0.5
    assert evl["final_verify_green_turns"] == 2
    assert evl["final_verify_green_rate"] == 1.0
    assert evl["fix_cycles"] == 1
    assert evl["fix_cycle_steps"] == 1
    assert evl["syntax_errors_caught"] == 1
    assert evl["syntax_fix_steps_avg"] == 2.0

    churn = doc["outcome_and_rework"]["edit_churn"]
    assert churn["edited_files_count"] == 2
    assert churn["total_edits"] == 4
    assert churn["repeat_edited_files"] == [{"path": "src/a.py", "edits": 3}]
    assert churn["max_edits_single_file"] == 3
    assert churn["gross_lines_changed"] == 80
    assert churn["net_lines_changed"] == 20
    assert churn["churn_ratio"] == 4.0

    fr = doc["outcome_and_rework"]["user_friction"]
    assert fr["interjections"] == 1
    assert fr["model_escalations"] == 1
    assert fr["cancellations_total"] == 2
    assert fr["cancellations_early"] == 1
    assert fr["cancellations_late"] == 1
    assert fr["thumbs_up"] == 2
    assert fr["thumbs_down"] == 0


def test_context_roi_ttl_cold_start_and_calibration(tmp_path: Path) -> None:
    """TTL 冷启动 vs 真失效（含 ISO 时间戳推导）、静默裁剪、压缩重读、驻留成本、未消费读与校准。"""
    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    p = store.path_for(s.id)

    events = [
        # 1. 第 1 次主调用（10:00:00）
        {
            "type": "llm/call",
            "at": "2026-12-20T10:00:00+00:00",
            "turn_id": "t1",
            "purpose": "main",
            "model": "m1",
            "protocol": "openai-chat",
            "status": "ok",
            "duration_ms": 1000,
            "ttft_ms": 200,
            "estimated_prompt_tokens": 2200,
            "usage": {"prompt_tokens": 2000, "cached_tokens": 0, "completion_tokens": 50},
            "finish_reason": "tool_calls",
            "retry_count": 1,
            "retry_backoff_ms": 350,
            "context_trimmed": {"dropped_turns": 1, "shortened_tools": 2, "dropped_messages": 3},
        },
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "call_id": "r1",
            "tool": "read_file",
            "status": "ok",
            "output_chars": 300,
            "target_paths": ["src/keep.py"],
        },
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "call_id": "r2",
            "tool": "read_file",
            "status": "ok",
            "output_chars": 600,
            "target_paths": ["src/unused.py"],
        },
        # 2. 第 2 次主调用（距上次 10 分钟，无 gap_ms，靠 ISO 时间戳判为 ttl_expiry）
        {
            "type": "llm/call",
            "at": "2026-12-20T10:10:00+00:00",
            "turn_id": "t2",
            "purpose": "main",
            "model": "m1",
            "protocol": "openai-chat",
            "status": "ok",
            "duration_ms": 800,
            "ttft_ms": 150,
            "estimated_prompt_tokens": 2000,
            "usage": {"prompt_tokens": 2000, "cached_tokens": 0, "completion_tokens": 50},
            "finish_reason": "length",
            "context_trimmed": {"dropped_turns": 0, "shortened_tools": 1, "dropped_messages": 0},
        },
        # 压缩后重读 src/keep.py
        {"type": "compaction", "at": "2026-12-20T10:10:05+00:00", "trigger": "auto"},
        {
            "type": "tool/executed",
            "turn_id": "t2",
            "call_id": "r3",
            "tool": "read_file",
            "status": "ok",
            "output_chars": 150,
            "target_paths": ["src/keep.py"],
        },
        {
            "type": "message",
            "message": {"role": "assistant", "content": "已查看 keep.py 并继续修改"},
        },
        # 3. 第 3 次主调用（显式 gap_ms=10_000 -> unexpected_miss）
        {
            "type": "llm/call",
            "at": "2026-12-20T10:10:20+00:00",
            "turn_id": "t3",
            "purpose": "main",
            "model": "m1",
            "protocol": "anthropic",
            "status": "ok",
            "gap_ms": 10_000,
            "duration_ms": 600,
            "ttft_ms": 100,
            "usage": {"prompt_tokens": 2000, "cached_tokens": 0, "completion_tokens": 20},
            "finish_reason": "stop",
        },
    ]
    for ev in events:
        _append_event(p, ev)

    doc = build_session_audit(store, s.id)
    ctx = doc["context_and_cache"]
    assert len(ctx["same_model_cold_starts"]) == 2
    assert ctx["same_model_cold_starts"][0]["cause"] == "ttl_expiry"
    assert ctx["same_model_cold_starts"][0]["gap_ms"] == 600_000
    assert ctx["same_model_cold_starts"][1]["cause"] == "unexpected_miss"
    assert ctx["same_model_cold_starts"][1]["gap_ms"] == 10_000
    assert ctx["ttl_cold_starts_count"] == 1
    assert ctx["unexpected_cold_starts_count"] == 1

    # R06 排除了 ttl_expiry 后只剩 1 次 unexpected_miss，不应误报
    rule_ids = {f["rule_id"] for f in doc["diagnostics"]["findings"]}
    assert "R06_CACHE_THRASHING" not in rule_ids
    assert "R13_SILENT_CONTEXT_TRIM" in rule_ids
    assert "R14_COMPACTION_AMNESIA" not in rule_ids  # 仅 1 个重读文件，阈值 >=2
    assert "R15_OUTPUT_TRUNCATION" in rule_ids

    ct = ctx["context_trimmed"]
    assert ct["calls_trimmed"] == 2
    assert ct["dropped_turns_total"] == 1
    assert ct["shortened_tools_total"] == 3
    assert ct["dropped_messages_total"] == 3

    pcr = ctx["post_compaction_reread"]
    assert pcr["compactions_analyzed"] == 1
    assert pcr["pre_files"] == 2
    assert pcr["reread_files"] == 1
    assert pcr["reread_rate"] == 0.5
    assert pcr["sample_files"] == ["src/keep.py"]

    res = ctx["residency_cost"]
    # r1 (100 tok * 1 step) + r2 (200 tok * 1 step) + r3 (50 tok * 1 step) = 350
    assert res["total_token_steps"] == 350
    assert res["by_tool"][0]["tool"] == "read_file"

    re_d = ctx["read_efficiency"]
    assert re_d["files_read"] == 2
    assert re_d["files_used"] == 1
    assert re_d["wasted_read_files"] == 1
    assert re_d["wasted_read_rate"] == 0.5

    cal = ctx["token_estimator_calibration"]
    assert cal["samples"] == 2
    assert cal["mean_bias_pct"] == 5.0
    assert "m1" in cal["by_model"]

    lr = doc["llm_reliability"]
    assert lr["finish_reasons"]["length_truncations"] == 1
    assert lr["retries"]["total_retry_count"] == 1
    assert lr["retries"]["total_retry_backoff_ms"] == 350
    assert lr["retries"]["retried_calls"] == 1
    assert lr["by_protocol"]["openai-chat"]["calls"] == 2
    assert lr["by_protocol"]["anthropic"]["calls"] == 1


def test_discovery_filter_roi_symbol_nav_and_subagents(tmp_path: Path) -> None:
    """发现漏斗、输出过滤净省量/回退/漏报嫌疑、符号导航采纳率、子代理重复探索与 worktree 结局。"""
    store = SessionStore(tmp_path / "sessions")
    c1 = store.create(tmp_path)
    c2 = store.create(tmp_path)
    _append_event(
        store.path_for(c1.id),
        {
            "type": "tool/executed",
            "tool": "read_file",
            "status": "ok",
            "target_paths": ["src/shared.py", "src/c1.py"],
        },
    )
    _append_event(
        store.path_for(c2.id),
        {
            "type": "tool/executed",
            "tool": "read_file",
            "status": "ok",
            "target_paths": ["src/shared.py"],
        },
    )

    parent = store.create(tmp_path)
    pp = store.path_for(parent.id)
    events = [
        {
            "type": "turn/started",
            "turn_id": "t1",
            "harness": {"defer_builtin_tools": True},
        },
        {
            "type": "tool/executed",
            "tool": "mcp_search_tools",
            "status": "ok",
            "discovery": {"action": "search", "query": "ssh", "total_matches": 1, "returned": 1},
        },
        {
            "type": "tool/executed",
            "tool": "ssh_exec",
            "status": "ok",
            "discovery": {
                "action": "call",
                "target_tool": "ssh_exec",
                "target_source": "builtin",
                "is_deferred_builtin": True,
            },
        },
        {
            "type": "tool/executed",
            "tool": "mcp_search_tools",
            "status": "ok",
            "discovery": {"action": "search", "query": "none", "total_matches": 0, "returned": 0},
        },
        {
            "type": "tool/executed",
            "tool": "run_command",
            "status": "ok",
            "cmd": {"command_prefix": "grep", "command_preview": "grep foo src/a.py"},
        },
        {
            "type": "tool/executed",
            "tool": "read_symbol",
            "status": "ok",
            "target_paths": ["src/a.py"],
        },
        {
            "type": "tool/executed",
            "tool": "read_file",
            "status": "ok",
            "target_paths": ["src/a.py"],
        },
        # 输出过滤 + 未回读重试嫌疑 + fallback
        {
            "type": "tool/executed",
            "tool": "run_command",
            "status": "failed",
            "reason_code": "NONZERO_EXIT",
            "output_chars": 1000,
            "cmd": {
                "command_prefix": "cargo build",
                "output_raw_chars": 4000,
                "output_compacted": True,
                "output_compacted_chars": 1000,
                "filter_pack": "compile-log",
                "filter_fallback_reason": "low_ratio",
                "spill_ref": "out-1",
            },
        },
        {
            "type": "tool/executed",
            "tool": "run_command",
            "status": "failed",
            "reason_code": "NONZERO_EXIT",
            "cmd": {
                "command_prefix": "cargo build",
                "output_raw_chars": 3000,
                "output_compacted": True,
                "output_compacted_chars": 1200,
                "filter_pack": "compile-log",
                "filter_fallback_reason": "low_ratio",
                "spill_ref": "out-2",
            },
        },
        {
            "type": "subagent/completed",
            "child_id": c1.id,
            "isolation": "worktree",
            "status": "completed",
            "worktree": {
                "id": "wt1",
                "state": "pending",
                "merged": False,
                "conflict": False,
                "empty_discarded": False,
                "out_of_scope_files": ["README.md"],
            },
        },
        {
            "type": "worktree/applied",
            "worktree_id": "wt1",
            "check_only": False,
            "ok": True,
            "conflict": False,
            "conflict_files": [],
        },
        {
            "type": "subagent/completed",
            "child_id": c2.id,
            "isolation": "worktree",
            "status": "completed",
            "worktree": {
                "id": "wt2",
                "state": "discarded",
                "merged": False,
                "empty_discarded": True,
            },
        },
        # 父会话在 subagent/completed 之后重读了 src/c1.py
        {
            "type": "tool/executed",
            "tool": "read_file",
            "status": "ok",
            "target_paths": ["src/c1.py"],
        },
    ]
    for ev in events:
        _append_event(pp, ev)

    doc = build_session_audit(store, parent.id)
    df = doc["tools"]["discovery_funnel"]
    assert df["search_calls"] == 2
    assert df["empty_searches"] == 1
    assert df["empty_search_rate"] == 0.5
    assert df["searches_followed_by_call"] == 1
    assert df["search_to_call_rate"] == 0.5
    assert df["mcp_call_invocations"] == 1
    assert df["deferred_builtin_calls"] == 2  # ssh_exec + read_symbol
    assert df["deferred_builtin_bypasses"] == 1

    sn = doc["tools"]["symbol_nav"]
    assert sn["symbol_calls"] == 1
    assert sn["raw_explore_calls"] == 2
    assert sn["symbol_adoption_rate"] == round(1 / 3, 4)

    cs = doc["commands"]["compaction_stats"]
    assert cs["raw_chars_total"] == 7000
    assert cs["compacted_chars_total"] == 2200
    assert cs["saved_chars_total"] == 4800
    assert cs["est_saved_tokens"] == 1600
    assert cs["compression_ratio"] == round(2200 / 7000, 4)
    assert cs["fallback_count"] == 2
    assert cs["by_fallback_reason"] == {"low_ratio": 2}
    assert cs["unrecalled_retry_suspects"] == 1

    dup = doc["subagents"]["duplicate_exploration"]
    assert dup["parent_reread_files"] == 1
    assert dup["sibling_overlap_files"] == 1
    assert set(dup["sample_files"]) == {"src/c1.py", "src/shared.py"}

    wo = doc["subagents"]["worktree_outcomes"]
    assert wo["used"] == 2
    assert wo["merged"] == 1
    assert wo["empty_discarded"] == 1
    assert wo["out_of_scope_count"] == 1
    assert doc["subagents"]["summary"]["worktree_merged"] == 1

    # 验证 R17 触发
    assert any(
        f["rule_id"] == "R17_FILTER_UNDERREPORT_SUSPECT" for f in doc["diagnostics"]["findings"]
    )


def test_rules_r13_to_r18_minimal_safe_and_trigger() -> None:
    """R13–R18 对最小空字典安全不报错，并在满足阈值时全部准确触发。"""
    empty_res = evaluate_findings({})
    assert empty_res["health_score"] is None
    assert empty_res["unscorable"] is True
    assert empty_res["findings"] == []

    full_trigger: dict[str, Any] = {
        "context_and_cache": {
            "same_model_cold_starts": [
                {"turn_id": "t1", "cause": "ttl_expiry"},
                {"turn_id": "t2", "cause": "ttl_expiry"},
            ],
            "context_trimmed": {
                "calls_trimmed": 2,
                "dropped_turns_total": 1,
                "shortened_tools_total": 4,
            },
            "post_compaction_reread": {
                "reread_files": 2,
                "reread_rate": 0.5,
                "sample_files": ["a.py", "b.py"],
            },
        },
        "llm_reliability": {
            "finish_reasons": {
                "counts": {"length": 2},
                "length_truncations": 2,
                "by_model": {"m1": {"length": 2}},
            }
        },
        "outcome_and_rework": {
            "edit_verify_loop": {
                "turns_with_edits": 3,
                "turns_with_edits_verified": 1,
                "verify_coverage_rate": 0.33,
                "fix_cycles": 3,
            },
            "edit_churn": {
                "gross_lines_changed": 120,
                "churn_ratio": 4.0,
                "repeat_edited_files": [{"path": "x.py", "edits": 4}],
            },
            "user_friction": {
                "interjections": 2,
                "model_escalations": 1,
                "cancellations_late": 2,
            },
        },
        "commands": {
            "compaction_stats": {
                "unrecalled_retry_suspects": 2,
                "fallback_count": 2,
                "by_fallback_reason": {"budget": 2},
            }
        },
    }
    res = evaluate_findings(full_trigger)
    ids = {f["rule_id"] for f in res["findings"]}
    assert "R06_CACHE_THRASHING" not in ids  # 全是 ttl_expiry，不误报
    assert {
        "R13_SILENT_CONTEXT_TRIM",
        "R14_COMPACTION_AMNESIA",
        "R15_OUTPUT_TRUNCATION",
        "R16_UNVERIFIED_OR_CHURNING_EDITS",
        "R17_FILTER_UNDERREPORT_SUSPECT",
        "R18_USER_STEERING_FRICTION",
    } <= ids


def test_multi_cohort_rsi_and_redaction(tmp_path: Path) -> None:
    """多会话 v1.2 切片、RSI 动态摘要、Cohort 对比（date/commit/version）与路径脱敏。"""
    store = SessionStore(tmp_path / "sessions")

    def make_session(day: str, ver: str, sha: str, model: str, cache: int, fr: str) -> str:
        s = store.create(tmp_path)
        p = store.path_for(s.id)
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line]
        rows[0]["created_at"] = f"{day}T10:00:00+00:00"
        rows[0]["xsgent_version"] = ver
        rows[0]["harness_git_sha"] = sha
        p.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
        _append_event(p, {"type": "session/model", "model": model})
        _append_event(
            p,
            {
                "type": "llm/call",
                "model": model,
                "protocol": "openai-chat",
                "status": "ok",
                "duration_ms": 1000,
                "estimated_prompt_tokens": 1100,
                "usage": {"prompt_tokens": 1000, "cached_tokens": cache, "completion_tokens": 50},
                "finish_reason": fr,
            },
        )
        _append_event(
            p,
            {
                "type": "usage",
                "purpose": "main",
                "prompt_tokens": 1000,
                "cached_tokens": cache,
                "completion_tokens": 50,
                "total_tokens": 1050,
            },
        )
        _append_event(
            p,
            {
                "type": "tool/executed",
                "turn_id": "t1",
                "tool": "edit_file",
                "status": "ok",
                "target_paths": [str(tmp_path / "secret_dir" / "a.py")],
                "edit": {"added_lines": 5, "removed_lines": 2},
            },
        )
        _append_event(
            p,
            {
                "type": "turn/completed",
                "turn_id": "t1",
                "status": "completed",
                "timing_ms": {"wall": 2000, "active": 2000, "approval_wait": 0},
            },
        )
        return s.id

    make_session("2026-12-10", "0.1.0", "111aaaa", "m1", 200, "length")
    make_session("2026-12-20", "0.2.0", "222bbbb", "m1", 800, "stop")

    multi = build_multi_session_audit(store, archetype="single_file_edit")
    assert multi["schema_version"] == "1.2"
    assert multi["overall"]["session_count"] == 2
    assert "single_file_edit" in multi["by_archetype"]
    assert "0.1.0@111aaaa" in multi["by_harness_version"]
    assert "0.2.0@222bbbb" in multi["by_harness_version"]
    assert "openai-chat" in multi["by_protocol"]
    assert multi["estimator_calibration"]["samples"] == 2
    assert multi["llm_reliability_summary"]["finish_reasons"]["length_truncations"] == 1

    rsi = build_rsi_report(store, since_days=None)
    r15_items = [x for x in rsi["failure_registry"] if x["rule_id"] == "R15_OUTPUT_TRUNCATION"]
    assert len(r15_items) == 1
    assert "长度上限截断" in r15_items[0]["summary"]

    # Cohort 按 split_date / commit / version 切分
    by_date = build_cohort_comparison(store, split_date="2026-12-15")
    assert by_date["before_count"] == 1 and by_date["after_count"] == 1
    assert by_date["low_sample"] is True
    assert by_date["after"]["cache_hit_rate"] > by_date["before"]["cache_hit_rate"]
    txt = format_cohort_text(by_date)
    assert "Cohort 对比" in txt and "缓存命中率" in txt and "提示" in txt

    by_commit = build_cohort_comparison(store, from_commit="111", to_commit="222")
    assert by_commit["before_count"] == 1 and by_commit["after_count"] == 1

    by_ver = build_cohort_comparison(store, from_version="0.1.0", to_version="0.2.0")
    assert by_ver["before_count"] == 1 and by_ver["after_count"] == 1

    with pytest.raises(ValueError):
        build_cohort_comparison(store)

    # compare_cohorts 空输入安全
    empty_cmp = compare_cohorts([], [])
    assert empty_cmp["before_count"] == 0 and empty_cmp["after_count"] == 0

    # strict 脱敏：repeat_edited_files / sample_files / conflict_files 中路径均被脱敏
    payload = {
        "repeat_edited_files": [{"path": "/home/alice/repo/src/a.py", "edits": 3}],
        "sample_files": ["/home/alice/repo/src/b.py"],
        "conflict_files": ["/home/alice/repo/src/c.py"],
    }
    cleaned = redact_obj(
        payload, profile="strict", workspace="/home/alice/repo", home="/home/alice"
    )
    path = cleaned["repeat_edited_files"][0]["path"]
    match = re.fullmatch(r"(\{\{WORKSPACE_[a-z2-7]{12}\}\})/src/a\.py", path)
    assert match is not None
    scope = match.group(1)
    assert cleaned["sample_files"] == [f"{scope}/src/b.py"]
    assert cleaned["conflict_files"] == [f"{scope}/src/c.py"]


def test_phase3_text_html_markdown_reports_and_zero_external_links(tmp_path: Path) -> None:
    """Phase 3：单/跨会话字符报告、Markdown、离线 HTML 均展示 0013 区块且保持零外链与转义安全。"""
    from xsgent.app.audit import (
        format_audit_text,
        format_multi_text,
        render_audit_html,
        render_audit_markdown,
        render_multi_html,
    )

    store = SessionStore(tmp_path / "sessions")
    s_empty = store.create(tmp_path)
    empty_doc = build_session_audit(store, s_empty.id)
    empty_txt = format_audit_text(empty_doc)
    assert "结果质量与返工：" not in empty_txt
    assert "LLM 可靠性：" not in empty_txt
    assert "协作与 Worktree：" not in empty_txt

    s = store.create(tmp_path)
    p = store.path_for(s.id)
    meta_rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line]
    meta_rows[0]["created_at"] = "2026-12-20T10:00:00+00:00"
    meta_rows[0]["xsgent_version"] = "0.2.0"
    meta_rows[0]["harness_git_sha"] = "deadbee"
    p.write_text("\n".join(json.dumps(x) for x in meta_rows) + "\n", encoding="utf-8")

    events = [
        {
            "type": "turn/started",
            "turn_id": "t1",
            "harness": {"defer_builtin_tools": True, "protocol": "anthropic"},
        },
        {
            "type": "llm/call",
            "at": "2026-12-20T10:00:01+00:00",
            "turn_id": "t1",
            "purpose": "main",
            "model": "m1",
            "protocol": "anthropic",
            "status": "ok",
            "duration_ms": 1200,
            "ttft_ms": 200,
            "estimated_prompt_tokens": 1100,
            "usage": {"prompt_tokens": 1000, "cached_tokens": 700, "completion_tokens": 80},
            "finish_reason": "length",
            "retry_count": 2,
            "retry_backoff_ms": 400,
            "context_trimmed": {"dropped_turns": 1, "shortened_tools": 2, "dropped_messages": 2},
        },
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "step": 1,
            "call_id": "e1",
            "tool": "edit_file",
            "status": "ok",
            "target_paths": ["src/<xss>.py"],
            "edit": {"added_lines": 10, "removed_lines": 5},
        },
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "step": 2,
            "call_id": "v1",
            "tool": "run_command",
            "status": "ok",
            "output_chars": 800,
            "cmd": {
                "command_prefix": "pytest",
                "is_verify": True,
                "exit_code": 0,
                "output_raw_chars": 3000,
                "output_compacted": True,
                "output_compacted_chars": 800,
                "filter_pack": "test-log",
                "filter_fallback_reason": "low_ratio",
            },
        },
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "step": 3,
            "call_id": "s1",
            "tool": "mcp_search_tools",
            "status": "ok",
            "discovery": {"action": "search", "query": "ssh", "total_matches": 0, "returned": 0},
        },
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "step": 4,
            "call_id": "sym1",
            "tool": "read_symbol",
            "status": "ok",
            "output_chars": 300,
            "target_paths": ["src/a.py"],
        },
        {
            "type": "compaction",
            "at": "2026-12-20T10:00:10+00:00",
            "trigger": "auto",
            "summary": "压缩摘要",
            "boundary": 0,
            "replaced_messages": 1,
        },
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "step": 5,
            "call_id": "r2",
            "tool": "read_symbol",
            "status": "ok",
            "output_chars": 300,
            "target_paths": ["src/a.py"],
        },
        {"type": "turn/interjection", "turn_id": "t1", "step": 5, "chars": 10},
        {
            "type": "turn/completed",
            "turn_id": "t1",
            "status": "completed",
            "timing_ms": {"wall": 2000, "active": 2000, "approval_wait": 0},
            "git_net_diff": {"files": 1, "added": 5, "removed": 0},
        },
        {
            "type": "subagent/completed",
            "child_id": s_empty.id,
            "isolation": "worktree",
            "status": "completed",
            "worktree": {"id": "wt1", "state": "merged", "merged": True, "out_of_scope_files": []},
        },
    ]
    for ev in events:
        _append_event(p, ev)

    doc = build_session_audit(store, s.id)
    # 构造 repeat_edited_files 以测试 HTML 转义
    doc["outcome_and_rework"]["edit_churn"]["repeat_edited_files"] = [
        {"path": "src/<script>alert(1)</script>.py", "edits": 3}
    ]
    txt = format_audit_text(doc, full=True)
    for marker in (
        "任务类型：",
        "0.2.0@deadbee",
        "结果质量与返工：",
        "上下文 ROI 与估算校准：",
        "工具发现、输出过滤与符号导航：",
        "LLM 可靠性：",
        "协作与 Worktree：",
    ):
        assert marker in txt, f"missing marker: {marker}"

    md = render_audit_markdown(doc)
    assert "任务类型：" in md and "0.2.0@deadbee" in md and "结果质量与返工：" in md

    html_single = render_audit_html(doc)
    assert "https://" not in html_single
    assert "http://" not in html_single.replace("http://www.w3.org/2000/svg", "")
    assert "<script src=" not in html_single and "<link href=" not in html_single
    assert "<script>alert(1)</script>" not in html_single.split('<script id="audit-data"')[0]
    assert "C2 整体运行时间分布" in html_single
    assert "R01–R18" in html_single
    for marker in (
        "结果质量与返工",
        "上下文 ROI 与 Token-Steps",
        "工具发现与输出过滤漏斗",
        "LLM 可靠性（重试 / 截断 / 协议）",
        "协作与 Worktree",
    ):
        assert marker in html_single, f"missing html marker: {marker}"

    multi = build_multi_session_audit(store, since_days=None)
    m_txt = format_multi_text(multi)
    for marker in (
        "任务类型分布（Archetype）：",
        "Harness 版本切片：",
        "协议可靠性：",
        "结果与上下文 ROI 总览：",
    ):
        assert marker in m_txt, f"missing multi text marker: {marker}"

    html_multi = render_multi_html(multi)
    assert "https://" not in html_multi
    assert "http://" not in html_multi.replace("http://www.w3.org/2000/svg", "")
    assert "<script src=" not in html_multi and "<link href=" not in html_multi
    assert "T1 每日趋势" in html_multi
    for marker in (
        "任务类型（Archetype）分布",
        "Harness 版本切片",
        "协议可靠性",
        "结果质量 &amp; 上下文 ROI 总览",
    ):
        assert marker in html_multi, f"missing multi html marker: {marker}"


def test_phase3_cli_compare_and_archetype_filters(tmp_path: Path, monkeypatch: Any) -> None:
    """Phase 3 CLI：audit compare（date/commit/json/脱敏）与 --multi --archetype。"""
    from click.testing import CliRunner

    from xsgent.cli import main

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    store = SessionStore(tmp_path / "sessions")

    def seed(day: str, ver: str, sha: str, edited: bool, secret: str = "") -> str:
        s = store.create(tmp_path)
        p = store.path_for(s.id)
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line]
        rows[0]["created_at"] = f"{day}T10:00:00+00:00"
        rows[0]["xsgent_version"] = ver
        rows[0]["harness_git_sha"] = sha
        if secret:
            rows[0]["title"] = f"task {secret}"
        p.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
        if edited:
            _append_event(
                p,
                {
                    "type": "tool/executed",
                    "turn_id": "t1",
                    "tool": "edit_file",
                    "status": "ok",
                    "target_paths": ["a.py"],
                    "edit": {"added_lines": 2, "removed_lines": 1},
                },
            )
        else:
            _append_event(
                p,
                {
                    "type": "tool/executed",
                    "turn_id": "t1",
                    "tool": "read_file",
                    "status": "ok",
                    "target_paths": ["a.py"],
                },
            )
        _append_event(
            p,
            {
                "type": "turn/completed",
                "turn_id": "t1",
                "status": "completed",
                "timing_ms": {"wall": 1000, "active": 1000, "approval_wait": 0},
            },
        )
        return s.id

    seed("2026-12-05", "0.1.0", "aaa1111", edited=True, secret="sk-CLISECRET9999999999")
    seed("2026-12-20", "0.2.0", "bbb2222", edited=True)
    seed("2026-12-21", "0.2.0", "bbb2222", edited=False)

    runner = CliRunner()

    # 缺少切片参数 -> 非零退出码 & 中文提示
    bad = runner.invoke(main, ["audit", "compare"])
    assert bad.exit_code != 0
    assert "切片参数" in bad.output

    # 非法日期格式 -> 非零退出码
    bad_date = runner.invoke(main, ["audit", "compare", "--split-date", "2026/12/10"])
    assert bad_date.exit_code != 0
    assert "YYYY-MM-DD" in bad_date.output

    # 按日期对比（text）
    r_date = runner.invoke(
        main, ["audit", "compare", "--split-date", "2026-12-15", "--archetype", "single_file_edit"]
    )
    assert r_date.exit_code == 0, r_date.output
    assert "Cohort 对比" in r_date.output
    assert "n=1" in r_date.output

    # 按 commit 对比（json）+ 默认脱敏
    r_commit = runner.invoke(
        main,
        [
            "audit",
            "compare",
            "--from-commit",
            "aaa1111",
            "--to-commit",
            "bbb2222",
            "--format",
            "json",
        ],
    )
    assert r_commit.exit_code == 0, r_commit.output
    assert "sk-CLISECRET9999999999" not in r_commit.output
    payload = json.loads(r_commit.output)
    assert payload["mode"] == "commit"
    assert payload["before_count"] == 1
    assert payload["after_count"] == 2
    assert payload["redaction"]["profile"] == "standard"

    # stats --multi --archetype
    r_stats = runner.invoke(main, ["audit", "stats", "--multi", "--archetype", "single_file_edit"])
    assert r_stats.exit_code == 0, r_stats.output
    assert "会话数：2" in r_stats.output
    assert "类型 single_file_edit" in r_stats.output

    # export --multi --archetype
    out_file = tmp_path / "multi_arch.json"
    r_exp = runner.invoke(
        main,
        [
            "audit",
            "export",
            "--multi",
            "--archetype",
            "qa_research",
            "--format",
            "json",
            "--out",
            str(out_file),
        ],
    )
    assert r_exp.exit_code == 0, r_exp.output
    exp_doc = json.loads(out_file.read_text(encoding="utf-8"))
    assert exp_doc["scope"]["archetype"] == "qa_research"
    assert exp_doc["scope"]["session_count"] == 1


def test_default_model_first_escalation_and_harness_none_preservation(tmp_path: Path) -> None:
    """默认模型遇错后首次切强模型应计为救场；后续 None 字段不覆盖已有 hash。"""
    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    p = store.path_for(s.id)
    events = [
        {
            "type": "turn/completed",
            "turn_id": "t1",
            "harness": {
                "xsgent_version": "0.1.0",
                "harness_git_sha": "abc1234",
                "prompt_hash": "ph_keep",
                "tools_hash": "th_keep",
            },
            "timing_ms": {"wall": 1000, "active": 1000, "approval_wait": 0},
        },
        {
            "type": "turn/started",
            "turn_id": "t2",
            "model": "default-fast",
            "harness": {
                "xsgent_version": "0.1.0",
                "harness_git_sha": "abc1234",
                "prompt_hash": None,
                "tools_hash": None,
            },
        },
        {
            "type": "llm/call",
            "turn_id": "t2",
            "model": "default-fast",
            "status": "ok",
        },
        {
            "type": "tool/executed",
            "turn_id": "t2",
            "tool": "run_command",
            "status": "failed",
            "reason_code": "NONZERO_EXIT",
        },
        {"type": "session/model", "model": "strong-pro"},
    ]
    for ev in events:
        _append_event(p, ev)

    doc = build_session_audit(store, s.id)
    assert doc["outcome_and_rework"]["user_friction"]["model_escalations"] == 1
    assert doc["session"]["harness"]["prompt_hash"] == "ph_keep"
    assert doc["session"]["harness"]["tools_hash"] == "th_keep"
