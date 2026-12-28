"""Facade 编排：diagnose / verify 的范围解析、执行归集、基线与渐进披露。

流程：探测项目与适配器 → 构造固定 argv → 公共执行层受限并发执行 → 解析领域条目
→ 基线比对 → 生成 ``execution-result-v2`` 契约 → 完整记录留底到 ``out-N``。
"""

from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from xsgent.agent.toolchain.adapters import (
    ADAPTER_SPECS,
    CustomAdapterSpec,
    build_adapter_argv,
    detect_adapters,
    load_custom_adapters,
    parse_check_output,
    resolve_command,
)
from xsgent.agent.toolchain.baseline import (
    BaselineEntry,
    build_comparability,
    collect_file_contents,
    comparability_key,
    compute_delta,
    compute_snapshot,
    load_baseline,
    save_baseline,
)
from xsgent.agent.toolchain.contract import (
    CheckResult,
    Coverage,
    DiagnosticIssue,
    ExecutionResult,
    ExecutionState,
    IssueChange,
    TestFailureIssue,
    Verdict,
    aggregate_coverage,
    aggregate_execution,
    aggregate_verdict,
    error_kind_label,
    source_label,
)
from xsgent.agent.toolchain.runner import (
    CheckRunner,
    ExecSpec,
    RawExecution,
    SandboxedRunner,
)

if TYPE_CHECKING:
    from xsgent.agent.tools import ToolContext

IssueT = DiagnosticIssue | TestFailureIssue
DetailLevel = Literal["brief", "summary", "full"]
DEFAULT_CHECK_TIMEOUT = 120.0
DEFAULT_MAX_ISSUES = 20
DEFAULT_MAX_CONCURRENCY = 4
_PYTHON_SUFFIXES = frozenset({".py", ".pyi"})
CommandLookup = Callable[[str], list[str] | None]


@dataclass(frozen=True)
class DiagnoseRequest:
    """``diagnose`` 的语义参数（不含命令拼接）。"""

    targets: list[str] | None = None
    adapters: list[str] | None = None
    all: bool = False
    detail: DetailLevel = "summary"
    max_issues: int = DEFAULT_MAX_ISSUES
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class VerifyRequest:
    """``verify`` 的语义参数（不含命令拼接）。"""

    targets: list[str] | None = None
    checks: list[str] | None = None
    detail: DetailLevel = "summary"
    max_issues: int = DEFAULT_MAX_ISSUES
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class PlannedCheck:
    """计划中的一次检查。"""

    name: str
    source: str
    kind: Literal["lint", "type", "test"]
    argv: list[str]
    timeout_seconds: float
    install_hint: str
    version: str = "unknown"
    missing: bool = False
    scope: str = "project"
    custom_spec: CustomAdapterSpec | None = None


def git_changed_files(root: Path) -> list[str]:
    """读取 git 工作区改动文件（含未跟踪文件），非 git 目录返回空列表。"""
    try:
        completed = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
            ],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if completed.returncode != 0:
        return []
    text = completed.stdout.decode("utf-8", errors="replace")
    parts = text.split("\0")
    root_resolved = root.resolve()
    result: list[str] = []
    index = 0
    while index < len(parts):
        entry = parts[index]
        index += 1
        if len(entry) < 4:
            continue
        status = entry[:2]
        raw_path = entry[3:]
        if (status[0] in ("R", "C") or status[1] in ("R", "C")) and index < len(parts):
            # rename/copy 在 -z 格式下后面紧跟原路径字段
            index += 1
        if "D" in status:
            continue
        candidate = (root_resolved / raw_path).resolve()
        try:
            rel = candidate.relative_to(root_resolved).as_posix()
        except ValueError:
            rel = raw_path.replace("\\", "/")
        if candidate.exists() and rel not in result:
            result.append(rel)
    return sorted(result)


def _scope_spec(
    mode: Literal["diagnose", "verify"], request: DiagnoseRequest | VerifyRequest
) -> str:
    if mode == "diagnose":
        diagnose = request
        assert isinstance(diagnose, DiagnoseRequest)
        if diagnose.all:
            return "project"
        if diagnose.targets:
            return "targets:" + ",".join(sorted(diagnose.targets))
        return "changed_files"
    verify = request
    assert isinstance(verify, VerifyRequest)
    if verify.targets:
        return "targets:" + ",".join(sorted(verify.targets))
    return "project"


async def _plan_checks(
    mode: Literal["diagnose", "verify"],
    request: DiagnoseRequest | VerifyRequest,
    *,
    context: ToolContext,
    runner: CheckRunner,
    command_lookup: CommandLookup | None,
    versions: dict[str, str] | None,
    changed_files: list[str],
) -> tuple[list[PlannedCheck], list[CheckResult]]:
    """根据项目配置与请求构造检查计划与不支持项。"""
    root = context.root
    requested = request.adapters if isinstance(request, DiagnoseRequest) else request.checks
    include_tests = mode == "verify"
    custom_adapters = load_custom_adapters(root)
    selected, unsupported = detect_adapters(
        root, requested, include_tests=include_tests, custom_adapters=custom_adapters
    )
    available_names = "、".join([*ADAPTER_SPECS.keys(), *custom_adapters.keys()])
    unsupported_checks = [
        CheckResult(
            name=name,
            source=name,
            kind="lint",
            execution=ExecutionState.ERROR,
            coverage=Coverage.PARTIAL,
            error_kind="unsupported_adapter",
            detail=f"不支持的适配器：{name}",
            recovery=f"可用适配器：{available_names}；也可用 run_command 兜底",
        )
        for name in unsupported
    ]
    if not selected:
        return [], unsupported_checks
    timeout = (
        request.timeout_seconds if request.timeout_seconds is not None else DEFAULT_CHECK_TIMEOUT
    )
    lookup: CommandLookup = command_lookup or (
        lambda name: resolve_command(root, name, custom_adapters=custom_adapters)
    )
    targets = request.targets
    planned: list[PlannedCheck] = []
    for source in selected:
        custom_spec = custom_adapters.get(source)
        builtin_spec = ADAPTER_SPECS.get(source)
        kind: Literal["lint", "type", "test"] = (
            custom_spec.kind if custom_spec is not None else builtin_spec.kind  # type: ignore[union-attr]
        )
        install_hint = (
            custom_spec.install_hint
            if custom_spec is not None
            else builtin_spec.install_hint  # type: ignore[union-attr]
        )
        suffixes = (
            custom_spec.suffixes if custom_spec is not None else builtin_spec.suffixes  # type: ignore[union-attr]
        )
        prefix = lookup(source)
        missing = prefix is None
        if missing:
            version = "missing"
        elif versions is not None and source in versions:
            version = versions[source]
        else:
            try:
                version = await runner.probe_version(source, prefix or [], context) or "unknown"
            except Exception:  # 版本探测失败不阻断检查，只降级为 unknown
                version = "unknown"
        run_targets: list[str] | None = None
        if kind == "lint":
            if mode == "diagnose":
                diagnose = request
                assert isinstance(diagnose, DiagnoseRequest)
                if diagnose.all:
                    check_name, scope = f"{source}:project", "project"
                elif diagnose.targets:
                    check_name, scope = f"{source}:targets", "targets"
                    run_targets = list(diagnose.targets)
                else:
                    check_name, scope = f"{source}:changed_files", "changed_files"
                    matched_files = (
                        [item for item in changed_files if Path(item).suffix.lower() in suffixes]
                        if suffixes
                        else list(changed_files)
                    )
                    run_targets = matched_files or None
            else:
                check_name, scope = f"{source}:project", "project"
        elif kind == "type":
            check_name, scope = f"{source}:project", "project"
        else:
            if targets:
                check_name, scope = f"{source}:targets", "targets"
                run_targets = list(targets)
            else:
                check_name, scope = f"{source}:project", "project"
        argv = (
            []
            if prefix is None
            else build_adapter_argv(
                source, prefix, run_targets, root=root, custom_spec=custom_spec
            )
        )
        planned.append(
            PlannedCheck(
                name=check_name,
                source=source,
                kind=kind,
                argv=argv,
                timeout_seconds=timeout,
                install_hint=install_hint,
                version=version,
                missing=missing,
                scope=scope,
                custom_spec=custom_spec,
            )
        )
    return planned, unsupported_checks


async def _run_planned(
    planned: Sequence[PlannedCheck],
    context: ToolContext,
    runner: CheckRunner,
    max_concurrency: int,
) -> list[RawExecution]:
    """受限并发执行检查；单点异常隔离为错误结果。"""
    semaphore = asyncio.Semaphore(max(1, max_concurrency))

    async def run_one(plan: PlannedCheck) -> RawExecution:
        if plan.missing:
            return RawExecution(
                argv=[],
                cwd=str(context.root),
                missing=True,
                error=f"未找到可执行文件或工具 {plan.source}",
            )
        spec = ExecSpec(
            name=plan.name,
            source=plan.source,
            argv=plan.argv,
            timeout_seconds=plan.timeout_seconds,
        )
        async with semaphore:
            try:
                return await runner.run(spec, context)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # 适配器/执行器异常不应击穿整次诊断
                return RawExecution(
                    argv=list(plan.argv),
                    cwd=str(context.root),
                    error=f"{type(exc).__name__}: {exc}",
                )

    return list(await asyncio.gather(*(run_one(plan) for plan in planned)))


def _raw_evidence_block(plan: PlannedCheck, raw: RawExecution) -> str:
    argv_text = shlex.join(plan.argv) if plan.argv else "（未执行）"
    lines = [
        f"### 检查 {plan.name}（{plan.source}）",
        f"argv: {argv_text}",
        f"cwd: {raw.cwd}",
        f"exit_code: {raw.exit_code}",
        f"timed_out: {raw.timed_out}",
        f"missing: {raw.missing}",
        f"denied: {raw.denied}",
        f"duration_ms: {raw.duration_ms}",
    ]
    if raw.error:
        lines.append(f"error: {raw.error}")
    lines.extend(["--- stdout ---", raw.stdout, "--- stderr ---", raw.stderr])
    return "\n".join(lines)


def _evaluate_plan(
    plan: PlannedCheck,
    raw: RawExecution,
    *,
    root: Path,
    changed_files: set[str],
) -> tuple[CheckResult, list[IssueT]]:
    """把执行层原始结果转换为检查状态与领域条目（保持四个维度独立）。"""
    base: dict[str, Any] = {
        "name": plan.name,
        "source": plan.source,
        "kind": plan.kind,
        "exit_code": raw.exit_code,
        "argv": list(plan.argv),
        "scope": plan.scope,
        "duration_ms": raw.duration_ms,
    }
    if raw.timed_out:
        return (
            CheckResult(
                execution=ExecutionState.TIMEOUT,
                coverage=Coverage.PARTIAL,
                error_kind="timeout",
                detail=f"执行超时（{plan.timeout_seconds:g} 秒），已终止",
                recovery=("增大 timeout_seconds 或缩小检查范围后重试；完整证据见 evidence_ref"),
                **base,
            ),
            [],
        )
    if plan.missing or raw.missing:
        detail = raw.error or f"未找到工具 {plan.source}"
        return (
            CheckResult(
                execution=ExecutionState.ERROR,
                coverage=Coverage.PARTIAL,
                error_kind="tool_missing",
                detail=detail,
                recovery=plan.install_hint,
                **base,
            ),
            [],
        )
    if raw.denied:
        return (
            CheckResult(
                execution=ExecutionState.ERROR,
                coverage=Coverage.PARTIAL,
                error_kind="denied",
                detail=raw.error or "权限或沙箱策略拒绝执行",
                recovery=("检查当前沙箱/权限策略，或在允许的环境中重试（可用 run_command 兜底）"),
                **base,
            ),
            [],
        )
    if raw.error:
        return (
            CheckResult(
                execution=ExecutionState.ERROR,
                coverage=Coverage.PARTIAL,
                error_kind="error",
                detail=raw.error,
                recovery="查看 evidence_ref 中的原始输出，或使用 run_command 兜底重跑",
                **base,
            ),
            [],
        )
    if raw.exit_code is None:
        return (
            CheckResult(
                execution=ExecutionState.ERROR,
                coverage=Coverage.PARTIAL,
                error_kind="error",
                detail="检查进程没有返回退出码",
                recovery="查看 evidence_ref 中的原始输出，或使用 run_command 兜底重跑",
                **base,
            ),
            [],
        )
    outcome = parse_check_output(
        plan.source, raw.stdout, raw.stderr, raw.exit_code, root, custom_spec=plan.custom_spec
    )
    if not outcome.parse_ok:
        return (
            CheckResult(
                execution=ExecutionState.ERROR,
                coverage=Coverage.PARTIAL,
                error_kind="parse_failed",
                detail=outcome.error_message or "输出无法解析",
                recovery=(
                    "输出格式不符合预期；查看 evidence_ref 原始输出，或用 run_command 兜底重跑"
                ),
                **base,
            ),
            [],
        )
    if raw.exit_code != 0 and not outcome.issues:
        return (
            CheckResult(
                execution=ExecutionState.ERROR,
                coverage=Coverage.PARTIAL,
                error_kind="parse_failed",
                detail=f"退出码 {raw.exit_code} 但未解析出任何问题条目",
                recovery=(
                    "退出码非零且没有可解析的诊断；查看 evidence_ref 原始输出，或检查工具配置后重跑"
                ),
                **base,
            ),
            [],
        )
    issues: list[IssueT] = [
        issue.model_copy(
            update={
                "in_changed_files": bool(issue.file is not None and issue.file in changed_files)
            }
        )
        for issue in outcome.issues
    ]
    detail = f"发现 {len(issues)} 项问题" if issues else "检查完成，未发现问题"
    if outcome.inconsistent:
        detail += "；进程退出码为 0 但输出报告失败（状态不一致）"
    return (
        CheckResult(
            execution=ExecutionState.COMPLETED,
            coverage=Coverage.COMPLETE,
            issue_count=len(issues),
            error_kind="inconsistent" if outcome.inconsistent else None,
            inconsistent=outcome.inconsistent,
            detail=detail,
            **base,
        ),
        issues,
    )


def _sort_key(issue: IssueT) -> tuple[int, int, str, int, str, str, str]:
    if issue.change is IssueChange.NEW:
        change_rank = 0 if issue.in_changed_files else 1
    elif issue.in_changed_files:
        change_rank = 2
    else:
        change_rank = 3
    severity_rank = {"error": 0, "warning": 1, "info": 2, "note": 3}.get(issue.severity, 3)
    test_name = issue.test if isinstance(issue, TestFailureIssue) else ""
    return (
        change_rank,
        severity_rank,
        issue.file or "",
        issue.line or 0,
        issue.rule or "",
        test_name,
        issue.message,
    )


def _collect_notes(
    checks: Sequence[CheckResult],
    issues: Sequence[IssueT],
    *,
    delta_notes: Sequence[str],
) -> list[str]:
    notes: list[str] = []
    if not checks:
        notes.append("未执行任何检查：未探测到可用的检查工具或请求为空，无法判断是否通过")
    incomplete = [
        check
        for check in checks
        if check.execution is not ExecutionState.COMPLETED
        or check.coverage is not Coverage.COMPLETE
    ]
    for check in incomplete:
        label = source_label(check.source)
        if check.execution is ExecutionState.TIMEOUT:
            notes.append(f"{label}（{check.name}）已超时，{label}尚未确认，结论未知")
        elif check.error_kind == "tool_missing":
            notes.append(
                f"{label}（{check.name}）未完成：缺少必需工具 {check.source}，结论未知；"
                f"恢复建议：{check.recovery}"
            )
        elif check.error_kind == "parse_failed":
            notes.append(
                f"{label}（{check.name}）未完成：输出不可解析，结论未知；恢复建议：{check.recovery}"
            )
        elif check.error_kind == "denied":
            notes.append(
                f"{label}（{check.name}）未完成：权限或沙箱拒绝，结论未知；"
                f"恢复建议：{check.recovery}"
            )
        elif check.error_kind == "unsupported_adapter":
            notes.append(
                f"不支持的适配器 {check.source}，该项检查未执行，结论未知；"
                f"恢复建议：{check.recovery}"
            )
        else:
            notes.append(
                f"{label}（{check.name}）未完成：{check.detail}（{error_kind_label(check.error_kind)}），"
                f"结论未知；恢复建议：{check.recovery}"
            )
    if issues and incomplete:
        notes.append(
            f"已发现的 {len(issues)} 项问题仍保留；另有 {len(incomplete)} 项检查未完成，结论不完整"
        )
    for check in checks:
        if check.inconsistent:
            notes.append(
                f"{source_label(check.source)}（{check.name}）状态不一致：进程退出码为 0，"
                "但输出明确报告失败；失败用例已保留"
            )
    notes.extend(delta_notes)
    return notes


def _build_next_actions(
    checks: Sequence[CheckResult],
    issues: Sequence[IssueT],
    *,
    inconsistent: bool,
    baseline_available: bool,
    baseline_reason: str | None,
) -> list[str]:
    actions: list[str] = []
    incomplete = [
        check
        for check in checks
        if check.execution is not ExecutionState.COMPLETED
        or check.coverage is not Coverage.COMPLETE
    ]
    if issues:
        actions.append(
            "修复后重新运行本轮检查；完整清单与原始输出可通过 result_read 回读 evidence_ref"
        )
    if incomplete:
        names = "、".join(check.name for check in incomplete)
        actions.append(
            f"未完成检查仍为未知结论：{names}；可增大 timeout_seconds、补齐工具环境或缩小范围后重跑"
        )
    if any(check.error_kind == "tool_missing" for check in checks):
        actions.append("按各检查的恢复建议安装缺失工具后重试")
    if any(check.error_kind == "parse_failed" for check in checks):
        actions.append("用 result_read 查看不可解析的原始输出，或用 run_command 兜底重跑")
    outside_new = [
        issue for issue in issues if not issue.in_changed_files and issue.change is IssueChange.NEW
    ]
    if outside_new:
        actions.append(f"另有 {len(outside_new)} 处未改动文件中的新增问题，已计入总数并展示")
    if not baseline_available and baseline_reason:
        actions.append(f"基线不可用（{baseline_reason}），本次不计跨轮增量")
    if inconsistent:
        actions.append("退出码与输出结论不一致，以失败用例为准修复后重新运行 verify")
    if not checks:
        actions.append(
            "当前项目未探测到内置验证适配器；可直接用 run_command 运行项目自身的构建/测试命令，"
            "或在配置中声明 [toolchain.adapters] 自定义检查"
        )
    return actions


async def _run_pipeline(
    mode: Literal["diagnose", "verify"],
    request: DiagnoseRequest | VerifyRequest,
    context: ToolContext,
    *,
    runner: CheckRunner | None = None,
    command_lookup: CommandLookup | None = None,
    versions: dict[str, str] | None = None,
    changed_files_override: Sequence[str] | None = None,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
) -> ExecutionResult:
    """diagnose / verify 共用的完整执行管线。"""
    from xsgent.agent.output_filter import redact
    from xsgent.agent.result_tools import save_spill

    root = context.root
    effective_runner: CheckRunner = runner if runner is not None else SandboxedRunner()
    if changed_files_override is not None:
        changed_files = sorted({item.replace("\\", "/") for item in changed_files_override})
    else:
        changed_files = git_changed_files(root)
    changed_set = set(changed_files)
    snapshot_before = compute_snapshot(root)
    planned, unsupported_checks = await _plan_checks(
        mode,
        request,
        context=context,
        runner=effective_runner,
        command_lookup=command_lookup,
        versions=versions,
        changed_files=changed_files,
    )
    raw_results = await _run_planned(planned, context, effective_runner, max_concurrency)
    checks: list[CheckResult] = list(unsupported_checks)
    issues_all: list[IssueT] = []
    evidence_blocks: list[str] = []
    for plan, raw in zip(planned, raw_results, strict=True):
        check, parsed_issues = _evaluate_plan(plan, raw, root=root, changed_files=changed_set)
        checks.append(check)
        issues_all.extend(parsed_issues)
        evidence_blocks.append(_raw_evidence_block(plan, raw))

    snapshot_after = compute_snapshot(root)
    snapshot_changed = snapshot_before != snapshot_after
    snapshot = snapshot_before
    if snapshot_changed:
        # 结果不可绑定到可能已变化的候选；保留诊断供调查，但不更新基线或允许验收。
        checks = [check.model_copy(update={
            "coverage": Coverage.PARTIAL,
            "detail": f"{check.detail}；检查期间候选发生变化，需重新验证",
            "error_kind": check.error_kind or "stale_snapshot",
        }) for check in checks]
    adapters_versions: list[tuple[str, str]] = [(plan.source, plan.version) for plan in planned]
    adapters_versions.extend((check.source, "unsupported") for check in unsupported_checks)
    scope_spec = _scope_spec(mode, request)
    comparability = build_comparability(root, adapters=adapters_versions, scope=scope_spec)
    comp_key = comparability_key(comparability)
    entry, baseline_reason = load_baseline(context)
    baseline_available = entry is not None and entry.comparability_key == comp_key
    if entry is not None and not baseline_available:
        baseline_reason = "基线不可比（分支、工具版本、配置或检查范围已变化）"
    completed_sources = {
        check.source
        for check in checks
        if check.execution is ExecutionState.COMPLETED and check.coverage is Coverage.COMPLETE
    }
    delta = compute_delta(
        issues_all,
        entry if baseline_available else None,
        root=root,
        completed_sources=completed_sources,
        baseline_reason=baseline_reason,
    )
    issues_all = list(delta.issues)
    execution = aggregate_execution(checks)
    coverage = aggregate_coverage(checks)
    inconsistent = any(check.inconsistent for check in checks)
    verdict = aggregate_verdict(
        issues=issues_all,
        execution=execution,
        coverage=coverage,
        inconsistent=inconsistent,
    )
    if snapshot_changed:
        verdict = Verdict.UNKNOWN
    notes = _collect_notes(checks, issues_all, delta_notes=delta.notes)
    if snapshot_changed:
        notes.append(f"候选快照在检查期间变化：{snapshot_before} → {snapshot_after}；结论未知")
    next_actions = _build_next_actions(
        checks,
        issues_all,
        inconsistent=inconsistent,
        baseline_available=baseline_available,
        baseline_reason=baseline_reason,
    )
    sorted_issues = sorted(issues_all, key=_sort_key)
    max_issues = max(1, request.max_issues)
    displayed = sorted_issues[:max_issues]
    omitted = max(0, len(sorted_issues) - len(displayed))
    result = ExecutionResult(
        kind=mode,
        snapshot=snapshot,
        execution=execution,
        coverage=coverage,
        verdict=verdict,
        checked=[check.name for check in checks],
        baseline=delta.baseline_snapshot,
        baseline_available=delta.baseline_available,
        counts=delta.counts,
        issues=displayed,
        omitted=omitted,
        checks=checks,
        notes=notes,
        next_actions=next_actions,
        inconsistent=inconsistent,
    )
    # 完整记录（含被截断的问题与每项检查原始输出）脱敏留底，供 result_read / result_search 回读
    full_record = result.model_copy(
        update={"issues": sorted_issues, "omitted": 0, "evidence_ref": None}
    )
    evidence_text = (
        "execution-result-v2 证据记录\n"
        + json.dumps(full_record.to_contract(), ensure_ascii=False, indent=2)
        + "\n\n原始输出：\n"
        + "\n".join(evidence_blocks)
    )
    if delta.resolved_issues:
        evidence_text += "\n\n已解决条目（相对基线）：\n" + json.dumps(
            [issue.model_dump(mode="json") for issue in delta.resolved_issues],
            ensure_ascii=False,
            indent=2,
        )
    try:
        result.evidence_ref = save_spill(context, redact(evidence_text))
    except OSError:
        result.evidence_ref = None
    # 只有本轮完整完成时才更新基线，避免把未完成检查丢出的旧问题当成已解决
    if execution is ExecutionState.COMPLETED and coverage is Coverage.COMPLETE:
        save_baseline(
            context,
            BaselineEntry(
                comparability_key=comp_key,
                comparability=comparability,
                snapshot=snapshot,
                issues=sorted_issues,
                file_contents=collect_file_contents(root, sorted_issues),
                sources_completed=sorted(completed_sources),
            ),
        )
    return result


async def run_diagnose(
    request: DiagnoseRequest,
    context: ToolContext,
    *,
    runner: CheckRunner | None = None,
    command_lookup: CommandLookup | None = None,
    versions: dict[str, str] | None = None,
    changed_files_override: Sequence[str] | None = None,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
) -> ExecutionResult:
    """执行 ``diagnose``：识别改动、选择检查、解析诊断、计算变化。"""
    return await _run_pipeline(
        "diagnose",
        request,
        context,
        runner=runner,
        command_lookup=command_lookup,
        versions=versions,
        changed_files_override=changed_files_override,
        max_concurrency=max_concurrency,
    )


async def run_verify(
    request: VerifyRequest,
    context: ToolContext,
    *,
    runner: CheckRunner | None = None,
    command_lookup: CommandLookup | None = None,
    versions: dict[str, str] | None = None,
    changed_files_override: Sequence[str] | None = None,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
) -> ExecutionResult:
    """执行 ``verify``：确定必跑检查、执行并归集失败样例到统一契约。"""
    return await _run_pipeline(
        "verify",
        request,
        context,
        runner=runner,
        command_lookup=command_lookup,
        versions=versions,
        changed_files_override=changed_files_override,
        max_concurrency=max_concurrency,
    )
