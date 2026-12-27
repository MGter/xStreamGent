"""设计 0030 B3（P1-4）：根因频次榜、成本榜、失败恢复归因与口径版本。"""

from __future__ import annotations

from typing import Any

from xsgent.app.audit.outcome import compute_waste_leaderboard
from xsgent.app.audit.root_cause import (
    DEFINITION_VERSION,
    argv_fingerprint,
    build_cost_leaderboard,
    build_root_cause_board,
    command_failure_identity,
    compare_definition_versions,
)
from xsgent.app.audit.rsi import compute_rsi_from_audits
from xsgent.app.audit.sensors import evaluate_findings


def _audit(
    sid: str,
    *,
    commands: list[dict[str, Any]] | None = None,
    timeline: list[dict[str, Any]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "session": {
            "id": sid,
            "xsgent_version": "0.23.0",
            "model": "m1",
            "permission_final": "auto/never",
            "cwd": "/repo",
        },
        "commands": {"records": commands or []},
        "timeline": timeline or [],
        "tools": {"by_tool": []},
        "outcome_and_rework": {},
        "context_and_cache": {},
        "subagents": {},
        "skills": {},
        "diagnostics": {"findings": []},
        **extra,
    }


def _cmd(
    *,
    turn: str,
    call: str,
    argv: list[str],
    status: str = "failed",
    error: str = "E AssertionError: boom",
    exit_code: int = 1,
    reason: str = "NONZERO_EXIT",
    preview: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "turn_id": turn,
        "call_id": call,
        "command_prefix": "pytest",
        "command_preview": preview or " ".join(argv),
        "argv": argv,
        "status": status,
        "reason_code": reason,
        "exit_code": exit_code,
        "error_line": error,
        "model": "m1",
        **extra,
    }


def test_root_cause_board_dedup_symptoms_duplicate_and_recovery() -> None:
    """同事件去重并保留多症状；同前缀不同 argv 不算重复；恢复/尝试/未归因分开。"""
    audit_a = _audit(
        "s1",
        commands=[
            _cmd(
                turn="t1",
                call="c1",
                argv=["pytest", "-q"],
                symptoms=["ASSERT"],
                file_versions={"a.py": "v1"},
            ),
            _cmd(
                turn="t1",
                call="c2",
                argv=["pytest", "tests/test_x.py"],
                symptoms=["OTHER"],
                file_versions={"a.py": "v1"},
            ),
            # 与 c1 同 argv/签名/版本/环境：真重复（同签名不同事件）
            _cmd(
                turn="t2",
                call="c3",
                argv=["pytest", "-q"],
                symptoms=["DUPLICATE"],
                file_versions={"a.py": "v1"},
            ),
        ],
        timeline=[
            {
                "kind": "tool",
                "label": "run_command",
                "tool": "run_command",
                "turn_id": "t1",
                "call_id": "c1",
                "status": "failed",
                "reason_code": "CMD_FAIL",
            },
            {
                "kind": "tool",
                "label": "edit_file",
                "tool": "edit_file",
                "turn_id": "t1",
                "call_id": "e1",
                "status": "ok",
                "paths": ["a.py"],
            },
        ],
    )
    recovered_audit = _audit(
        "s2",
        commands=[
            _cmd(turn="t1", call="c9", argv=["pytest", "-q"], error="E recovered"),
            _cmd(
                turn="t2",
                call="c10",
                argv=["pytest", "-q"],
                status="ok",
                exit_code=0,
                error="E recovered",
            ),
        ],
    )
    unattributed_audit = _audit(
        "s3",
        commands=[_cmd(turn="t1", call="c20", argv=["pytest", "-q"], error="E different")],
    )
    rows = build_root_cause_board([audit_a, recovered_audit, unattributed_audit])
    by_case = {row["signature"]["error_line"]: row for row in rows}
    boom = by_case["E AssertionError: boom"]
    assert boom["definition_version"] == DEFINITION_VERSION
    assert boom["occurrences"] == 3  # c1 命令+时间线合并为 1，加 c2/c3
    assert boom["duplicate_occurrences"] == 1  # 仅 c3 与 c1 同完整身份
    assert "ASSERT" in boom["symptoms"] and "OTHER" in boom["symptoms"]
    assert "NONZERO_EXIT" in boom["symptoms"] and "CMD_FAIL" in boom["symptoms"]
    assert boom["symptom_count"] == len(boom["symptoms"])
    assert boom["argv_fingerprints"] == sorted(
        {argv_fingerprint(audit_a["commands"]["records"][i]) for i in range(3)}
    )
    assert boom["related_file_versions"]
    assert boom["environments"]
    # c1/c2/c3 均因后续相关编辑/不同失败算恢复尝试（c3 后无事件 -> 未归因）
    assert boom["recovery_attribution"]["unattributed"] >= 1
    assert boom["recovered_occurrences"] == 0
    different = by_case["E different"]
    assert different["recovered_occurrences"] == 0
    assert different["recovery_attribution"]["unattributed"] == 1
    recovered = by_case["E recovered"]
    assert recovered["recovered_occurrences"] == 1
    assert recovered["recovery_attribution"]["recovered"] == 1

    # 单会话无证据失败标未归因
    only = build_root_cause_board([unattributed_audit])[0]
    assert only["unattributed_occurrences"] == 1
    assert only["recovery_attribution"]["unattributed"] == 1
    # 原始身份：不同 argv 同前缀同签名不是重复
    id1 = command_failure_identity(audit_a, audit_a["commands"]["records"][0])
    id2 = command_failure_identity(audit_a, audit_a["commands"]["records"][1])
    assert id1["signature_fingerprint"] == id2["signature_fingerprint"]
    assert id1["duplicate_key"] != id2["duplicate_key"]


def test_sensors_r02_requires_same_argv_and_signature() -> None:
    """R02 保留原规则 ID，但同前缀不同 argv/错误签名不再误判连续重复。"""
    different = _audit(
        "s1",
        commands=[
            _cmd(turn="t1", call="c1", argv=["pytest", "-q"], error="E one"),
            _cmd(turn="t1", call="c2", argv=["pytest", "tests/a.py"], error="E two"),
            _cmd(turn="t1", call="c3", argv=["pytest", "tests/b.py"], error="E three"),
        ],
    )
    findings_diff = evaluate_findings(different)["findings"]
    assert not any(f["rule_id"] == "R02_CMD_RETRY_LOOP" for f in findings_diff)
    same = _audit(
        "s1",
        commands=[
            _cmd(turn="t1", call="c1", argv=["pytest", "-q"]),
            _cmd(turn="t1", call="c2", argv=["pytest", "-q"]),
            _cmd(turn="t1", call="c3", argv=["pytest", "-q"]),
        ],
    )
    findings_same = evaluate_findings(same)["findings"]
    assert any(f["rule_id"] == "R02_CMD_RETRY_LOOP" for f in findings_same)


def test_outcome_waste_dedup_and_command_retry_identity() -> None:
    """编辑失败按 turn+call_id 去重；命令连续重试需同 argv/签名/版本。"""
    tool_events = [
        {
            "tool": "edit_file",
            "reason_code": "EDIT_NOT_FOUND",
            "turn_id": "t1",
            "call_id": "e1",
            "exec_ms": 10,
        },
        {
            "tool": "edit_file",
            "reason_code": "EDIT_NOT_UNIQUE",
            "turn_id": "t1",
            "call_id": "e1",
            "exec_ms": 10,
        },
    ]
    cmd_records = [
        _cmd(turn="t1", call="c1", argv=["pytest", "-q"], status="timeout"),
        _cmd(turn="t1", call="c2", argv=["pytest", "tests/a.py"]),
    ]
    items = compute_waste_leaderboard(
        tool_events=tool_events,
        llm_events=[],
        turn_events=[],
        sub_tree=[],
        cmd_records=cmd_records,
        read_waste_details={},
        call_args_by_id={},
    )
    by_kind = {item["kind"]: item for item in items}
    assert by_kind["edit_unread_or_stale_recovery"]["occurrences"] == 1
    # 超时 1 次；后续不同 argv 失败不计为同签名连续重试
    assert by_kind["command_timeout_or_retry"]["occurrences"] == 1
    cmd_same = compute_waste_leaderboard(
        tool_events=[],
        llm_events=[],
        turn_events=[],
        sub_tree=[],
        cmd_records=[
            _cmd(turn="t1", call="c1", argv=["pytest", "-q"], status="timeout"),
            _cmd(turn="t1", call="c2", argv=["pytest", "-q"]),
        ],
        read_waste_details={},
        call_args_by_id={},
    )
    assert {i["kind"]: i for i in cmd_same}["command_timeout_or_retry"]["occurrences"] == 2


def test_cost_leaderboard_pagination_dedup_views_and_no_estimates() -> None:
    """逻辑请求去重、主/次因分列、分页、视图互斥求和、字符估算不入账。"""
    requests = [
        {
            "request_id": "r1",
            "session_id": "s1",
            "task_id": "root1",
            "usage": {
                "prompt_tokens": 100,
                "cached_tokens": 40,
                "completion_tokens": 20,
                "reasoning_tokens": 5,
            },
            "duration_ms": 1000,
            "primary_cause": "rc:1",
            "secondary_causes": ["rc:2"],
            "evidence_refs": ["ref1"],
            "char_estimate": 9999,
        },
        {  # 同逻辑请求 ID 重复出现，不得重复计费/计 Token
            "request_id": "r1",
            "session_id": "s1",
            "task_id": "root1",
            "usage": {"prompt_tokens": 100, "cached_tokens": 40, "completion_tokens": 20},
            "duration_ms": 1000,
            "primary_cause": "rc:1",
            "evidence_refs": ["ref1"],
        },
        {
            "request_id": "r2",
            "session_id": "s1",
            "task_id": "child1",
            "parent_task_id": "root1",
            "usage": {"prompt_tokens": 50, "cached_tokens": 0, "completion_tokens": 10},
            "duration_ms": 500,
            "primary_cause": "rc:1",
            "evidence_refs": ["ref2"],
        },
        {
            "request_id": "r3",
            "session_id": "s1",
            "task_id": "root2",
            "usage": {},
            "estimated_tokens": 5000,
            "chars": 12345,
            "duration_ms": 200,
            "primary_cause": "rc:3",
        },
        {
            "request_id": "r4",
            "session_id": "s1",
            "task_id": "root3",
            "usage": {"prompt_tokens": 80, "cached_tokens": 20, "completion_tokens": 30},
            "duration_ms": 400,
            "primary_cause": "rc:4",
        },
    ]
    # 只提供逻辑请求，不依赖 audit 文档
    board = build_cost_leaderboard([], logical_requests=requests, page=1, page_size=2)
    assert board["definition_version"] == DEFINITION_VERSION
    assert board["deduplicated_requests"] == 1
    assert board["views_mutually_exclusive"] is True
    assert board["character_estimate_excluded"] is True
    assert board["total"] == 3 and board["total_pages"] == 2
    assert board["has_more"] is True and board["next_page"] == 2
    assert [row["primary_cause"] for row in board["items"]] == ["rc:1", "rc:4"]
    rc1 = board["items"][0]
    assert rc1["requests"] == 2  # r1 去重后 + r2
    assert rc1["uncached_input_tokens"] == 110  # 60 + 50
    assert rc1["output_tokens"] == 30
    assert rc1["duration_ms_total"] == 1500
    assert rc1["affected_tasks"] == 1  # root1 含 child1
    assert rc1["secondary_causes"] == [{"cause": "rc:2", "requests": 1}]
    assert rc1["evidence_quality"]["basis"] == "measured"
    assert rc1["reusable"] is True and rc1["reuse_status"] == "reusable"
    assert rc1["character_estimate_excluded"] is True
    assert board["items"][1]["reuse_status"] == "not_reusable"
    totals = board["totals"]
    assert totals["requests"] == 4
    assert totals["uncached_input_tokens"] == 170
    assert totals["output_tokens"] == 60
    assert totals["duration_ms_total"] == 2100
    assert totals["child_requests_included"] == 1
    assert totals["unmeasured_requests"] == 1
    assert totals["estimate_only_excluded"] == 1
    assert totals["affected_tasks"] == 3

    page2 = build_cost_leaderboard([], logical_requests=requests, page=2, page_size=2)
    assert [row["primary_cause"] for row in page2["items"]] == ["rc:3"]
    r3 = page2["items"][0]
    assert r3["uncached_input_tokens"] == 0 and r3["output_tokens"] == 0
    assert r3["evidence_quality"]["basis"] == "unknown"
    assert r3["reusable"] is False
    assert page2["has_more"] is False and page2["next_page"] is None

    child_view = build_cost_leaderboard(
        [], logical_requests=requests, page=1, page_size=10, view="child_details"
    )
    rc1_rows = [row for row in child_view["items"] if row["primary_cause"] == "rc:1"]
    by_task = {row["task_id"]: row for row in rc1_rows}
    assert by_task["root1"]["uncached_input_tokens"] == 60
    assert by_task["root1"]["output_tokens"] == 20
    assert by_task["child1"]["uncached_input_tokens"] == 50
    assert by_task["child1"]["output_tokens"] == 10
    assert child_view["totals"]["uncached_input_tokens"] == totals["uncached_input_tokens"]

    root_only = build_cost_leaderboard(
        [], logical_requests=requests, page=1, page_size=10, view="root_only"
    )
    assert root_only["totals"]["excluded_child_requests"] == 1
    assert root_only["totals"]["requests"] == 3
    assert root_only["totals"]["uncached_input_tokens"] == 120  # 170 - 50


def test_rsi_report_integration_and_definition_version_trend_break() -> None:
    """RSI 报告保留历史 R75/R18 规则 ID，同时输出新榜与口径版本。"""
    audit = _audit(
        "s1",
        commands=[_cmd(turn="t1", call="c1", argv=["pytest", "-q"])],
        context_and_cache={"context_trimmed": {"calls_trimmed": 2}},
    )
    audit["diagnostics"] = {
        "findings": [
            {
                "rule_id": "R11_TOOL_OUTPUT_BLOAT",
                "rsi_class": "C-filter",
                "severity": "medium",
                "count": 1,
                "summary": "大输出",
                "suggested_fix": "分页",
                "evidence_refs": ["r1"],
            },
            {
                "rule_id": "R18_USER_STEERING_FRICTION",
                "rsi_class": "B-prompt",
                "severity": "medium",
                "count": 2,
                "summary": "插话摩擦",
                "suggested_fix": "澄清",
                "evidence_refs": ["r2"],
            },
        ]
    }
    audit["outcome_and_rework"] = {"user_friction": {"interjections": 2}}
    report = compute_rsi_from_audits(
        [audit],
        since_days=None,
        logical_requests=[
            {
                "request_id": "r1",
                "session_id": "s1",
                "task_id": "t1",
                "usage": {"prompt_tokens": 10, "cached_tokens": 0, "completion_tokens": 5},
                "duration_ms": 100,
                "primary_cause": "rc:1",
                "evidence_refs": ["ref"],
            }
        ],
    )
    assert report["definition_version"] == DEFINITION_VERSION
    assert report["rsi_lifecycle_metrics"]["definition_version"] == DEFINITION_VERSION
    assert report["trend_comparability"]["policy"] == "break_on_definition_version_change"
    assert report["root_cause_board"]
    assert report["root_cause_board"][0]["definition_version"] == DEFINITION_VERSION
    assert report["cost_leaderboard"]["definition_version"] == DEFINITION_VERSION
    assert report["cost_leaderboard"]["items"][0]["uncached_input_tokens"] == 10
    rule_ids = {item["rule_id"] for item in report["failure_registry"]}
    assert "R11_TOOL_OUTPUT_BLOAT" in rule_ids
    assert "R18_USER_STEERING_FRICTION" in rule_ids
    assert compare_definition_versions("v1", "v1")["comparable"] is True
    broken = compare_definition_versions("v1", "v2")
    assert broken["comparable"] is False
    assert broken["reason"] == "definition_version_changed"
