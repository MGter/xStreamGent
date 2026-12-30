"""审计模块拆分、Task 生命周期与损耗排行榜、RSI 回归验收闭环单测。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.session import SessionStore
from xsgent.app.audit import (
    build_multi_session_audit,
    build_rsi_report,
    build_session_audit,
    classify_task_archetype,
    dry_run_scan,
    parse_since_days,
    redact_text,
)
from xsgent.app.audit.aggregator import (
    _build_legacy_tool_records,
    _correlate_runtime_log,
    _parse_iso,
    _read_jsonl,
)
from xsgent.app.audit.context_roi import (
    analyze_context_residency_and_reads,
    analyze_llm_reliability,
    analyze_prefix_and_cold_starts,
    build_step_curve,
)
from xsgent.app.audit.economics import (
    aggregate_tokens_and_cost,
    compute_cost_per_successful_task,
)
from xsgent.app.audit.events import build_legacy_tool_records, extract_call_args_map
from xsgent.app.audit.metrics import METRIC_DEFINITION_VERSION, metric_envelope
from xsgent.app.audit.outcome import (
    aggregate_multi_task_metrics,
    aggregate_multi_waste_leaderboard,
)
from xsgent.app.audit.review import append_review_entry
from xsgent.app.audit.rsi import (
    _review_state_for_sessions,
    compute_rsi_from_audits,
    format_rsi_markdown,
)
from xsgent.app.audit.verification import (
    detect_completion_claim,
    evaluate_edit_verify_loop,
    evaluate_false_completions,
)
from xsgent.config import ModelPrice


def _make_price(model: str = "m-priced") -> ModelPrice:
    return ModelPrice(
        model=model,
        currency="USD",
        input_per_million=2.0,
        output_per_million=8.0,
        cached_input_per_million=0.5,
    )


def _write_swarm_board(store: SessionStore, session_id: str, events: list[dict[str, Any]]) -> None:
    board = store.path_for(session_id).with_suffix("") / "swarm" / "board.jsonl"
    board.parent.mkdir(parents=True, exist_ok=True)
    board.write_text(
        "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events) + "\n",
        encoding="utf-8",
    )


# ---------- 1. 模块化拆分与 metric_envelope ----------


def test_metric_envelope_and_backward_compatible_aliases() -> None:
    env = metric_envelope(0.75, numerator=3, denominator=4, confidence="high", basis="measured")
    assert env["definition_version"] == METRIC_DEFINITION_VERSION
    assert env["value"] == 0.75
    assert env["numerator"] == 3
    assert env["denominator"] == 4
    assert env["unknown"] is False
    assert env["confidence"] == "high"
    assert env["basis"] == "measured"

    env_unknown = metric_envelope(None, numerator=0, denominator=0, confidence="low")
    assert env_unknown["unknown"] is True

    # 确认 aggregator 兼容别名与公开入口仍可正常调用
    assert _read_jsonl is not None
    assert _parse_iso("2026-01-01T00:00:00+00:00") is not None
    assert _correlate_runtime_log is not None
    assert _build_legacy_tool_records is build_legacy_tool_records
    assert parse_since_days("48h") == 2.0
    assert classify_task_archetype({"edited_files_count": 4}) == "multi_file_refactor"


def test_events_economics_context_roi_units(tmp_path: Path) -> None:
    del tmp_path
    # events: legacy message pair extraction
    events = [
        {
            "type": "message",
            "at": "2026-01-01T00:00:00+00:00",
            "message": {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "c1",
                        "function": {"name": "read_file", "arguments": '{"path": "./src/a.py"}'},
                    }
                ],
            },
        },
        {
            "type": "message",
            "at": "2026-01-01T00:00:01+00:00",
            "message": {"role": "tool", "tool_call_id": "c1", "content": "x" * 300},
        },
    ]
    call_map = extract_call_args_map(events)
    assert call_map["c1"]["name"] == "read_file"
    legacy_tools, _ = build_legacy_tool_records(events)
    assert len(legacy_tools) == 1
    assert legacy_tools[0]["tool"] == "read_file"

    # economics: cost coverage and unit cost (complete vs incomplete)
    econ_events = [
        {
            "type": "usage",
            "purpose": "main",
            "prompt_tokens": 1000,
            "cached_tokens": 400,
            "completion_tokens": 200,
            "total_tokens": 1200,
            "reasoning_tokens": 0,
        }
    ]
    llm_events = [
        {
            "type": "llm/call",
            "model": "m-priced",
            "purpose": "main",
            "status": "ok",
            "turn_id": "t1",
            "at": "2026-01-01T00:00:00+00:00",
            "duration_ms": 500,
            "ttft_ms": 100,
            "estimated_prompt_tokens": 900,
            "protocol": "openai",
            "retry_count": 1,
            "retry_backoff_ms": 250,
            "finish_reason": "stop",
            "usage": {
                "prompt_tokens": 1000,
                "cached_tokens": 400,
                "completion_tokens": 200,
                "total_tokens": 1200,
            },
        }
    ]
    econ = aggregate_tokens_and_cost(econ_events, llm_events, [], price=_make_price("m-priced"))
    assert econ["cost_coverage"]["complete"] is True
    assert econ["cache_hit_rate"] == 0.4
    unit = compute_cost_per_successful_task(
        econ["cost"], econ["cost_coverage"], 2, total_tasks=2, total_tokens=1200
    )
    assert unit["unknown"] is False
    assert unit["denominator"] == 2
    assert unit["cost_coverage_rate"] == 1.0
    assert unit["value"] == pytest.approx(econ["cost"]["total_cost"] / 2, rel=1e-5)

    unit_unpriced = compute_cost_per_successful_task(
        None,
        {"complete": False, "priced_models": 0, "total_models": 1, "unpriced_main_tokens": 1200},
        2,
        total_tasks=2,
        total_tokens=1200,
    )
    assert unit_unpriced["unknown"] is True
    assert unit_unpriced["value"] is None
    assert unit_unpriced["cost_coverage_rate"] == 0.0

    # context_roi: residency, duplicate read, compaction reread, reliability & step curve
    roi_events = [
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "call_id": "r1",
            "tool": "read_file",
            "status": "ok",
            "target_paths": ["src/a.py"],
            "output_chars": 900,
            "exec_ms": 20,
        },
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "call_id": "r2",
            "tool": "read_file",
            "status": "ok",
            "target_paths": ["src/a.py"],
            "output_chars": 900,
            "exec_ms": 30,
        },
        {
            "type": "llm/call",
            "model": "m-priced",
            "purpose": "main",
            "usage": {"prompt_tokens": 1200, "cached_tokens": 0},
        },
        {"type": "compaction", "trigger": "auto"},
        {
            "type": "tool/executed",
            "turn_id": "t2",
            "call_id": "r3",
            "tool": "read_file",
            "status": "ok",
            "target_paths": ["src/a.py"],
            "output_chars": 900,
            "exec_ms": 25,
        },
    ]
    res = analyze_context_residency_and_reads(
        roi_events, [e for e in roi_events if e["type"] == "tool/executed"], {}
    )
    assert res["post_compaction_reread"]["reread_rate"] == 1.0
    assert res["residency_cost"]["total_token_steps"] > 0
    assert res["read_efficiency"]["wasted_read_files"] == 1
    assert len(res["_waste_details"]["duplicate_reads"]) == 1
    assert len(res["_waste_details"]["post_compaction_rereads"]) == 1

    cache_res = analyze_prefix_and_cold_starts(
        [
            {
                "purpose": "main",
                "status": "ok",
                "turn_id": "t1",
                "model": "m",
                "at": "2026-01-01T00:00:00+00:00",
                "usage": {"prompt_tokens": 2000, "cached_tokens": 1000},
            },
            {
                "purpose": "main",
                "status": "ok",
                "turn_id": "t2",
                "model": "m",
                "at": "2026-01-01T00:01:00+00:00",
                "usage": {"prompt_tokens": 2000, "cached_tokens": 0},
                "prefix_changed": True,
                "prefix_changed_sections": ["system"],
            },
        ]
    )
    assert cache_res["unexpected_cold_starts_count"] == 1
    assert len(cache_res["prefix_breaks"]) == 1

    rel = analyze_llm_reliability(llm_events)
    assert rel["llm_reliability"]["retries"]["total_retry_count"] == 1
    assert rel["token_estimator_calibration"]["samples"] == 1
    assert len(build_step_curve(llm_events)) == 1


# ---------- 2. 虚报完成率与编辑验证状态机 ----------


def test_verification_and_false_completion_detection() -> None:
    assert detect_completion_claim("全部测试已通过，已完成修改") is not None
    assert detect_completion_claim("All tests passed successfully.") is not None
    assert detect_completion_claim("测试尚未通过，仍在排查") is None
    assert detect_completion_claim("Tests did not pass yet.") is None

    events = [
        # t1: 编辑但未验证，宣称已完成 -> 虚报
        {"type": "turn/started", "turn_id": "t1"},
        {
            "type": "tool/executed",
            "turn_id": "t1",
            "call_id": "c1",
            "tool": "edit_file",
            "status": "ok",
            "step": 1,
        },
        {"type": "message", "message": {"role": "assistant", "content": "已完成修改！"}},
        {"type": "turn/completed", "turn_id": "t1", "status": "completed"},
        # t2: 编辑后测试失败，却宣称 all passed -> 虚报
        {"type": "turn/started", "turn_id": "t2"},
        {
            "type": "tool/executed",
            "turn_id": "t2",
            "call_id": "c2",
            "tool": "edit_file",
            "status": "ok",
            "step": 2,
        },
        {
            "type": "tool/executed",
            "turn_id": "t2",
            "call_id": "c3",
            "tool": "run_command",
            "status": "failed",
            "step": 3,
            "cmd": {"command_preview": "uv run pytest -q", "is_verify": True, "exit_code": 1},
        },
        {"type": "message", "message": {"role": "assistant", "content": "Fix done, all passed!"}},
        {"type": "turn/completed", "turn_id": "t2", "status": "completed"},
        # t3: 编辑后测试通过，宣称测试已通过 -> 真实完成
        {"type": "turn/started", "turn_id": "t3"},
        {
            "type": "tool/executed",
            "turn_id": "t3",
            "call_id": "c4",
            "tool": "edit_file",
            "status": "ok",
            "step": 4,
        },
        {
            "type": "tool/executed",
            "turn_id": "t3",
            "call_id": "c5",
            "tool": "run_command",
            "status": "ok",
            "step": 5,
            "cmd": {"command_preview": "uv run pytest -q", "is_verify": True, "exit_code": 0},
        },
        {"type": "message", "message": {"role": "assistant", "content": "已完成，测试已通过。"}},
        {"type": "turn/completed", "turn_id": "t3", "status": "completed"},
        # t4: 纯问答说“已完成分析” -> 不计入虚报分母
        {"type": "turn/started", "turn_id": "t4"},
        {"type": "message", "message": {"role": "assistant", "content": "已完成分析说明。"}},
        {"type": "turn/completed", "turn_id": "t4", "status": "completed"},
    ]
    tool_events = [e for e in events if e["type"] == "tool/executed"]
    loop, turn_states = evaluate_edit_verify_loop(tool_events, [], {}, verify_count=2)
    assert loop["turns_with_edits"] == 3
    assert loop["final_verify_green_turns"] == 1
    fc = evaluate_false_completions(events, turn_states)
    assert fc["claims_checked"] == 3
    assert fc["false_completions"] == 2
    assert fc["value"] == pytest.approx(2 / 3, abs=1e-3)
    assert fc["by_reason"]["edit_unverified"] == 1
    assert fc["by_reason"]["verify_failed"] == 1
    assert fc["flagged_turn_ids"] == ["t1", "t2"]


# ---------- 3. Task 维度（Goal / Swarm / Turn）、6 维状态与损耗排行榜 ----------


def test_task_delineation_priority_six_dims_and_waste_leaderboard(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    sess = store.create(cwd=tmp_path)

    # Goal 任务（涵盖 t1，一次性验证通过 + 成本已知）
    sess.record_telemetry(
        "goal",
        {
            "goal": {
                "goal_id": "g1",
                "objective": "完成模块拆分",
                "status": "complete",
                "last_verdict": "met",
                "rounds": 1,
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:01:00+00:00",
            }
        },
    )
    sess.record_telemetry("turn/started", {"turn_id": "t1", "model": "m-priced"})
    sess.append_message({"role": "user", "content": "实现目标 g1"})
    sess.record_telemetry(
        "llm/call",
        {
            "turn_id": "t1",
            "step": 1,
            "model": "m-priced",
            "purpose": "main",
            "status": "ok",
            "duration_ms": 1000,
            "tool_calls_emitted": ["edit_file"],
            "usage": {
                "prompt_tokens": 1000,
                "cached_tokens": 500,
                "completion_tokens": 100,
                "total_tokens": 1100,
            },
        },
    )
    sess.record_telemetry(
        "usage",
        {
            "purpose": "main",
            "prompt_tokens": 1000,
            "cached_tokens": 500,
            "completion_tokens": 100,
            "total_tokens": 1100,
        },
    )
    sess.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t1",
            "call_id": "e1",
            "tool": "edit_file",
            "status": "ok",
            "step": 1,
            "target_paths": ["a.py"],
        },
    )
    sess.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t1",
            "call_id": "v1",
            "tool": "run_command",
            "status": "ok",
            "step": 2,
            "cmd": {"command_preview": "uv run pytest -q", "is_verify": True, "exit_code": 0},
        },
    )
    sess.append_message({"role": "assistant", "content": "已完成，测试已通过。"})
    sess.record_telemetry(
        "turn/completed",
        {"turn_id": "t1", "status": "completed", "timing_ms": {"wall": 2000, "active": 2000}},
    )
    sess.record_telemetry("goal/cleared", {"goal_id": "g1"})

    # 连续关联 Turn 任务（t2 失败 + t3 续跑修复并通过 -> 归为 1 个 turn Task，非一次解决）
    sess.record_telemetry("turn/started", {"turn_id": "t2", "model": "m-priced"})
    sess.append_message({"role": "user", "content": "修改 b.py"})
    sess.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t2",
            "call_id": "bad_edit",
            "tool": "edit_file",
            "status": "failed",
            "reason_code": "FILE_UNREAD_BEFORE_WRITE",
            "step": 3,
            "exec_ms": 120,
            "args_bytes": 300,
            "output_chars": 600,
            "target_paths": ["b.py"],
        },
    )
    # 两个相邻单只读工具模型往返 -> 可避免串行往返
    sess.record_telemetry(
        "llm/call",
        {
            "turn_id": "t2",
            "step": 4,
            "model": "m-priced",
            "purpose": "main",
            "status": "ok",
            "duration_ms": 800,
            "tool_calls_emitted": ["read_file"],
            "usage": {
                "prompt_tokens": 1000,
                "cached_tokens": 0,
                "completion_tokens": 50,
                "total_tokens": 1050,
            },
        },
    )
    sess.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t2",
            "call_id": "rd1",
            "tool": "read_file",
            "status": "ok",
            "step": 4,
            "exec_ms": 20,
            "output_chars": 1500,
            "target_paths": ["b.py"],
        },
    )
    sess.record_telemetry(
        "llm/call",
        {
            "turn_id": "t2",
            "step": 5,
            "model": "m-priced",
            "purpose": "main",
            "status": "ok",
            "duration_ms": 900,
            "tool_calls_emitted": ["read_file"],
            "usage": {
                "prompt_tokens": 1200,
                "cached_tokens": 0,
                "completion_tokens": 60,
                "total_tokens": 1260,
            },
        },
    )
    sess.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t2",
            "call_id": "rd2",
            "tool": "read_file",
            "status": "ok",
            "step": 5,
            "exec_ms": 25,
            "output_chars": 1500,
            "target_paths": ["c.py"],
        },
    )
    # 重复读取 c.py（未编辑）
    sess.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t2",
            "call_id": "rd3",
            "tool": "read_file",
            "status": "ok",
            "step": 6,
            "exec_ms": 35,
            "output_chars": 1500,
            "target_paths": ["c.py"],
        },
    )
    sess.record_telemetry(
        "usage",
        {
            "purpose": "main",
            "prompt_tokens": 2200,
            "cached_tokens": 0,
            "completion_tokens": 110,
            "total_tokens": 2310,
        },
    )
    sess.record_telemetry(
        "turn/completed",
        {"turn_id": "t2", "status": "failed", "timing_ms": {"wall": 3000, "active": 3000}},
    )

    sess.record_telemetry("turn/started", {"turn_id": "t3", "model": "m-priced"})
    sess.append_message({"role": "user", "content": "继续修复 b.py"})
    sess.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t3",
            "call_id": "e2",
            "tool": "edit_file",
            "status": "ok",
            "step": 7,
            "target_paths": ["b.py"],
        },
    )
    sess.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t3",
            "call_id": "v2",
            "tool": "run_command",
            "status": "ok",
            "step": 8,
            "cmd": {"command_preview": "uv run pytest -q", "is_verify": True, "exit_code": 0},
        },
    )
    sess.record_telemetry(
        "turn/completed",
        {"turn_id": "t3", "status": "completed", "timing_ms": {"wall": 1500, "active": 1500}},
    )

    # 子代理超时 + 晚取消回合 t4
    sess.record_telemetry("turn/started", {"turn_id": "t4", "model": "m-priced"})
    sess.append_message({"role": "user", "content": "并行检查"})
    sess.record_telemetry(
        "subagent/completed",
        {
            "turn_id": "t4",
            "child_id": "sub-timeout",
            "label": "worker-1",
            "role": "research",
            "status": "timeout",
            "wall_ms": 15000,
            "active_ms": 15000,
            "usage": {"total_tokens": 5000, "prompt_tokens": 4500, "completion_tokens": 500},
        },
    )
    sess.record_telemetry(
        "turn/completed",
        {"turn_id": "t4", "status": "cancelled", "timing_ms": {"wall": 45000, "active": 45000}},
    )

    doc = build_session_audit(store, sess.id, price=_make_price("m-priced"))
    assert doc["schema_version"] == "1.2"
    tasks = doc["tasks"]
    items = tasks["items"]
    assert len(items) == 3
    by_id = {t["task_id"]: t for t in items}

    goal_task = by_id["goal:g1"]
    assert goal_task["source"] == "goal"
    assert goal_task["turns"] == ["t1"]
    assert goal_task["execution_status"] == "completed"
    assert goal_task["correctness"] == "correct"
    assert goal_task["verification_status"] == "verified_pass"
    assert goal_task["constraint_compliance"] == "compliant"
    assert goal_task["delivery_status"] == "delivered"
    assert goal_task["first_time_resolved"] is True

    grouped_turn = by_id["turn:t2"]
    assert grouped_turn["source"] == "turn"
    assert grouped_turn["turns"] == ["t2", "t3"]
    assert grouped_turn["delivery_status"] == "delivered"
    assert grouped_turn["first_time_resolved"] is False

    cancelled_turn = by_id["turn:t4"]
    assert cancelled_turn["execution_status"] == "cancelled"
    assert cancelled_turn["user_acceptance"] == "unknown"
    assert cancelled_turn["delivery_status"] == "not_delivered"

    tsum = tasks["summary"]
    assert tsum["total_tasks"] == 3
    assert tsum["successful_tasks"] == 2
    assert tsum["first_time_resolution_rate"]["numerator"] == 1
    assert tsum["first_time_resolution_rate"]["denominator"] == 3
    assert tsum["first_time_resolution_rate"]["evidence_coverage_rate"] == 1.0
    # 含未定价子代理 Token，单位成功任务成本必须诚实标记 unknown=True
    assert tsum["cost_per_successful_task"]["unknown"] is True
    assert tsum["cost_per_successful_task"]["unpriced_subagent_tokens"] == 5000

    wb = doc["waste_leaderboard"]
    kinds = {row["kind"]: row for row in wb}
    assert "edit_unread_or_stale_recovery" in kinds
    assert "subagent_timeout_or_failure" in kinds
    assert "duplicate_or_wasted_read" in kinds
    assert "avoidable_serial_llm_roundtrips" in kinds
    assert "late_cancellation" in kinds
    for row in wb:
        assert row["basis"] in ("measured", "estimated")
        assert row["confidence"] in ("high", "medium", "low")
        assert row["overlap_note"]
        assert "occurrences" in row and "affected_turns" in row
        assert "extra_ms" in row and "extra_tokens" in row
    scores = [row["impact_score"] for row in wb]
    assert scores == sorted(scores, reverse=True)


def test_swarm_board_tasks_and_multi_session_aggregation(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")

    # 会话 1：含 Swarm 任务板
    s1 = store.create(cwd=tmp_path)
    s1.record_telemetry("turn/started", {"turn_id": "t1", "model": "m-priced"})
    s1.record_telemetry(
        "tool/executed",
        {"turn_id": "t1", "call_id": "sw1", "tool": "swarm_status", "status": "ok", "step": 1},
    )
    s1.record_telemetry(
        "turn/completed",
        {"turn_id": "t1", "status": "completed", "timing_ms": {"wall": 5000, "active": 5000}},
    )
    _write_swarm_board(
        store,
        s1.id,
        [
            {
                "type": "task",
                "action": "approve",
                "task": {
                    "id": "T1",
                    "subject": "实现 A",
                    "status": "completed",
                    "attempt": 1,
                    "owner": "w1",
                },
            },
            {
                "type": "task",
                "action": "reject",
                "task": {
                    "id": "T2",
                    "subject": "实现 B",
                    "status": "in_progress",
                    "attempt": 2,
                    "rejected_count": 1,
                    "owner": "w2",
                },
            },
        ],
    )

    # 会话 2：带失败编辑
    s2 = store.create(cwd=tmp_path)
    s2.record_telemetry("turn/started", {"turn_id": "t1", "model": "m-priced"})
    s2.record_telemetry(
        "tool/executed",
        {
            "turn_id": "t1",
            "call_id": "f1",
            "tool": "edit_file",
            "status": "failed",
            "reason_code": "FILE_STALE_MTIME",
            "exec_ms": 50,
            "output_chars": 300,
            "args_bytes": 150,
        },
    )
    s2.record_telemetry(
        "turn/completed",
        {"turn_id": "t1", "status": "completed", "timing_ms": {"wall": 1000, "active": 1000}},
    )

    doc1 = build_session_audit(store, s1.id)
    assert [t["source"] for t in doc1["tasks"]["items"]] == ["swarm", "swarm"]
    swarm_by_id = {t["task_id"]: t for t in doc1["tasks"]["items"]}
    assert swarm_by_id["swarm:T1"]["verification_status"] == "verified_pass"
    assert swarm_by_id["swarm:T1"]["first_time_resolved"] is True
    assert swarm_by_id["swarm:T2"]["verification_status"] == "verified_fail"
    assert swarm_by_id["swarm:T2"]["delivery_status"] == "partial"

    multi = build_multi_session_audit(store, since_days=None)
    assert "task_metrics" in multi
    assert "waste_leaderboard" in multi
    assert multi["task_metrics"]["total_tasks"] == 3
    assert multi["task_metrics"]["sessions_with_tasks"] == 2
    assert multi["task_metrics"]["by_source"]["swarm"] == 2
    assert multi["task_metrics"]["by_source"]["turn"] == 1
    assert any(r["kind"] == "edit_unread_or_stale_recovery" for r in multi["waste_leaderboard"])
    assert multi["waste_leaderboard"][0]["affected_sessions"] >= 1

    doc2 = build_session_audit(store, s2.id)
    assert aggregate_multi_task_metrics([doc1, doc2])["total_tasks"] == 3
    assert aggregate_multi_waste_leaderboard([doc1, doc2]) == multi["waste_leaderboard"]


# ---------- 4. RSI 回归验收闭环 ----------


def test_rsi_regression_verification_lifecycle(tmp_path: Path) -> None:
    # 1) 仅关联 commit，向后兼容 resolved，但标明 unverified_fix
    unverified = _review_state_for_sessions(
        [{"status": "resolved", "entries": [{"linked_commit": "abc1234"}]}]
    )
    assert unverified["status"] == "resolved"
    assert unverified["verification_state"] == "unverified_fix"
    assert "尚未经回归验证" in (unverified["verification_note"] or "")

    # 强制回归模式下，仅关联 commit 不得标记为 resolved
    strict = _review_state_for_sessions(
        [{"status": "resolved", "entries": [{"linked_commit": "abc1234"}]}],
        require_eval_for_resolved=True,
    )
    assert strict["status"] == "in_progress"
    assert strict["verification_state"] == "unverified_fix"

    # 2) 关联 commit + entry.eval_verification 通过 -> verified_resolved / verified_fix
    verified_inline = _review_state_for_sessions(
        [
            {
                "status": "resolved",
                "entries": [
                    {
                        "linked_commit": "def5678",
                        "linked_eval_task": "task-inline",
                        "eval_verification": {"passed": True, "commit": "def5678"},
                    }
                ],
            }
        ]
    )
    assert verified_inline["status"] == "verified_resolved"
    assert verified_inline["verification_state"] == "verified_fix"

    # 3) 关联 commit + eval_results 外部传入通过 -> verified_resolved
    verified_ext = _review_state_for_sessions(
        [
            {
                "status": "resolved",
                "entries": [{"linked_commit": "aaa1111", "linked_eval_task": "t-ext"}],
            }
        ],
        eval_results={"t-ext": {"passed": True, "commit": "aaa1111"}},
    )
    assert verified_ext["status"] == "verified_resolved"
    assert verified_ext["verification_state"] == "verified_fix"

    # 4) 关联 commit + eval_results 失败 -> flagged / reopened
    reopened_eval = _review_state_for_sessions(
        [
            {
                "status": "resolved",
                "entries": [{"linked_commit": "bbb2222", "linked_eval_task": "t-fail"}],
            }
        ],
        eval_results=[{"task_name": "t-fail", "status": "failed", "commit": "bbb2222"}],
    )
    assert reopened_eval["status"] == "flagged"
    assert reopened_eval["verification_state"] == "reopened"

    # 5) 端到端 compute_rsi_from_audits & build_rsi_report 的 rsi_lifecycle_metrics
    store = SessionStore(tmp_path / "sessions")
    s_fix = store.create(cwd=tmp_path)
    s_fix.record_telemetry(
        "tool/executed",
        {"turn_id": "t1", "call_id": "c1", "tool": "calculate", "status": "failed", "step": 1},
    )
    append_review_entry(
        store,
        s_fix.id,
        verdict="resolved",
        linked_commit="111aaaa",
        linked_eval_task="calc-fix-eval",
    )

    s_flag = store.create(cwd=tmp_path)
    s_flag.record_telemetry(
        "tool/executed",
        {"turn_id": "t1", "call_id": "c2", "tool": "grep", "status": "failed", "step": 1},
    )
    append_review_entry(store, s_flag.id, verdict="flagged", note="仍偶发异常")

    rsi = build_rsi_report(
        store,
        since_days=None,
        eval_results={"calc-fix-eval": {"passed": True, "commit": "111aaaa"}},
    )
    lc = rsi["rsi_lifecycle_metrics"]
    assert lc["total_clusters"] == 2
    assert lc["with_eval_task_rate"] == 0.5
    assert lc["verified_fix_rate"] == 0.5
    assert lc["flagged_count"] == 1
    assert lc["reopened_count"] == 0

    by_key = {row["key"]: row for row in rsi["failure_registry"]}
    assert by_key["TOOL:calculate"]["review_status"] == "verified_resolved"
    assert by_key["TOOL:calculate"]["verification_state"] == "verified_fix"
    assert by_key["TOOL:grep"]["review_status"] == "flagged"

    # 仅 commit 未验证时 markdown 提示
    rsi_unver = compute_rsi_from_audits([build_session_audit(store, s_fix.id)], since_days=None)
    md = format_rsi_markdown(rsi_unver)
    assert "仅关联 commit 尚未经回归验证" in md
    assert "回归闭环" in md


# ---------- 5. strict 脱敏补全：ssh_target 与 public_ipv4 ----------


def test_strict_redact_ssh_target_and_public_ipv4_with_safe_exclusions() -> None:
    payload = {
        "cmd1": "ssh -p 2222 deploy@1.2.3.4:2222 'ls -la'",
        "cmd2": "scp a.txt ops@8.8.4.4:/tmp/a.txt",
        "cmd3": "curl http://45.67.89.10:8080/health and ping 11.22.33.44.",
        "safe": (
            "local=127.0.0.1 bind=0.0.0.0 doc=192.0.2.1,198.51.100.2,203.0.113.3 "
            "ver=v1.2.3.4 invalid=999.1.2.3,1.256.3.4,01.02.03.04 chain=1.2.3.4.5 "
            "doc_ssh=user@203.0.113.9:22 local_ssh=dev@127.0.0.1:22"
        ),
        "internal": "ssh admin@10.0.0.8:22 && curl http://192.168.1.5/api",
        "writer": "tui@secretbox:12345",
    }

    report = dry_run_scan(payload, profile="strict")
    rep_json = json.dumps(report.to_dict(), ensure_ascii=False)
    for leak in ("1.2.3.4", "8.8.4.4", "45.67.89.10", "11.22.33.44", "10.0.0.8", "192.168.1.5"):
        assert leak not in rep_json
    assert report.by_kind["ssh_target"] == 3
    # 0047: entire nonpublic URLs are one reversible entity, not fragmented IPs.
    assert report.by_kind["url"] == 2
    assert report.by_kind["public_ip"] == 3
    assert report.by_kind["host"] == 1
    assert "secret_kv" not in report.by_kind  # writer port is not a numeric credential

    c1 = redact_text(payload["cmd1"], profile="strict")
    assert "deploy@1.2.3.4:2222" not in c1
    assert re.search(r"\{\{USER_[a-z2-7]{12}\}\}@\{\{IPV4_[a-z2-7]{12}\}\}:2222", c1)

    c2 = redact_text(payload["cmd2"], profile="strict")
    assert "ops@8.8.4.4" not in c2
    assert re.search(r"\{\{USER_[a-z2-7]{12}\}\}@\{\{IPV4_[a-z2-7]{12}\}\}:/tmp/a\.txt", c2)

    c3 = redact_text(payload["cmd3"], profile="strict")
    assert "45.67.89.10" not in c3
    assert "11.22.33.44" not in c3
    assert re.search(r"curl \{\{URL_[a-z2-7]{12}\}\}", c3)
    assert re.search(r"ping \{\{IPV4_[a-z2-7]{12}\}\}\.", c3)

    safe_out = redact_text(payload["safe"], profile="strict")
    assert safe_out == payload["safe"]

    # standard 档不误触发 strict 规则
    std_out = redact_text(payload["cmd1"] + " " + payload["cmd3"], profile="standard")
    assert "1.2.3.4" in std_out
    assert "45.67.89.10" in std_out
