"""设计 0028 验证协议数据模型的序列化与契约测试。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from xsgent.agent.verification import (
    FAILURE_STATUSES,
    VALID_GUARD_CATEGORIES,
    VALID_GUARD_SOURCES,
    VALID_VERIFICATION_STATUSES,
    Diagnostic,
    ExecutionEnvironment,
    ExecutionMetadata,
    Failure,
    GuardCandidate,
    VerificationReport,
    VerificationStatus,
    VerifyArgs,
)


def _sample_report() -> VerificationReport:
    env = ExecutionEnvironment(
        cwd="/tmp/proj",
        workspace_root="/tmp/proj",
        git_head="abc123",
        dirty=False,
        python_version="3.12.0",
        platform="Linux",
    )
    execution = ExecutionMetadata(
        command_id="vr-1",
        argv=("uv", "run", "ruff", "check", "--output-format", "json", "."),
        cwd="/tmp/proj",
        started_at="2026-12-27T01:00:00+08:00",
        duration_ms=120,
        environment=env,
        evidence_ref="out-1",
        exit_code=1,
    )
    return VerificationReport(
        report_id="vr-1",
        task_id="task-1",
        status=VerificationStatus.FAILED,
        tool="ruff",
        execution=execution,
        summary="ruff: 1 处诊断",
        diagnostics=(
            Diagnostic(file="src/a.py", line=3, column=1, rule="F401", message="unused"),
        ),
        failures=(Failure(case="tests/test_a.py::test_x", message="assert failed"),),
        next_actions=("修复 ruff 诊断后重跑 scripts/verify --level L1",),
        raw_evidence_refs=("out-1",),
        execution_scope="changed",
        affected_scope=("src/a.py",),
        display_scope="changed",
    )


def test_verification_report_roundtrip() -> None:
    """报告 to_dict/from_dict 无损往返，未知状态降级为 parse_failed。"""
    report = _sample_report()
    data = report.to_dict()
    restored = VerificationReport.from_dict(data)
    assert restored == report
    assert restored.to_compact_dict()["evidence_ref"] == "out-1"
    assert restored.to_compact_dict()["diagnostic_count"] == 1

    corrupted = dict(data)
    corrupted["status"] = "not-a-status"
    assert VerificationReport.from_dict(corrupted).status is VerificationStatus.PARSE_FAILED


def test_status_enum_closed_set() -> None:
    """状态枚举封闭，失败状态集合不包含 passed/skipped。"""
    assert {s.value for s in VerificationStatus} == VALID_VERIFICATION_STATUSES
    assert VerificationStatus.PASSED not in FAILURE_STATUSES
    assert VerificationStatus.SKIPPED not in FAILURE_STATUSES
    assert VerificationStatus.PARSE_FAILED in FAILURE_STATUSES
    assert VerificationStatus.TIMED_OUT in FAILURE_STATUSES


def test_guard_candidate_event_roundtrip() -> None:
    """护栏候选输出 harness/guard_candidate 事件结构，非法来源/分类降级。"""
    candidate = GuardCandidate(
        task_id="task-1",
        source="verifier",
        category="verifier",
        reason="missing_item",
        recurrence="repeated",
        summary="共享层变更未覆盖下游调用点",
        evidence_refs=("out-12", "worktree-7"),
        owner_module="agent.branch",
    )
    data = candidate.to_dict()
    assert data["type"] == "harness/guard_candidate"
    assert data["evidence_refs"] == ["out-12", "worktree-7"]
    assert GuardCandidate.from_dict(data) == candidate
    assert "verifier" in VALID_GUARD_SOURCES
    assert "test" in VALID_GUARD_CATEGORIES

    bad = dict(data)
    bad["source"] = "unknown-source"
    bad["category"] = "unknown-category"
    normalized = GuardCandidate.from_dict(bad)
    assert normalized.source == "test"
    assert normalized.category == "test"


def test_verify_args_validation() -> None:
    """VerifyArgs 规范化 level/scope 并拒绝非法值与越界超时。"""
    args = VerifyArgs(level="l2", scope="ALL", timeout_seconds=30)
    assert args.level == "L2"
    assert args.scope == "all"
    with pytest.raises(ValidationError):
        VerifyArgs(level="L9")
    with pytest.raises(ValidationError):
        VerifyArgs(scope="workspace")
    with pytest.raises(ValidationError):
        VerifyArgs(timeout_seconds=0)
    with pytest.raises(ValidationError):
        VerifyArgs(timeout_seconds=601)
