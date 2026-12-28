"""工具链层（阶段 1「可信反馈」）测试：C1–C7 契约与基线/证据/适配器/注册单元测试。

故障注入全部确定性：用 :class:`ScriptedRunner` 返回预置原始结果，或用固定夹具输出，
不依赖真实超时、网络或本机安装的 ruff/pyright/pytest。
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic import ValidationError

from xsgent.agent.result_tools import load_spill, register_result_tools
from xsgent.agent.toolchain import contract as contract_types
from xsgent.agent.toolchain.adapters import (
    ADAPTER_SPECS,
    build_pyright_argv,
    build_pytest_argv,
    build_ruff_argv,
    detect_adapters,
    parse_pyright_output,
    parse_pytest_output,
    parse_ruff_output,
)
from xsgent.agent.toolchain.baseline import (
    BaselineEntry,
    build_comparability,
    comparability_key,
    compute_delta,
    config_fingerprint,
    load_baseline,
    save_baseline,
    workspace_identity,
)
from xsgent.agent.toolchain.contract import (
    Coverage,
    DiagnosticIssue,
    ExecutionState,
    IssueChange,
    Verdict,
    normalize_execution_result,
    render_execution_result,
)
from xsgent.agent.toolchain.facade import (
    DiagnoseRequest,
    VerifyRequest,
    run_diagnose,
    run_verify,
)
from xsgent.agent.toolchain.runner import ExecSpec, RawExecution, SandboxedRunner
from xsgent.agent.toolchain.tools import (
    DiagnoseArgs,
    VerifyArgs,
    register_toolchain_tools,
)
from xsgent.agent.tools import ToolContext, ToolRegistry, build_default_registry

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "execution" / "v2"
VERSIONS = {"ruff": "ruff 0.17.8", "pyright": "pyright 1.1.380", "pytest": "pytest 9.2.0"}
REF_RE = re.compile(r"out-\d+")


def fixture_text(name: str) -> str:
    """读取 execution/v2 夹具原文。"""
    return (FIXTURES / name).read_text(encoding="utf-8")


def raw(
    stdout: str = "",
    *,
    exit_code: int | None = 0,
    stderr: str = "",
    timed_out: bool = False,
    missing: bool = False,
    denied: bool = False,
    error: str | None = None,
) -> RawExecution:
    """构造预置的执行层原始结果。"""
    return RawExecution(
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        missing=missing,
        denied=denied,
        error=error,
    )


class ScriptedRunner:
    """确定性执行器：按检查名或来源返回预置 RawExecution，不启动真实进程。"""

    def __init__(
        self,
        responses: dict[str, RawExecution],
        versions: dict[str, str] | None = None,
    ) -> None:
        self.responses = responses
        self.versions = versions or {}
        self.calls: list[ExecSpec] = []

    async def run(self, spec: ExecSpec, context: ToolContext) -> RawExecution:
        del context
        self.calls.append(spec)
        response = self.responses.get(spec.name)
        if response is None:
            response = self.responses.get(spec.source)
        if response is None:
            raise AssertionError(f"未预置检查结果：{spec.name}")
        return replace(response, argv=list(spec.argv))

    async def probe_version(
        self, name: str, prefix: Sequence[str], context: ToolContext
    ) -> str | None:
        del prefix, context
        return self.versions.get(name)


def make_project(tmp_path: Path, *, with_pytest_dir: bool = False) -> Path:
    """建立带 ruff/pyright 配置的临时项目。"""
    root = tmp_path / "proj"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[tool.ruff]\nline-length = 100\n\n[tool.pyright]\ntypeCheckingMode = "standard"\n',
        encoding="utf-8",
    )
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("import os\n\nvalue = 1\n", encoding="utf-8")
    (root / "src" / "other.py").write_text('x: int = 1\n\ny = "s"\n', encoding="utf-8")
    if with_pytest_dir:
        (root / "tests").mkdir()
        (root / "tests" / "test_calc.py").write_text(
            "def test_add():\n    assert 1\n", encoding="utf-8"
        )
    return root.resolve()


def make_context(root: Path, tmp_path: Path) -> ToolContext:
    """为项目创建带会话留底目录的工具上下文。"""
    return ToolContext(root=root, spill_dir=tmp_path / "session")


def lookup_factory(missing: set[str] | None = None) -> Callable[[str], list[str] | None]:
    """构造命令查找器：指定工具模拟缺失，其余返回假路径。"""
    missing_names = missing or set()

    def lookup(name: str) -> list[str] | None:
        if name in missing_names:
            return None
        return [f"/fake/bin/{name}"]

    return lookup


# ---------------------------------------------------------------------------
# C1–C7：设计 0024 §4.1 契约判定表
# ---------------------------------------------------------------------------


async def test_c1_all_checks_completed_without_issues_is_clean(tmp_path: Path) -> None:
    """C1：必要检查全部完成且零问题 -> 已完成，未发现问题。"""
    root = make_project(tmp_path)
    ctx = make_context(root, tmp_path)
    runner = ScriptedRunner(
        {
            "ruff:changed_files": raw(fixture_text("ruff_clean.json")),
            "pyright:project": raw(fixture_text("pyright_clean.json")),
        }
    )
    result = await run_diagnose(
        DiagnoseRequest(),
        ctx,
        runner=runner,
        command_lookup=lookup_factory(),
        versions=VERSIONS,
        changed_files_override=["src/app.py"],
    )
    assert result.contract == "execution-result-v2"
    assert result.execution is ExecutionState.COMPLETED
    assert result.coverage is Coverage.COMPLETE
    assert result.verdict is Verdict.CLEAN
    assert result.checked == ["ruff:changed_files", "pyright:project"]
    assert result.counts.total == 0
    assert result.inconsistent is False
    assert result.incomplete_checks() == []
    assert result.evidence_ref is not None
    assert REF_RE.fullmatch(result.evidence_ref) is not None
    rendered = render_execution_result(result, detail="summary")
    assert "结论：clean — 已完成，未发现问题" in rendered


async def test_c2_timeout_with_empty_issues_is_unknown_not_clean(tmp_path: Path) -> None:
    """C2：工具超时且诊断列表为空 -> 已超时，结论未知（不是通过）。

    验收分两层：契约测试必须通过（系统正确识别超时），而那次业务检查本身仍未通过。
    """
    root = make_project(tmp_path)
    ctx = make_context(root, tmp_path)
    runner = ScriptedRunner(
        {
            "ruff:changed_files": raw(fixture_text("ruff_clean.json")),
            # 超时且没有任何输出：列表为空，但绝不能推导出 clean
            "pyright:project": raw("", exit_code=None, timed_out=True),
        }
    )
    result = await run_diagnose(
        DiagnoseRequest(),
        ctx,
        runner=runner,
        command_lookup=lookup_factory(),
        versions=VERSIONS,
        changed_files_override=["src/app.py"],
    )

    # 第一层验收：契约测试通过——四维度都正确表达“超时 + 未覆盖 + 未知”
    contract_test_passed = (
        result.execution is ExecutionState.TIMEOUT
        and result.coverage is Coverage.PARTIAL
        and result.verdict is Verdict.UNKNOWN
        and result.counts.total == 0
        and result.incomplete_checks()[0].error_kind == "timeout"
    )
    # 第二层验收：发生超时的那次业务检查仍然没有通过
    business_check_passed = result.verdict is Verdict.CLEAN

    assert contract_test_passed, "系统未能正确识别超时"
    assert business_check_passed is False, "超时检查被误判为通过"

    assert result.checked == ["ruff:changed_files", "pyright:project"]
    rendered = render_execution_result(result, detail="summary")
    assert "pyright:project（超时）" in rendered
    assert "结论：unknown" in rendered
    assert "结论未知" in rendered
    assert "已完成，未发现问题" not in rendered


async def test_c3_found_issue_plus_timeout_keeps_issue_and_marks_incomplete(tmp_path: Path) -> None:
    """C3：一个工具已发现问题、另一个超时 -> 保留已知错误并标明未完成。"""
    root = make_project(tmp_path)
    ctx = make_context(root, tmp_path)
    runner = ScriptedRunner(
        {
            "ruff:changed_files": raw(fixture_text("ruff_issue.json"), exit_code=1),
            "pyright:project": raw("", exit_code=None, timed_out=True),
        }
    )
    result = await run_diagnose(
        DiagnoseRequest(),
        ctx,
        runner=runner,
        command_lookup=lookup_factory(),
        versions=VERSIONS,
        changed_files_override=["src/app.py"],
    )
    assert result.verdict is Verdict.ISSUES_FOUND
    assert result.execution is ExecutionState.TIMEOUT
    assert result.coverage is Coverage.PARTIAL
    assert result.counts.total == 1
    assert len(result.issues) == 1
    issue = result.issues[0]
    assert isinstance(issue, DiagnosticIssue)
    assert issue.source == "ruff" and issue.rule == "F401" and issue.file == "src/app.py"
    assert issue.in_changed_files is True
    assert [check.error_kind for check in result.incomplete_checks()] == ["timeout"]
    assert any("另有 1 项检查未完成，结论不完整" in note for note in result.notes)
    rendered = render_execution_result(result, detail="summary")
    assert "已发现 1 项问题；另有检查未完成：pyright:project（超时），结论不完整" in rendered
    assert "F401" in rendered


async def test_c4_exit_zero_with_reported_pytest_failure_marks_inconsistent(tmp_path: Path) -> None:
    """C4：进程退出码 0 但输出明确报告测试失败 -> 展示失败用例并标记状态不一致。"""
    root = make_project(tmp_path)
    ctx = make_context(root, tmp_path)
    runner = ScriptedRunner(
        {
            "pytest:project": raw(
                fixture_text("pytest_masked_failure.txt"),
                exit_code=0,
            )
        }
    )
    result = await run_verify(
        VerifyRequest(checks=["pytest"]),
        ctx,
        runner=runner,
        command_lookup=lookup_factory(),
        versions=VERSIONS,
        changed_files_override=["src/app.py"],
    )
    assert result.kind == "verify"
    assert result.execution is ExecutionState.COMPLETED
    assert result.coverage is Coverage.COMPLETE
    assert result.verdict is Verdict.ISSUES_FOUND
    assert result.inconsistent is True
    assert len(result.checks) == 1
    check = result.checks[0]
    assert check.inconsistent is True
    assert check.error_kind == "inconsistent"
    assert result.counts.total == 1
    assert len(result.issues) == 1
    failure = result.issues[0]
    assert isinstance(failure, contract_types.TestFailureIssue)
    assert failure.test == "tests/test_calc.py::test_add"
    assert failure.file == "tests/test_calc.py"
    assert failure.line == 5
    assert failure.rule == "failed"
    assert any("状态不一致" in note for note in result.notes)
    assert any("退出码与输出结论不一致" in action for action in result.next_actions)
    rendered = render_execution_result(result, detail="summary")
    assert "tests/test_calc.py::test_add" in rendered
    assert "状态不一致" in rendered


async def test_c5_missing_tool_names_affected_check_recovery_and_evidence(tmp_path: Path) -> None:
    """C5：必需工具缺失 -> 指明受影响检查、恢复建议与证据引用。"""
    root = make_project(tmp_path)
    ctx = make_context(root, tmp_path)
    # 未预置任何结果：缺失工具不应触发执行
    runner = ScriptedRunner({})
    result = await run_diagnose(
        DiagnoseRequest(adapters=["ruff"]),
        ctx,
        runner=runner,
        command_lookup=lookup_factory(missing={"ruff"}),
        versions=VERSIONS,
        changed_files_override=["src/app.py"],
    )
    assert runner.calls == []
    assert result.execution is ExecutionState.ERROR
    assert result.coverage is Coverage.PARTIAL
    assert result.verdict is Verdict.UNKNOWN
    assert result.counts.total == 0
    assert len(result.checks) == 1
    check = result.checks[0]
    assert check.name == "ruff:changed_files"
    assert check.error_kind == "tool_missing"
    assert check.recovery == ADAPTER_SPECS["ruff"].install_hint
    assert result.evidence_ref is not None
    assert REF_RE.fullmatch(result.evidence_ref) is not None
    assert any("缺少必需工具 ruff" in note for note in result.notes)
    rendered = render_execution_result(result, detail="summary")
    assert "Ruff 静态检查" in rendered
    assert "恢复建议" in rendered
    assert result.evidence_ref in rendered
    evidence = load_spill(ctx, result.evidence_ref)
    assert "missing: True" in evidence
    assert "未找到可执行文件或工具 ruff" in evidence


async def test_c5_unparsable_output_names_check_recovery_and_evidence(tmp_path: Path) -> None:
    """C5：工具输出不可解析（即使退出码为 0）-> 指明受影响检查、恢复建议与证据引用。"""
    root = make_project(tmp_path)
    ctx = make_context(root, tmp_path)
    runner = ScriptedRunner(
        {"ruff:changed_files": raw(fixture_text("ruff_unparsable.txt"), exit_code=0)}
    )
    result = await run_diagnose(
        DiagnoseRequest(adapters=["ruff"]),
        ctx,
        runner=runner,
        command_lookup=lookup_factory(),
        versions=VERSIONS,
        changed_files_override=["src/app.py"],
    )
    assert result.execution is ExecutionState.ERROR
    assert result.coverage is Coverage.PARTIAL
    assert result.verdict is Verdict.UNKNOWN
    assert result.counts.total == 0
    check = result.checks[0]
    assert check.name == "ruff:changed_files"
    assert check.error_kind == "parse_failed"
    assert "解析失败" in check.detail
    assert check.recovery is not None and "evidence_ref" in check.recovery
    assert result.evidence_ref is not None
    assert REF_RE.fullmatch(result.evidence_ref) is not None
    assert any("输出不可解析" in note for note in result.notes)
    assert any("result_read" in action for action in result.next_actions)
    rendered = render_execution_result(result, detail="summary")
    assert "输出无法解析" in rendered
    assert result.evidence_ref in rendered
    evidence = load_spill(ctx, result.evidence_ref)
    assert fixture_text("ruff_unparsable.txt").strip() in evidence


async def test_c6_new_error_in_unchanged_file_is_counted_and_displayed(tmp_path: Path) -> None:
    """C6：新错误发生在未改动文件 -> 计入总数并展示新增位置。"""
    root = make_project(tmp_path)
    ctx = make_context(root, tmp_path)
    first = await run_diagnose(
        DiagnoseRequest(adapters=["pyright"]),
        ctx,
        runner=ScriptedRunner({"pyright:project": raw(fixture_text("pyright_clean.json"))}),
        command_lookup=lookup_factory(),
        versions=VERSIONS,
        changed_files_override=["src/app.py"],
    )
    assert first.verdict is Verdict.CLEAN
    assert first.baseline_available is False
    assert ctx.spill_dir is not None
    assert (ctx.spill_dir / "toolchain-baseline.json").is_file()

    second = await run_diagnose(
        DiagnoseRequest(adapters=["pyright"]),
        ctx,
        runner=ScriptedRunner(
            {"pyright:project": raw(fixture_text("pyright_new_outside.json"), exit_code=1)}
        ),
        command_lookup=lookup_factory(),
        versions=VERSIONS,
        changed_files_override=["src/app.py"],
    )
    assert second.verdict is Verdict.ISSUES_FOUND
    assert second.execution is ExecutionState.COMPLETED
    assert second.coverage is Coverage.COMPLETE
    assert second.baseline_available is True
    assert second.counts.total == 1
    assert second.counts.new == 1
    assert second.counts.resolved == 0
    assert second.counts.unchanged == 0
    assert len(second.issues) == 1
    issue = second.issues[0]
    assert isinstance(issue, DiagnosticIssue)
    assert issue.file == "src/other.py"
    assert issue.line == 3
    assert issue.change is IssueChange.NEW
    assert issue.in_changed_files is False
    rendered = render_execution_result(second, detail="summary")
    assert "[new] pyright src/other.py:3" in rendered
    assert "（未改动文件）" in rendered
    assert any("未改动文件中的新增问题" in action for action in second.next_actions)


async def test_c7_legacy_result_without_execution_is_unknown_and_rerunnable(
    tmp_path: Path,
) -> None:
    """C7：旧版结果缺少 execution 且无法补证 -> 明示状态未知，并允许按新协议重跑。"""
    root = make_project(tmp_path)
    ctx = make_context(root, tmp_path)
    legacy_payload = json.loads(fixture_text("legacy_v1_result.json"))
    legacy = normalize_execution_result(legacy_payload, context=ctx)

    assert legacy.legacy is True
    assert legacy.verdict is Verdict.UNKNOWN
    assert legacy.execution is ExecutionState.ERROR
    assert legacy.coverage is Coverage.PARTIAL
    assert legacy.checked == []
    assert legacy.baseline_available is False
    assert legacy.counts.new is None and legacy.counts.resolved is None
    assert any("状态未知" in note for note in legacy.notes)
    assert any("execution-result-v2" in action for action in legacy.next_actions)
    assert legacy.evidence_ref is not None
    assert '"verdict": "clean"' in load_spill(ctx, legacy.evidence_ref)
    rendered = render_execution_result(legacy, detail="summary")
    assert "结论未知" in rendered
    assert "已完成，未发现问题" not in rendered

    # 按新协议重跑：得到带执行状态与覆盖情况的 v2 契约
    rerun = await run_diagnose(
        DiagnoseRequest(adapters=["ruff"]),
        ctx,
        runner=ScriptedRunner({"ruff:changed_files": raw(fixture_text("ruff_clean.json"))}),
        command_lookup=lookup_factory(),
        versions=VERSIONS,
        changed_files_override=[],
    )
    assert rerun.legacy is False
    assert rerun.contract == "execution-result-v2"
    assert rerun.execution is ExecutionState.COMPLETED
    assert rerun.coverage is Coverage.COMPLETE
    assert rerun.verdict is Verdict.CLEAN
    assert rerun.evidence_ref is not None


# ---------------------------------------------------------------------------
# 基线可比性、增量与证据留底
# ---------------------------------------------------------------------------


async def test_baseline_invalidated_when_adapter_set_changes(tmp_path: Path) -> None:
    """可比性变化（适配器/配置/范围）时增量留空，不猜测新增与已解决。"""
    root = make_project(tmp_path)
    ctx = make_context(root, tmp_path)
    first = await run_diagnose(
        DiagnoseRequest(adapters=["ruff"]),
        ctx,
        runner=ScriptedRunner({"ruff:changed_files": raw(fixture_text("ruff_clean.json"))}),
        command_lookup=lookup_factory(),
        versions=VERSIONS,
        changed_files_override=["src/app.py"],
    )
    assert first.execution is ExecutionState.COMPLETED
    assert first.baseline_available is False

    second = await run_diagnose(
        DiagnoseRequest(adapters=["ruff", "pyright"]),
        ctx,
        runner=ScriptedRunner(
            {
                "ruff:changed_files": raw(fixture_text("ruff_clean.json")),
                "pyright:project": raw(fixture_text("pyright_clean.json")),
            }
        ),
        command_lookup=lookup_factory(),
        versions=VERSIONS,
        changed_files_override=["src/app.py"],
    )
    assert second.verdict is Verdict.CLEAN
    assert second.baseline_available is False
    assert second.baseline is None
    assert second.counts.new is None
    assert second.counts.resolved is None
    assert second.counts.unchanged is None
    assert any("基线不可比" in note for note in second.notes)
    assert any("基线不可用" in action for action in second.next_actions)


def test_config_fingerprint_and_comparability_change_with_config(tmp_path: Path) -> None:
    """配置内容或适配器集合变化会使可比性键失效。"""
    root = make_project(tmp_path)
    first = build_comparability(root, adapters=[("ruff", "1.0")], scope="project")
    (root / "pyproject.toml").write_text("[tool.ruff]\nline-length = 120\n", encoding="utf-8")
    second = build_comparability(root, adapters=[("ruff", "1.0")], scope="project")
    assert first["config"] != second["config"]
    assert comparability_key(first) != comparability_key(second)
    assert config_fingerprint(root, ["ruff"]) != config_fingerprint(root, ["ruff", "pyright"])


def test_workspace_identity_tracks_git_head(tmp_path: Path) -> None:
    """工作区身份包含根路径与 git 分支：切分支应使旧基线不可比。"""
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    main_identity = workspace_identity(root)
    assert "refs/heads/main" in main_identity
    (root / ".git" / "HEAD").write_text("ref: refs/heads/feature\n", encoding="utf-8")
    assert workspace_identity(root) != main_identity


def test_compute_delta_without_baseline_keeps_increments_empty(tmp_path: Path) -> None:
    """没有可用基线时计数只给总数，增量字段保持 None 并给出说明。"""
    root = make_project(tmp_path)
    issue = DiagnosticIssue(source="ruff", file="src/app.py", line=1, rule="F401", message="unused")
    delta = compute_delta(
        [issue],
        None,
        root=root,
        completed_sources={"ruff"},
        baseline_reason="尚无基线",
    )
    assert delta.baseline_available is False
    assert delta.counts.total == 1
    assert delta.counts.new is None
    assert delta.counts.resolved is None
    assert delta.counts.unchanged is None
    assert delta.issues[0].change is None
    assert any("基线不可用" in note for note in delta.notes)


def test_baseline_line_drift_maps_issue_as_moved(tmp_path: Path) -> None:
    """文件顶部插入行后，同一问题按差异映射为 moved，不误判为新增或已解决。"""
    root = make_project(tmp_path)
    old_content = "import os\n\ndef f():\n    value = 1\n"
    new_content = "# 新增注释一\n# 新增注释二\nimport os\n\ndef f():\n    value = 1\n"
    (root / "src" / "app.py").write_text(new_content, encoding="utf-8")
    old_issue = DiagnosticIssue(
        source="ruff",
        file="src/app.py",
        line=1,
        rule="F401",
        message="`os` imported but unused",
        context="import os",
    )
    current = old_issue.model_copy(update={"line": 3, "context": "import os"})
    entry = BaselineEntry(
        comparability_key="k",
        comparability={},
        snapshot="candidate-old",
        issues=[old_issue],
        file_contents={"src/app.py": old_content},
        sources_completed=["ruff"],
    )
    delta = compute_delta(
        [current],
        entry,
        root=root,
        completed_sources={"ruff"},
        baseline_reason=None,
    )
    assert delta.baseline_available is True
    assert delta.counts.total == 1
    assert delta.counts.new == 0
    assert delta.counts.resolved == 0
    assert delta.counts.unchanged == 1
    assert delta.issues[0].change is IssueChange.MOVED
    assert delta.resolved_issues == []


def test_baseline_does_not_count_unexecuted_sources_as_resolved(tmp_path: Path) -> None:
    """跨轮摘要不把未执行的检查计为已修复。"""
    root = make_project(tmp_path)
    ruff_issue = DiagnosticIssue(
        source="ruff", file="src/app.py", line=1, rule="F401", message="unused"
    )
    pyright_issue = DiagnosticIssue(
        source="pyright", file="src/other.py", line=3, rule="reportAssignmentType", message="type"
    )
    entry = BaselineEntry(
        comparability_key="k",
        comparability={},
        snapshot="candidate-old",
        issues=[ruff_issue, pyright_issue],
        file_contents={},
        sources_completed=["ruff", "pyright"],
    )
    # 本轮只完成了 pyright 检查，且 pyright 已无问题
    delta = compute_delta(
        [],
        entry,
        root=root,
        completed_sources={"pyright"},
        baseline_reason=None,
    )
    assert delta.baseline_available is True
    assert delta.counts.total == 0
    assert delta.counts.new == 0
    assert delta.counts.resolved == 1
    assert [issue.source for issue in delta.resolved_issues] == ["pyright"]
    assert any("未执行的检查计为已修复" in note for note in delta.notes)
    assert any("ruff" in note for note in delta.notes)


def test_baseline_save_load_roundtrip_and_failure_reasons(tmp_path: Path) -> None:
    """基线原子保存/读取往返；文件损坏或没有会话目录时返回明确原因。"""
    root = make_project(tmp_path)
    ctx = make_context(root, tmp_path)
    issue = DiagnosticIssue(
        source="ruff", file="src/app.py", line=1, rule="F401", message="`os` imported but unused"
    )
    entry = BaselineEntry(
        comparability_key="key-1",
        comparability={"schema": "execution-result-v2/baseline-1"},
        snapshot="candidate-a",
        issues=[issue],
        file_contents={"src/app.py": "import os\n"},
        sources_completed=["ruff"],
    )
    assert save_baseline(ctx, entry) is True
    loaded, reason = load_baseline(ctx)
    assert reason is None
    assert loaded is not None
    assert loaded.comparability_key == "key-1"
    assert loaded.snapshot == "candidate-a"
    assert len(loaded.issues) == 1
    assert isinstance(loaded.issues[0], DiagnosticIssue)
    assert loaded.issues[0].rule == "F401"
    assert loaded.file_contents == {"src/app.py": "import os\n"}
    assert loaded.sources_completed == ["ruff"]

    assert ctx.spill_dir is not None
    (ctx.spill_dir / "toolchain-baseline.json").write_text("{broken", encoding="utf-8")
    corrupt, corrupt_reason = load_baseline(ctx)
    assert corrupt is None
    assert corrupt_reason is not None and "损坏" in corrupt_reason

    no_dir = ToolContext(root=root, spill_dir=None)
    assert save_baseline(no_dir, entry) is False
    no_entry, no_reason = load_baseline(no_dir)
    assert no_entry is None
    assert no_reason is not None and "留底目录" in no_reason


def test_legacy_result_preserves_known_issues_but_stays_unknown() -> None:
    """旧版结果即使带着问题条目，也保持结论未知，不补证执行状态。"""
    payload = {
        "verdict": "clean",
        "issues": [
            {"filename": "src/app.py", "row": 3, "code": "F401", "message": "unused import"}
        ],
    }
    result = normalize_execution_result(payload)
    assert result.legacy is True
    assert result.verdict is Verdict.UNKNOWN
    assert result.counts.total == 1
    assert len(result.issues) == 1
    issue = result.issues[0]
    assert isinstance(issue, DiagnosticIssue)
    assert issue.file == "src/app.py"
    assert issue.line == 3
    assert issue.rule == "F401"
    assert result.evidence_ref is None


async def test_evidence_spills_full_record_and_supports_result_tools(tmp_path: Path) -> None:
    """超出展示上限的条目计入 omitted，完整记录与原始输出可被 result_read/search 回读。"""
    root = make_project(tmp_path)
    ctx = make_context(root, tmp_path)
    result = await run_diagnose(
        DiagnoseRequest(adapters=["ruff"], max_issues=1),
        ctx,
        runner=ScriptedRunner(
            {"ruff:changed_files": raw(fixture_text("ruff_two_issues_v1.json"), exit_code=1)}
        ),
        command_lookup=lookup_factory(),
        versions=VERSIONS,
        changed_files_override=["src/app.py"],
    )
    assert result.counts.total == 2
    assert len(result.issues) == 1
    assert result.omitted == 1
    assert result.evidence_ref is not None
    assert REF_RE.fullmatch(result.evidence_ref) is not None
    ref = result.evidence_ref
    assert ctx.spill_dir is not None

    registry = ToolRegistry(root=root)
    registry.context = replace(registry.context, spill_dir=ctx.spill_dir)
    register_result_tools(registry)
    read_args = json.dumps({"ref": ref, "offset": 1, "limit": 400})
    read_out = await registry.execute("result_read", read_args)
    assert "execution-result-v2 证据记录" in read_out
    search_args = json.dumps({"ref": ref, "pattern": "F841"})
    search_out = await registry.execute("result_search", search_args)
    assert "F841" in search_out

    rendered = render_execution_result(result, detail="summary")
    assert "其余 1 项已省略" in rendered
    assert ref in rendered
    full = render_execution_result(result, detail="full")
    assert "结构化详情" in full
    assert '"contract": "execution-result-v2"' in full


# ---------------------------------------------------------------------------
# 适配器、执行层与工具注册
# ---------------------------------------------------------------------------


def test_adapters_parse_ruff_and_pyright_fixtures(tmp_path: Path) -> None:
    """ruff/pyright 夹具解析为领域条目，保留规则、定位与安全修复标记。"""
    root = make_project(tmp_path)
    ruff = parse_ruff_output(fixture_text("ruff_issue.json"), "", 1, root)
    assert ruff.parse_ok is True
    assert len(ruff.issues) == 1
    issue = ruff.issues[0]
    assert isinstance(issue, DiagnosticIssue)
    assert issue.source == "ruff"
    assert issue.file == "src/app.py"
    assert issue.line == 1 and issue.column == 8
    assert issue.rule == "F401"
    assert issue.message == "`os` imported but unused"
    assert issue.fix_available is True
    assert issue.context == "import os"

    pyright = parse_pyright_output(fixture_text("pyright_new_outside.json"), "", 1, root)
    assert pyright.parse_ok is True
    assert len(pyright.issues) == 1
    diag = pyright.issues[0]
    assert isinstance(diag, DiagnosticIssue)
    assert diag.source == "pyright"
    assert diag.file == "src/other.py"
    assert diag.line == 3 and diag.column == 14
    assert diag.rule == "reportAssignmentType"
    assert diag.severity == "error"


def test_adapters_report_parse_failures_and_masked_pytest(tmp_path: Path) -> None:
    """不可解析输出返回 parse_ok=False；pytest 退出码 0 但报告失败标记不一致。"""
    root = make_project(tmp_path)
    bad_ruff = parse_ruff_output(fixture_text("ruff_unparsable.txt"), "", 0, root)
    assert bad_ruff.parse_ok is False
    assert bad_ruff.issues == []
    assert bad_ruff.error_message is not None and "解析失败" in bad_ruff.error_message

    bad_pyright = parse_pyright_output("{}", "", 0, root)
    assert bad_pyright.parse_ok is False
    assert bad_pyright.error_message is not None
    assert "generalDiagnostics" in bad_pyright.error_message

    clean = parse_pytest_output("3 passed in 0.05s\n", "", 0, root)
    assert clean.parse_ok is True
    assert clean.issues == []
    assert clean.inconsistent is False

    masked = parse_pytest_output(fixture_text("pytest_masked_failure.txt"), "", 0, root)
    assert masked.parse_ok is True
    assert masked.inconsistent is True
    assert len(masked.issues) == 1
    failure = masked.issues[0]
    assert isinstance(failure, contract_types.TestFailureIssue)
    assert failure.test == "tests/test_calc.py::test_add"
    assert failure.file == "tests/test_calc.py"
    assert failure.line == 5
    assert failure.rule == "failed"


def test_detect_adapters_follows_project_config_and_requests(tmp_path: Path) -> None:
    """适配器探测按项目配置与请求参数选择，未知名称单独报告。"""
    root = make_project(tmp_path, with_pytest_dir=True)
    selected, unsupported = detect_adapters(root, include_tests=True)
    assert selected == ["ruff", "pyright", "pytest"]
    assert unsupported == []
    selected_no_tests, _ = detect_adapters(root, include_tests=False)
    assert selected_no_tests == ["ruff", "pyright"]
    selected_custom, unsupported_custom = detect_adapters(root, ["ruff", "clang-tidy", "ruff"])
    assert selected_custom == ["ruff"]
    assert unsupported_custom == ["clang-tidy"]
    empty = tmp_path / "empty"
    empty.mkdir()
    assert detect_adapters(empty) == ([], [])


def test_build_argv_is_fixed_arrays_without_shell() -> None:
    """固定 argv 数组，不拼接 shell 字符串。"""
    assert build_ruff_argv(["ruff"], ["src/app.py"]) == [
        "ruff",
        "check",
        "--output-format",
        "json",
        "src/app.py",
    ]
    assert build_ruff_argv(["ruff"], None) == ["ruff", "check", "--output-format", "json"]
    assert build_pyright_argv(["pyright"]) == ["pyright", "--outputjson"]
    assert build_pytest_argv(["pytest"], ["tests/test_calc.py"]) == [
        "pytest",
        "-q",
        "tests/test_calc.py",
    ]


async def test_sandboxed_runner_runs_argv_and_reports_missing(tmp_path: Path) -> None:
    """执行层直接运行 argv 数组并解码输出；缺失可执行文件返回结构化 missing。"""
    root = tmp_path.resolve()
    ctx = ToolContext(root=root, confine=False)
    runner = SandboxedRunner()
    spec = ExecSpec(
        name="fake",
        source="ruff",
        argv=[sys.executable, "-c", "print('[]')"],
        timeout_seconds=5,
    )
    ok = await runner.run(spec, ctx)
    assert ok.exit_code == 0
    assert ok.stdout.strip() == "[]"
    assert ok.error is None
    assert ok.timed_out is False
    assert ok.missing is False

    missing_spec = ExecSpec(
        name="missing",
        source="ruff",
        argv=[str(tmp_path / "no-such-binary")],
        timeout_seconds=5,
    )
    missing = await runner.run(missing_spec, ctx)
    assert missing.missing is True
    assert missing.exit_code is None
    assert missing.error is not None


def test_register_toolchain_tools_exposes_readonly_diagnose_and_verify(tmp_path: Path) -> None:
    """diagnose/verify 注册为只读工具，参数模型只表达语义。"""
    registry = ToolRegistry(root=tmp_path)
    register_toolchain_tools(registry)
    assert [tool.name for tool in registry.list_tools()] == ["diagnose", "verify"]
    diagnose = registry.get("diagnose")
    verify = registry.get("verify")
    assert diagnose is not None and verify is not None
    assert diagnose.read_only is True
    assert verify.read_only is True
    assert "execution-result-v2" in diagnose.description
    assert "状态不一致" in verify.description

    defaults = DiagnoseArgs.model_validate({})
    assert defaults.max_issues == 20
    assert defaults.detail == "summary"
    assert defaults.targets is None
    assert defaults.adapters is None
    assert defaults.all is False
    verify_args = VerifyArgs.model_validate(
        {"checks": ["pytest"], "detail": "brief", "max_issues": 3, "timeout_seconds": 5}
    )
    assert verify_args.checks == ["pytest"]
    assert verify_args.detail == "brief"
    assert verify_args.max_issues == 3
    with pytest.raises(ValidationError):
        DiagnoseArgs.model_validate({"detail": "unknown"})
    with pytest.raises(ValidationError):
        VerifyArgs.model_validate({"max_issues": 0})


def test_build_default_registry_includes_toolchain_tools(tmp_path: Path) -> None:
    """默认注册表包含 diagnose 与 verify。"""
    registry = build_default_registry(tmp_path)
    assert registry.get("diagnose") is not None
    assert registry.get("verify") is not None
