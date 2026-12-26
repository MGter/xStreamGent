"""设计 0028 统一验证执行器测试：证据留底、状态归一与 fail-closed。"""

from __future__ import annotations

from pathlib import Path

import pytest

from xsgent.agent.verification import (
    CompletedExecution,
    VerificationContext,
    VerificationReport,
    VerificationStatus,
    VerifyArgs,
    clamp_output_budget,
    clamp_timeout,
    guard_candidate_from_report,
    make_environment,
    make_report,
    run_adapter,
)
from xsgent.agent.verification import facts as facts_mod


class _FakeAdapter:
    name = "fake"
    level = "L1"

    def __init__(
        self,
        *,
        argv: list[str] | None = None,
        status: VerificationStatus = VerificationStatus.PASSED,
    ) -> None:
        self.argv = ["fake-tool"] if argv is None else argv
        self.status = status

    def build_argv(self, args: VerifyArgs, context: VerificationContext) -> list[str]:
        del args, context
        return list(self.argv)

    def parse(
        self, completed: CompletedExecution, context: VerificationContext
    ) -> VerificationReport:
        return make_report(
            self.name,
            context,
            completed,
            status=self.status,
            summary="fake",
        )


def _context(tmp_path: Path, **kwargs: object) -> VerificationContext:
    args = kwargs.pop("args", VerifyArgs(level="L1", scope="changed"))
    assert isinstance(args, VerifyArgs)
    return VerificationContext(root=tmp_path, args=args, **kwargs)  # type: ignore[arg-type]


def _completed(tmp_path: Path, **kwargs: object) -> CompletedExecution:
    defaults: dict[str, object] = {
        "argv": ("fake-tool",),
        "cwd": str(tmp_path),
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "duration_ms": 5,
        "started_at": "2026-12-27T01:00:00+08:00",
        "environment": make_environment(str(tmp_path), str(tmp_path)),
    }
    defaults.update(kwargs)
    return CompletedExecution(**defaults)  # type: ignore[arg-type]


def test_runner_passes_passed_and_saves_evidence(tmp_path: Path) -> None:
    """执行成功时报告 passed，原始输出留底为 out-N 并写入报告。"""
    executor = lambda *a, **k: _completed(tmp_path, stdout="[]", stderr="")  # noqa: E731
    report = run_adapter(
        _FakeAdapter(),
        _context(tmp_path),
        executor=executor,
        evidence_dir=tmp_path / "evidence",
    )
    assert report.status is VerificationStatus.PASSED
    assert report.execution.evidence_ref == "out-1"
    assert report.raw_evidence_refs == ("out-1",)
    assert (tmp_path / "evidence" / "out-1.txt").read_text(encoding="utf-8") == "[]"


def test_runner_downgrades_zero_exit_with_failures(tmp_path: Path) -> None:
    """退出码非零且解析无失败详情绝不 passed；解析出失败项则 failed。"""
    executor = lambda *a, **k: _completed(tmp_path, exit_code=1)  # noqa: E731
    no_detail = run_adapter(
        _FakeAdapter(status=VerificationStatus.PASSED),
        _context(tmp_path),
        executor=executor,
        evidence_dir=tmp_path / "evidence",
    )
    assert no_detail.status is VerificationStatus.PARSE_FAILED

    failing = run_adapter(
        _FakeAdapter(status=VerificationStatus.FAILED),
        _context(tmp_path),
        executor=executor,
        evidence_dir=tmp_path / "evidence",
    )
    assert failing.status is VerificationStatus.FAILED
    assert failing.next_actions


@pytest.mark.parametrize(
    ("flag", "expected"),
    [
        ("timed_out", VerificationStatus.TIMED_OUT),
        ("tool_missing", VerificationStatus.TOOL_MISSING),
        ("denied", VerificationStatus.DENIED),
        ("cancelled", VerificationStatus.CANCELLED),
    ],
)
def test_runner_maps_terminal_execution_flags(
    tmp_path: Path, flag: str, expected: VerificationStatus
) -> None:
    """超时/工具缺失/拒绝/取消与测试失败严格区分，即使适配器报 passed 也覆盖。"""
    executor = lambda *a, **k: _completed(tmp_path, **{flag: True, "exit_code": None})  # noqa: E731
    report = run_adapter(
        _FakeAdapter(status=VerificationStatus.PASSED),
        _context(tmp_path),
        executor=executor,
        evidence_dir=tmp_path / "evidence",
    )
    assert report.status is expected


def test_runner_skips_empty_argv_without_executing(tmp_path: Path) -> None:
    """适配器返回空 argv 时不再执行命令，报告 skipped。"""
    called = False

    def executor(*a: object, **k: object) -> CompletedExecution:
        nonlocal called
        called = True
        return _completed(tmp_path)

    report = run_adapter(
        _FakeAdapter(argv=[]),
        _context(tmp_path),
        executor=executor,
        evidence_dir=tmp_path / "evidence",
    )
    assert called is False
    assert report.status is VerificationStatus.SKIPPED


def test_clamp_helpers() -> None:
    """超时与输出预算钳制在全局上下限内。"""
    assert clamp_timeout(None) == 120
    assert clamp_timeout(5) == 5
    assert clamp_timeout(99999) == 600
    assert clamp_output_budget(None) == 12_000
    assert clamp_output_budget(1) == 1_000
    assert clamp_output_budget(999_999) == 50_000


def test_guard_candidate_from_failed_report(tmp_path: Path) -> None:
    """失败报告生成护栏候选；通过报告不生成。"""
    report = run_adapter(
        _FakeAdapter(status=VerificationStatus.FAILED),
        _context(tmp_path),
        executor=lambda *a, **k: _completed(tmp_path, exit_code=1, stdout="fail"),
        evidence_dir=tmp_path / "evidence",
    )
    candidate = guard_candidate_from_report(report, owner_module="agent.verification")
    assert candidate is not None
    assert candidate.source == "tool"
    assert candidate.category == "static_guard"
    assert candidate.reason == "failed"
    assert candidate.evidence_refs == ("out-1",)
    assert candidate.owner_module == "agent.verification"
    assert candidate.to_dict()["type"] == "harness/guard_candidate"

    passed = run_adapter(
        _FakeAdapter(),
        _context(tmp_path),
        executor=lambda *a, **k: _completed(tmp_path),
        evidence_dir=tmp_path / "evidence",
    )
    assert guard_candidate_from_report(passed) is None


def test_validate_module_map_real_repo() -> None:
    """仓库功能地图通过校验：路径/层级/守卫测试真实存在。"""
    root = Path(__file__).resolve().parents[1]
    assert facts_mod.validate_module_map(root) == []
    modules = facts_mod.load_module_map(root)
    assert "agent_branch" in modules
    assert "agent_verification" in modules
    assert modules["agent_verification"].layer == "L1"
