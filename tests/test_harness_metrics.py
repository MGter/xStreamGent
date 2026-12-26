"""设计 0028 Phase 4：任务级 Harness 指标、护栏候选聚合与工具能力模型测试。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from xsgent.agent.session import SessionStore
from xsgent.agent.tools import Tool, ToolCapabilities, ToolContext
from xsgent.agent.verification import (
    CompletedExecution,
    VerificationContext,
    VerificationReport,
    VerificationStatus,
    VerifyArgs,
    aggregate_guard_candidates,
    make_environment,
    make_report,
    verify_commands_for_modules,
)
from xsgent.app.audit.aggregator import build_session_audit
from xsgent.app.audit.verification import aggregate_harness_metrics
from xsgent.app.verification import record_verification_run, run_project_verification


def _capability_tool(**kwargs: Any) -> Tool:
    class _Args(BaseModel):
        x: str = ""

    async def _handler(args: _Args, ctx: ToolContext) -> str:
        del args, ctx
        return "ok"

    defaults: dict[str, Any] = {
        "name": "probe",
        "description": "d",
        "args_model": _Args,
        "handler": _handler,
    }
    defaults.update(kwargs)
    return Tool(**defaults)


def test_tool_capabilities_model() -> None:
    """ToolCapabilities 区分只读/外部副作用/审批/长耗时，而不只看 read_only。"""
    reader = _capability_tool(name="read_file", read_only=True)
    assert reader.capabilities == ToolCapabilities(
        read_only=True,
        external_side_effect=False,
        requires_approval=False,
        structured_output=False,
        long_running=False,
    )
    runner = _capability_tool(name="run_command")
    assert runner.capabilities.long_running is True
    mcp_tool = _capability_tool(name="mcp__db__query", source="mcp:db", requires_approval=True)
    assert mcp_tool.capabilities.external_side_effect is True
    assert mcp_tool.capabilities.requires_approval is True
    assert mcp_tool.capabilities.to_dict()["external_side_effect"] is True


def test_aggregate_guard_candidates() -> None:
    """护栏候选按来源/分类/原因聚合，repeated 单独计数并给出高频原因排序。"""
    events: list[dict[str, Any]] = [
        {
            "type": "harness/guard_candidate",
            "source": "verifier",
            "category": "verifier",
            "reason": "missing_item",
            "recurrence": "repeated",
            "summary": "缺条目",
            "evidence_refs": ["v1"],
        },
        {
            "type": "harness/guard_candidate",
            "source": "test",
            "category": "test",
            "reason": "failed",
            "recurrence": "single",
            "summary": "测试失败",
        },
        {
            "type": "harness/guard_candidate",
            "source": "test",
            "category": "test",
            "reason": "failed",
            "recurrence": "single",
            "summary": "测试失败",
        },
        {"type": "branch/reviewed", "approve": True},
    ]
    agg = aggregate_guard_candidates(events)
    assert agg["total"] == 3
    assert agg["repeated"] == 1
    assert agg["by_source"] == {"verifier": 1, "test": 2}
    assert agg["by_reason"] == {"failed": 2, "missing_item": 1}
    assert agg["top_reasons"][0] == {"reason": "failed", "count": 2}
    assert agg["candidates"][0]["evidence_refs"] == ["v1"]


def test_aggregate_harness_metrics_unknown_when_no_samples() -> None:
    """无样本时比率为 unknown（value=None），不写成 0。"""
    metrics = aggregate_harness_metrics([])
    assert metrics["available"] is False
    reject = metrics["verifier_review"]["reject_rate"]
    assert reject["value"] is None and reject["label"] == "unknown"
    assert metrics["composition_check"]["regression_rate"]["label"] == "unknown"


def test_aggregate_harness_metrics_rates() -> None:
    """比率同时带分子/分母/置信度，覆盖 verifier、收敛、组合验证与验证报告。"""
    events: list[dict[str, Any]] = [
        {"type": "branch/reviewed", "approve": False, "invalid": False},
        {"type": "branch/reviewed", "approve": False, "invalid": False},
        {"type": "branch/reviewed", "approve": True, "invalid": False},
        {"type": "branch/reviewed", "approve": False, "invalid": True},
        {"type": "branch/review_convergence", "trigger": "same_reason_repeat"},
        {"type": "branch/review_convergence", "trigger": "diff_bloat"},
        {"type": "worktree/applied", "ok": True, "check_only": False},
        {"type": "worktree/applied", "ok": True, "check_only": False},
        {"type": "worktree/applied", "ok": True, "check_only": False},
        {"type": "worktree/composition_verified", "ok": True},
        {"type": "worktree/composition_verified", "ok": False},
        {"type": "harness/verification_report", "status": "passed"},
        {"type": "harness/verification_report", "status": "failed"},
        {"type": "harness/guard_candidate", "source": "verifier", "category": "verifier",
         "reason": "missing_item", "recurrence": "repeated"},
        {"type": "harness/guard_candidate", "source": "test", "category": "test",
         "reason": "failed", "recurrence": "single"},
    ]
    metrics = aggregate_harness_metrics(events)
    assert metrics["available"] is True
    review = metrics["verifier_review"]
    assert review["rounds"] == 4
    assert review["approved"] == 1 and review["rejected"] == 3 and review["invalid"] == 1
    assert review["reject_rate"]["value"] == 0.75
    assert review["reject_rate"]["numerator"] == 3
    assert review["reject_rate"]["denominator"] == 4
    assert review["reject_rate"]["confidence"] == "low"
    comp = metrics["composition_check"]
    assert comp["applied_worktrees"] == 3
    assert comp["attempted"] == 2 and comp["failed"] == 1
    assert comp["coverage_rate"]["value"] == round(2 / 3, 4)
    assert comp["regression_rate"]["value"] == 0.5
    reports = metrics["verification_reports"]
    assert reports["reports"] == 2 and reports["passed"] == 1
    assert reports["pass_rate"]["value"] == 0.5
    assert metrics["review_convergence"]["by_trigger"] == {
        "same_reason_repeat": 1,
        "diff_bloat": 1,
    }
    assert metrics["guard_candidate_count"] == 2
    assert metrics["repeated_candidate_rate"]["value"] == 0.5


def test_verify_commands_for_modules() -> None:
    """共享模块到验证命令的映射来自功能地图，未知模块忽略。"""
    root = Path(__file__).resolve().parents[1]
    commands = verify_commands_for_modules(root, ["agent_branch", "nope"])
    assert commands
    assert "tests/test_branch_engine.py" in commands[0]
    assert verify_commands_for_modules(root, ["nope"]) == []


class _PassAdapter:
    name = "ruff"
    level = "L1"

    def build_argv(self, args: VerifyArgs, context: VerificationContext) -> list[str]:
        del args, context
        return ["ruff", "check"]

    def parse(
        self, completed: CompletedExecution, context: VerificationContext
    ) -> VerificationReport:
        return make_report(
            self.name,
            context,
            completed,
            status=VerificationStatus.PASSED,
            summary="ruff: clean",
        )


async def test_record_verification_run_writes_session_events(tmp_path: Path) -> None:
    """验证报告摘要写入会话审计事件 harness/verification_report，且进入聚合指标。"""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")

    def executor(argv: list[str], **kwargs: object) -> CompletedExecution:
        del kwargs
        return CompletedExecution(
            argv=tuple(argv),
            cwd=str(repo),
            exit_code=0,
            stdout="[]",
            stderr="",
            duration_ms=2,
            started_at="2026-12-27T01:00:00+08:00",
            environment=make_environment(str(repo), str(repo)),
        )

    run = run_project_verification(
        repo,
        VerifyArgs(level="L1", scope="changed"),
        executor=executor,
        evidence_dir=tmp_path / "evidence",
        adapters=[_PassAdapter()],
    )
    sessions = SessionStore(tmp_path / "sessions")
    session = sessions.create(cwd=repo)
    written = record_verification_run(session, run)
    assert written and written[0]["status"] == "passed"

    events = sessions.read_events(session.id)
    report_events = [e for e in events if e.get("type") == "harness/verification_report"]
    assert report_events
    assert report_events[0]["tool"] == "ruff"
    assert report_events[0]["status"] == "passed"

    # 会话审计文档包含 harness_metrics，并统计验证报告
    audit = build_session_audit(sessions, session.id)
    assert "harness_metrics" in audit
    assert audit["harness_metrics"]["verification_reports"]["reports"] == 1
    assert audit["harness_metrics"]["verification_reports"]["pass_rate"]["value"] == 1.0


async def test_session_audit_harness_metrics_from_telemetry(tmp_path: Path) -> None:
    """branch/worktree/guard 遥测事件进入会话审计 harness_metrics。"""
    sessions = SessionStore(tmp_path / "sessions")
    session = sessions.create(cwd=tmp_path)
    session.record_telemetry("branch/reviewed", {"approve": False, "invalid": False})
    session.record_telemetry("branch/reviewed", {"approve": True, "invalid": False})
    session.record_telemetry(
        "worktree/composition_verified", {"ok": False, "exit_code": 1, "duration_ms": 5}
    )
    session.record_telemetry(
        "harness/guard_candidate",
        {
            "type": "harness/guard_candidate",
            "source": "verifier",
            "category": "verifier",
            "reason": "missing_item",
            "recurrence": "repeated",
            "summary": "x",
        },
    )
    audit = build_session_audit(sessions, session.id)
    metrics = audit["harness_metrics"]
    assert metrics["verifier_review"]["rounds"] == 2
    assert metrics["verifier_review"]["reject_rate"]["value"] == 0.5
    assert metrics["composition_check"]["attempted"] == 1
    assert metrics["composition_check"]["regression_rate"]["value"] == 1.0
    assert metrics["guard_candidate_count"] == 1
    assert len(json.dumps(metrics, ensure_ascii=False)) > 0
