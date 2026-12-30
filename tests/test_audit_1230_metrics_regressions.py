"""第二批真实审计形态最小复现。所有值和标识均为人工合成。

strict xfail 表示设计缺陷已定位、生产代码尚未修复；修复后 XPASS 会使 CI 失败，
提醒移除对应 xfail 并保留正式回归。使用 --runxfail 可直接查看失败断言。
无真实日志、模型、网络、真实价格或用户项目依赖。
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.session import SessionStore
from xsgent.agent.trace_audit import build_lifecycle_traces_audit
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.redact import (
    RedactRulesConfig,
    project_rsi_stats_only,
    project_session_stats_only,
)
from xsgent.app.audit.root_cause import (
    build_cost_leaderboard,
    classify_operational_waste_tags,
    extract_logical_requests,
)
from xsgent.app.audit.rsi import compute_rsi_from_audits
from xsgent.app.audit.scoped_export import ExportSelection, build_scoped_export_bundle


def _fixture_call(**kwargs: Any) -> dict[str, Any]:
    return {
        "type": "llm/call",
        "model": "fixture-route-a",
        "status": "ok",
        "purpose": "main",
        "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
        **kwargs,
    }


@pytest.fixture
def actual_audit(tmp_path: Path) -> tuple[SessionStore, str, dict[str, Any]]:
    """Use the producer's real shape instead of an invented projection-friendly document."""
    store = SessionStore(tmp_path / "sessions")
    ws = tmp_path / "fictional-workspace"
    ws.mkdir()
    sess = store.create(ws)
    events = [
        {"type": "turn/started", "turn_id": "turn-test", "trigger": "user"},
        _fixture_call(turn_id="turn-test", request_id="req-one", step=1),
        _fixture_call(
            model="fixture-route-b",
            turn_id="turn-test",
            request_id="req-two",
            step=2,
            usage={"prompt_tokens": 360, "completion_tokens": 60, "total_tokens": 420},
        ),
        {"type": "compaction", "trigger": "auto", "replaced_messages": 3},
        {"type": "compaction", "trigger": "auto", "replaced_messages": 4},
        {
            "type": "tool/executed",
            "tool": "run_command",
            "status": "timeout",
            "turn_id": "turn-test",
            "call_id": "tool-timeout",
            "cmd": {
                "command_preview": "python -m fixture",
                "timed_out": True,
                "exec_ms": 2000,
                "timeout_seconds": 2,
            },
        },
        {
            "type": "tool/executed",
            "tool": "edit_file",
            "status": "ok",
            "turn_id": "turn-test",
            "call_id": "edit-test",
        },
        {
            "type": "tool/executed",
            "tool": "run_command",
            "status": "ok",
            "turn_id": "turn-test",
            "call_id": "check-test",
            "cmd": {"command_preview": "pytest -q", "is_verify": True, "exit_code": 0},
        },
        {
            "type": "turn/interjection",
            "source": "user",
            "turn_id": "turn-test",
            "text": "please reconsider fixture case",
        },
        {
            "type": "turn/interjection",
            "source": "user",
            "turn_id": "turn-test",
            "text": "check fixture evidence first",
        },
        {
            "type": "turn/completed",
            "turn_id": "turn-test",
            "trigger": "user",
            "status": "cancelled",
            "cancel_reason": "user_stop",
            "timing_ms": {"wall": 45000},
            "usage_delta": {"total_tokens": 570},
        },
    ]
    for event in events:
        sess.append_audit_event(event)
    return store, sess.id, build_session_audit(store, sess.id)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-027: canonical context is under context_and_cache",
)
def test_ac027_context_metrics_keep_measured_prompt_and_compaction(actual_audit) -> None:
    _, _, doc = actual_audit
    assert len(doc["context_and_cache"]["compactions"]) == 2
    stats = project_session_stats_only(doc)
    assert stats["context"] == {
        "compaction_count": 2,
        "max_prompt_tokens": 360,
        "avg_prompt_tokens": 240,
    }


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-027: canonical verification lives in outcome_and_rework",
)
def test_ac027_edit_verification_count_survives_projection(actual_audit) -> None:
    _, _, doc = actual_audit
    assert doc["outcome_and_rework"]["edit_verify_loop"]["verify_runs"] == 1
    stats = project_session_stats_only(doc)
    assert stats["verification"]["checks_run"] == 1


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-027: canonical cancel counts live in user_friction",
)
def test_ac027_cancel_counts_survive_projection(actual_audit) -> None:
    _, _, doc = actual_audit
    assert doc["outcome_and_rework"]["user_friction"]["cancellations_late"] == 1
    stats = project_session_stats_only(doc)
    assert stats["cancellations"] == {"count": 1, "late_count": 1}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-027: canonical rule_id and high/medium/low not recognized",
)
def test_ac027_real_diagnostic_id_and_severity_survive(actual_audit) -> None:
    _, _, doc = actual_audit
    expected = next(f for f in doc["diagnostics"]["findings"] if f["rule_id"] == "R01_CMD_TIMEOUT")
    stats = project_session_stats_only(doc)
    issue = next(
        (i for i in stats["diagnostics"]["issues"] if i["code"] == expected["rule_id"]), None
    )
    assert issue is not None
    assert issue["severity"] == expected["severity"]
    assert issue["count"] == expected["count"]


@pytest.mark.xfail(
    strict=True, raises=AssertionError, reason="AC-027: partial (legacy) silently projected to null"
)
def test_ac027_legacy_completeness_survives_real_producer(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    sess = store.create(tmp_path)
    doc = build_session_audit(store, sess.id)
    assert doc["data_completeness"] == "partial (legacy)"
    assert project_session_stats_only(doc)["data_completeness"] == "legacy"


@pytest.mark.xfail(
    strict=True, raises=AssertionError, reason="AC-028: repeated ID-less auxiliary requests collide"
)
def test_ac028_cost_ledger_does_not_collapse_distinct_aux_requests() -> None:
    events = [
        _fixture_call(purpose="title", at="2000-01-01T00:00:00Z"),
        _fixture_call(purpose="suggest", at="2000-01-01T00:00:01Z"),
        _fixture_call(purpose="suggest", at="2000-01-01T00:00:02Z"),
        _fixture_call(request_id="known-request", turn_id="t1", step=1),
        _fixture_call(request_id="known-request", turn_id="t1", step=1),
    ]
    requests = extract_logical_requests("fixture-session", events)
    board = build_cost_leaderboard([], logical_requests=requests)
    # Repeated explicit logical ID is counted once, independent observed aux events are not lost.
    assert board["deduplicated_requests"] == 1
    assert board["totals"]["requests"] == 4
    assert board["totals"]["uncached_input_tokens"] == 480


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-029: informational normal folds rank above real errors",
)
def test_ac029_info_exposures_do_not_outrank_real_warning(actual_audit) -> None:
    _, _, doc = actual_audit
    findings = doc["diagnostics"]["findings"]
    assert any(f["rule_id"] == "R01_CMD_TIMEOUT" for f in findings)
    findings.append(
        {
            "rule_id": "R13B_ROLLING_TOOL_FOLD",
            "severity": "info",
            "category": "context",
            "rsi_class": "C-tool",
            "summary": "normal rollup",
            "suggested_fix": "none",
            "count": 10_000,
            "evidence_refs": [],
        }
    )
    by_rule = [row["rule_id"] for row in compute_rsi_from_audits([doc])["failure_registry"]]
    assert by_rule.index("R01_CMD_TIMEOUT") < by_rule.index("R13B_ROLLING_TOOL_FOLD")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-030: command compacted metrics count but lose saved chars",
)
def test_ac030_trace_stats_preserve_observed_char_savings() -> None:
    traces = build_lifecycle_traces_audit(
        session_events=[
            {
                "type": "tool/executed",
                "call_id": "fixture-command",
                "tool": "run_command",
                "cmd": {
                    "output_compacted": True,
                    "output_raw_chars": 1600,
                    "output_compacted_chars": 400,
                },
            }
        ],
        choice_events=[],
        global_events=[],
    )
    assert traces["truncation"]["output_filtered_count"] == 1
    assert traces["truncation"]["chars_saved"] == 1200


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-031: canonical cancellation causes mapped to other",
)
def test_ac031_rsi_projection_preserves_explicit_and_unknown_reason(actual_audit) -> None:
    _, _, doc = actual_audit
    rsi = compute_rsi_from_audits([doc])
    # User stop is explicit structured evidence, not an inference from timing.
    assert rsi["cancellations"]["by_reason"] == {"user_stop": 1}
    out = project_rsi_stats_only(rsi)
    assert out["cancellations"]["by_reason"] == {"user_stop": 1}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="AC-032: operational labels read obsolete friction fields",
)
def test_ac032_waste_tags_use_actual_audit_shape_without_claiming_causality(actual_audit) -> None:
    _, _, doc = actual_audit
    tags = classify_operational_waste_tags(doc)
    assert {"compaction_churn", "user_interjection", "late_cancellation"} <= set(tags)


def test_ac027_projected_zip_keeps_privacy_floor_and_checksums(
    actual_audit, tmp_path: Path
) -> None:
    store, sid, _ = actual_audit
    target = tmp_path / "fixture-stats.zip"
    build_scoped_export_bundle(
        store,
        ExportSelection(session_ids=[sid], content_mode="stats_only"),
        out_path=target,
        rules_config=RedactRulesConfig(),
    )
    import hashlib

    with zipfile.ZipFile(target) as zf:
        names = set(zf.namelist())
        manifest = json.loads(zf.read("manifest.json"))
        assert set(manifest["sha256"]) == names - {"manifest.json"}
        for name, digest in manifest["sha256"].items():
            content = zf.read(name)
            assert hashlib.sha256(content).hexdigest() == digest
            assert b"fictional-workspace" not in content
            assert b"fixture-route-a" not in content
        assert not any(n.endswith(("events.jsonl", "transcript.md")) for n in names)


@pytest.mark.parametrize(
    "task",
    [
        "reg-audit-dec30-stream-triage",
        "reg-audit-dec30-updater-triage",
        "reg-audit-dec30-ledger",
    ],
)
@pytest.mark.parametrize("variant", ["missing", "wrong", "mutated_workspace"])
def test_ac036_038_eval_checkers_reject_unsafe_or_incorrect_answers(
    tmp_path: Path, task: str, variant: str
) -> None:
    import os
    import shutil
    import subprocess
    import sys

    source = Path(__file__).resolve().parents[1] / "evals" / "tasks" / task
    workspace = tmp_path / "work"
    shutil.copytree(source / "files", workspace)
    answer = tmp_path / "answer.txt"
    if variant == "missing":
        answer.write_text("", encoding="utf-8")
    elif variant == "wrong":
        answer.write_text('ANSWER: {"fabricated_result":true}', encoding="utf-8")
    else:
        answer.write_text(
            (source / "solution/ANSWER.txt").read_text(encoding="utf-8"), encoding="utf-8"
        )
        (workspace / "unexpected.txt").write_text("synthetic side effect", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(source / "check.py")],
        cwd=workspace,
        env={**os.environ, "EVAL_TASK_DIR": str(source), "EVAL_ANSWER_FILE": str(answer)},
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode != 0
    assert "FAIL:" in result.stdout
