"""0043 运行时经济学、按比例上下文配额与审计口径回归测试。"""

from __future__ import annotations

import math

import pytest

from xsgent.agent.context_policy import (
    DEFAULT_NEW_MODEL_CONTEXT_TOKENS,
    ContextPolicyError,
    ContextRatioProfile,
    calibrate_schema_and_prompt_tokens,
    resolve_proportional_context_budget,
)
from xsgent.agent.mcp_discovery import (
    COMPACT_DEFERRED_BUILTIN_TOOLS,
    DEFERRED_BUILTIN_TOOLS,
    get_deferred_builtin_tools,
)
from xsgent.agent.permissions import PermissionState, SandboxMode
from xsgent.agent.progress_notice import LongTaskProgressTracker
from xsgent.app.audit.context_roi import analyze_llm_reliability
from xsgent.app.audit.root_cause import classify_operational_waste_tags
from xsgent.app.audit.sensors import evaluate_findings
from xsgent.app.audit.verification import evaluate_false_completions
from xsgent.prompt import permission_prompt_text


def test_a01_rolling_fold_does_not_fire_r13_hard_trim_alert() -> None:
    # 10 calls with rolling tool folding ONLY (dropped_turns=0, dropped_messages=0)
    llm_events = [
        {
            "type": "llm/call",
            "purpose": "main",
            "model": "fake-m1",
            "context_trimmed": {
                "dropped_turns": 0,
                "dropped_messages": 0,
                "shortened_tools": 4,
                "rolling_compacted_tools": 4,
                "hard_shortened_tools": 0,
                "rolling_tool_call_ids": ["a", "b", "c", "d"],
            },
        }
        for _ in range(10)
    ]
    rel = analyze_llm_reliability(llm_events)
    ct = rel["context_trimmed"]
    assert ct["definition_version"] == "context-trim-v3"
    assert ct["rolling_unique_outputs"] == 4
    assert ct["rolling_fold_exposures"] == 40
    assert ct["hard_trim_calls"] == 0
    assert ct["rolling_fold_calls"] == 10
    assert ct["shortened_tools_total"] == 40

    doc = {
        "context_and_cache": {"context_trimmed": ct},
        "tools": {},
        "commands": {},
        "extensions": {},
        "user_friction": {},
        "verification": {},
    }
    findings = evaluate_findings(doc)["findings"]
    rule_ids = {f["rule_id"] for f in findings}
    assert "R13_SILENT_CONTEXT_TRIM" not in rule_ids
    assert "R13B_ROLLING_TOOL_FOLD" in rule_ids
    r13b = next(f for f in findings if f["rule_id"] == "R13B_ROLLING_TOOL_FOLD")
    assert r13b["severity"] == "info"

    # Real hard context loss MUST fire R13_SILENT_CONTEXT_TRIM
    hard_events = [
        {
            "type": "llm/call",
            "purpose": "main",
            "model": "fake-m1",
            "context_trimmed": {"dropped_turns": 1, "dropped_messages": 2, "shortened_tools": 3},
        }
    ]
    rel_hard = analyze_llm_reliability(hard_events)
    assert rel_hard["context_trimmed"]["hard_trim_calls"] == 1
    doc_hard = {
        "context_and_cache": {"context_trimmed": rel_hard["context_trimmed"]},
        "tools": {},
        "commands": {},
        "extensions": {},
        "user_friction": {},
        "verification": {},
    }
    findings_hard = evaluate_findings(doc_hard)["findings"]
    assert any(f["rule_id"] == "R13_SILENT_CONTEXT_TRIM" for f in findings_hard)


def test_a02_non_mutation_archetype_marks_false_completion_not_applicable() -> None:
    res = evaluate_false_completions(
        events=[],
        turn_verify_states={},
        task_archetype="media_analysis",
    )
    assert res["applicable"] is False
    assert res["not_applicable_reason"] == "non_mutation_archetype"

    res_code = evaluate_false_completions(
        events=[],
        turn_verify_states={"t1": {"saw_edit": True, "verify_runs": 0, "state": "unverified"}},
        task_archetype="code_edit",
    )
    assert res_code["applicable"] is True
    assert res_code["not_applicable_reason"] is None


def test_a13_operational_waste_tags_cover_non_error_long_sessions() -> None:
    audit_doc = {
        "context_and_cache": {
            "compactions": [{"at": "t1"}, {"at": "t2"}],
            "context_trimmed": {"dropped_turns_total": 1, "dropped_messages_total": 0},
        },
        "user_friction": {"interjections": 3},
        "cancellations": {"late_count": 1},
    }
    tags = classify_operational_waste_tags(audit_doc)
    assert set(tags) == {
        "compaction_churn",
        "hard_context_loss",
        "user_interjection",
        "late_cancellation",
    }


def test_section_9_5_proportional_context_budget_resolver_matrix() -> None:
    # 1. Default new model uses decimal 256,000
    b256 = resolve_proportional_context_budget(is_new_model=True)
    assert b256.configured_window == DEFAULT_NEW_MODEL_CONTEXT_TOKENS == 256_000
    assert b256.provider_limit_known is False
    assert b256.auto_compact_tokens == int(256_000 * 0.80)
    assert b256.keep_recent_tokens == int(256_000 * 0.15)
    assert b256.feasible is True

    # 2. Smaller provider window clamps effective C
    b_clamped = resolve_proportional_context_budget(
        configured_window=256_000,
        provider_window=128_000,
        output_reserve=8_000,
    )
    assert b_clamped.effective_window == 128_000
    assert b_clamped.clamped_to_provider is True
    assert b_clamped.usable_input_cap == 120_000
    assert b_clamped.auto_compact_tokens == int(128_000 * 0.80)

    # 3. 1M provider with user 512K scales proportionally
    b512 = resolve_proportional_context_budget(
        configured_window=512_000,
        provider_window=1_000_000,
        ratio_profile=ContextRatioProfile(
            warning_pct=30.0,
            auto_compact_pct=40.0,
            keep_recent_pct=12.5,
            phase_early_pct=None,
            ordinary_early_pct=None,
        ),
    )
    assert b512.effective_window == 512_000
    assert b512.warning_tokens == int(512_000 * 0.30)
    assert b512.auto_compact_tokens == int(512_000 * 0.40)
    assert b512.keep_recent_tokens == int(512_000 * 0.125)

    # 4. Fixed prefix exceeding compaction headroom flags infeasible (prevents busy-loop)
    b_infeas = resolve_proportional_context_budget(
        configured_window=64_000,
        output_reserve=8_000,
        fixed_prefix_tokens=51_000,
    )
    assert b_infeas.feasible is False
    assert b_infeas.infeasible_reason == "fixed_prefix_leaves_insufficient_compaction_headroom"

    # 5. Rejects NaN, Inf, negative, and non-monotonic ratios
    for bad in (
        ContextRatioProfile(warning_pct=math.nan),
        ContextRatioProfile(auto_compact_pct=math.inf),
        ContextRatioProfile(warning_pct=90.0, auto_compact_pct=80.0),
        ContextRatioProfile(phase_early_pct=60.0, ordinary_early_pct=50.0),
        ContextRatioProfile(keep_recent_pct=30.0, max_keep_recent_pct=25.0),
    ):
        with pytest.raises(ContextPolicyError):
            resolve_proportional_context_budget(ratio_profile=bad)


def test_a04_estimator_calibration_splits_raw_display_and_conservative() -> None:
    est = calibrate_schema_and_prompt_tokens(
        messages_raw_tokens=10_000,
        schema_raw_tokens=40_000,
        observed_ratio=1.50,
    )
    assert est.raw_estimate == 50_000
    assert est.calibrated_display_estimate < est.raw_estimate
    assert est.calibrated_display_estimate < est.raw_estimate <= est.conservative_budget_estimate


def test_a03_compact_deferred_builtin_tools_expands_safely() -> None:
    full = get_deferred_builtin_tools("full")
    compact = get_deferred_builtin_tools("compact")
    assert full == DEFERRED_BUILTIN_TOOLS
    assert compact == COMPACT_DEFERRED_BUILTIN_TOOLS
    assert full.issubset(compact)
    assert "branch_spawn" not in compact  # virtual control plane stays exposed
    assert "lsp_definition" in compact
    assert "property_test" in compact
    # Core read/edit/shell tools are never deferred
    for core in ("read_file", "edit_file", "grep", "glob", "list_dir", "run_command"):
        assert core not in compact


def test_a06_long_task_progress_tracker_zero_llm_calls_and_reset() -> None:
    tracker = LongTaskProgressTracker(
        readonly_step_threshold=4, compaction_churn_threshold=2, cooldown_steps=3
    )
    for _ in range(3):
        assert tracker.record_step(is_readonly=True, elapsed_seconds=30.0) is None

    notice = tracker.record_step(is_readonly=True, elapsed_seconds=45.0)
    assert notice is not None
    assert notice.reason == "readonly_stall"
    assert notice.suggested_action == "summarize_checkpoint"

    # Cooldown prevents spam
    assert tracker.record_step(is_readonly=True, elapsed_seconds=50.0) is None

    # Material progress resets streak
    assert tracker.record_step(is_readonly=False, made_material_progress=True) is None
    assert tracker.readonly_steps_without_progress == 0

    # Compaction churn triggers branch delegation hint once cooldown clears
    tracker.record_compaction()
    tracker.record_compaction()
    for _ in range(3):
        tracker.record_step(is_readonly=True, elapsed_seconds=100.0)
    n2 = tracker.record_step(is_readonly=True, elapsed_seconds=200.0)
    assert n2 is not None
    assert n2.reason == "compaction_churn"
    assert n2.suggested_action == "delegate_readonly_branch"


def test_section_9_2_prompt_mentions_authorized_readonly_attachment_roots() -> None:
    state = PermissionState(sandbox=SandboxMode.WORKSPACE_WRITE)
    txt = permission_prompt_text(state, sandbox_backend=None)
    assert "session-authorized read-only attachment roots" in txt
    assert "do not bypass path denials via run_command" in txt


def test_a01_hard_shortening_without_drop_and_legacy_unknown_remain_distinct() -> None:
    events = [
        {
            "type": "llm/call",
            "context_trimmed": {
                "dropped_turns": 0,
                "dropped_messages": 0,
                "shortened_tools": 2,
                "rolling_compacted_tools": 1,
                "hard_shortened_tools": 1,
                "rolling_tool_call_ids": ["folded-id"],
            },
        },
        {"type": "llm/call", "context_trimmed": {"shortened_tools": 100}},
    ]
    ct = analyze_llm_reliability(events)["context_trimmed"]
    assert ct["hard_trim_calls"] == 1
    assert ct["hard_shortened_tools_total"] == 1
    assert ct["rolling_fold_exposures"] == 1
    assert ct["rolling_unique_outputs"] == 1
    assert ct["unknown_trim_calls"] == 1
    doc = {"context_and_cache": {"context_trimmed": ct}}
    rule_ids = {f["rule_id"] for f in evaluate_findings(doc)["findings"]}
    assert {"R13_SILENT_CONTEXT_TRIM", "R13C_LEGACY_TRIM_UNKNOWN"} <= rule_ids
    assert "R13B_ROLLING_TOOL_FOLD" not in rule_ids
