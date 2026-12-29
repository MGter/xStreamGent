"""统一验证执行器（设计 0028 §4.3、§6）：执行外壳 + 证据留底 + fail-closed 归一。

执行外壳负责：
- 调适配器生成固定 argv，按全局上限钳制超时；
- 通过可注入执行器运行命令（默认本地 subprocess，带沙箱的执行器由 Agent 层注入）；
- 完整原始输出写入证据存储（返回 ``out-N`` 引用），报告只保留摘要与结构化结果；
- 归一最终状态：超时/工具缺失/拒绝/取消与“测试失败”“解析失败”严格区分，
  退出码非零且解析不出失败时绝不返回 passed。
"""

from __future__ import annotations

import contextlib
import platform
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import Any

from xsgent.agent.verification.models import (
    ExecutionEnvironment,
    VerificationReport,
    VerificationStatus,
)
from xsgent.agent.verification.protocol import (
    DEFAULT_OUTPUT_BUDGET_CHARS,
    DEFAULT_VERIFY_TIMEOUT_SECONDS,
    MAX_OUTPUT_BUDGET_CHARS,
    MAX_REPORT_DIAGNOSTICS,
    MAX_REPORT_FAILURES,
    MAX_VERIFY_TIMEOUT_SECONDS,
    MIN_OUTPUT_BUDGET_CHARS,
    CompletedExecution,
    VerificationAdapter,
    VerificationContext,
    VerifyArgs,
    new_report_id,
)
from xsgent.config import xsgent_home

EVIDENCE_SUBDIR = "verification/evidence"
# 执行器签名：与 run_subprocess 兼容的关键字形式；Agent 层可注入带沙箱的实现
Executor = Callable[..., CompletedExecution]

_evidence_lock = threading.Lock()
_evidence_next: dict[Path, int] = {}


def clamp_timeout(timeout_seconds: int | None) -> int:
    """把单条命令超时钳制在 [1, MAX_VERIFY_TIMEOUT_SECONDS]。"""
    if timeout_seconds is None:
        return DEFAULT_VERIFY_TIMEOUT_SECONDS
    return max(1, min(int(timeout_seconds), MAX_VERIFY_TIMEOUT_SECONDS))


def clamp_output_budget(budget: int | None) -> int:
    if budget is None:
        return DEFAULT_OUTPUT_BUDGET_CHARS
    return max(MIN_OUTPUT_BUDGET_CHARS, min(int(budget), MAX_OUTPUT_BUDGET_CHARS))


def default_evidence_dir() -> Path:
    return xsgent_home() / EVIDENCE_SUBDIR


def _scan_max_evidence(directory: Path) -> int:
    highest = 0
    if directory.is_dir():
        for path in directory.glob("out-*.txt"):
            stem = path.stem
            if stem.startswith("out-") and stem[4:].isdigit():
                highest = max(highest, int(stem[4:]))
    return highest


def save_evidence(text: str, evidence_dir: Path | None = None) -> str:
    """把完整原始输出写入证据存储，返回 ``out-N`` 引用。"""
    directory = evidence_dir if evidence_dir is not None else default_evidence_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with _evidence_lock:
        index = _evidence_next.get(directory)
        if index is None:
            index = _scan_max_evidence(directory) + 1
        while True:
            path = directory / f"out-{index}.txt"
            try:
                with path.open("x", encoding="utf-8", newline="") as handle:
                    handle.write(text)
            except FileExistsError:
                index += 1
                continue
            break
        _evidence_next[directory] = index + 1
    return f"out-{index}"


def make_environment(
    cwd: str,
    workspace_root: str,
    *,
    git_head: str | None = None,
    dirty: bool | None = None,
    tool_version: str | None = None,
) -> ExecutionEnvironment:
    return ExecutionEnvironment(
        cwd=cwd,
        workspace_root=workspace_root,
        git_head=git_head,
        dirty=dirty,
        tool_version=tool_version,
        python_version=platform.python_version(),
        platform=platform.platform(),
    )


def _as_text(data: Any) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def run_subprocess(
    argv: Sequence[str],
    *,
    cwd: str,
    timeout_seconds: int,
    env: dict[str, str] | None = None,
    workspace_root: str | None = None,
    git_head: str | None = None,
    dirty: bool | None = None,
) -> CompletedExecution:
    """默认执行器：本地 subprocess（不经沙箱；Agent 层可注入带沙箱执行器）。"""
    args = tuple(str(a) for a in argv)
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    started = time.monotonic()
    from xsgent.agent.process_environment import build_target_env

    merged_env = build_target_env(
        profile="toolchain",
        overrides=env,
    ).env
    root = workspace_root or cwd
    try:
        proc = subprocess.run(
            list(args),
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            env=merged_env,
            check=False,
        )
    except FileNotFoundError:
        return CompletedExecution(
            argv=args,
            cwd=cwd,
            exit_code=None,
            stdout="",
            stderr=f"找不到可执行文件：{args[0] if args else ''}",
            duration_ms=int((time.monotonic() - started) * 1000),
            started_at=started_at,
            environment=make_environment(cwd, root, git_head=git_head, dirty=dirty),
            tool_missing=True,
        )
    except subprocess.TimeoutExpired as exc:
        return CompletedExecution(
            argv=args,
            cwd=cwd,
            exit_code=None,
            stdout=_as_text(exc.stdout),
            stderr=_as_text(exc.stderr),
            duration_ms=int((time.monotonic() - started) * 1000),
            started_at=started_at,
            environment=make_environment(cwd, root, git_head=git_head, dirty=dirty),
            timed_out=True,
        )
    except OSError as exc:
        return CompletedExecution(
            argv=args,
            cwd=cwd,
            exit_code=None,
            stdout="",
            stderr=f"执行失败：{exc}",
            duration_ms=int((time.monotonic() - started) * 1000),
            started_at=started_at,
            environment=make_environment(cwd, root, git_head=git_head, dirty=dirty),
            tool_missing=False,
        )
    return CompletedExecution(
        argv=args,
        cwd=cwd,
        exit_code=proc.returncode,
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
        duration_ms=int((time.monotonic() - started) * 1000),
        started_at=started_at,
        environment=make_environment(cwd, root, git_head=git_head, dirty=dirty),
    )


def _skipped_report(
    adapter: VerificationAdapter, context: VerificationContext
) -> VerificationReport:
    rid = new_report_id()
    execution = replace(
        make_execution_stub(context),
        command_id=rid,
        argv=(),
    )
    return VerificationReport(
        report_id=rid,
        task_id=context.task_id,
        status=VerificationStatus.SKIPPED,
        tool=adapter.name,
        execution=execution,
        summary=f"{adapter.name}: 当前范围无适用目标，已跳过",
        execution_scope=context.execution_scope(),
        affected_scope=tuple(context.changed_files)[:100],
        display_scope=context.execution_scope(),
    )


def make_execution_stub(context: VerificationContext) -> Any:
    from xsgent.agent.verification.models import ExecutionMetadata

    return ExecutionMetadata(
        command_id="",
        argv=(),
        cwd=str(context.root),
        started_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        duration_ms=0,
        environment=make_environment(
            str(context.root),
            str(context.resolved_workspace()),
            git_head=context.git_head,
            dirty=context.dirty,
        ),
        evidence_ref=None,
        exit_code=None,
    )


def _terminal_status_for(completed: CompletedExecution) -> VerificationStatus | None:
    if completed.cancelled:
        return VerificationStatus.CANCELLED
    if completed.denied:
        return VerificationStatus.DENIED
    if completed.tool_missing:
        return VerificationStatus.TOOL_MISSING
    if completed.timed_out:
        return VerificationStatus.TIMED_OUT
    return None


def _default_action(status: VerificationStatus, tool: str) -> str | None:
    if status is VerificationStatus.FAILED:
        return f"按 {tool} 的诊断/失败项修复后重跑验证"
    if status is VerificationStatus.TOOL_MISSING:
        return f"安装或选择替代的 {tool} 可执行文件后重试"
    if status is VerificationStatus.TIMED_OUT:
        return "缩小验证范围、提高 --timeout-seconds 或放入后台执行"
    if status is VerificationStatus.PARSE_FAILED:
        return "查看 raw_evidence_refs 指向的原始输出；不要假定检查通过"
    if status is VerificationStatus.DENIED:
        return "在允许的执行环境中运行验证，或申请所需权限"
    if status is VerificationStatus.CANCELLED:
        return "操作已取消"
    return None


def finalize_report(
    report: VerificationReport,
    completed: CompletedExecution,
    evidence_ref: str | None,
) -> VerificationReport:
    """把执行事实与解析结果合成为最终报告，确保不可能误报 clean。"""
    execution = replace(
        report.execution,
        command_id=report.report_id,
        argv=completed.argv,
        cwd=completed.cwd,
        started_at=completed.started_at,
        duration_ms=completed.duration_ms,
        environment=completed.environment,
        evidence_ref=evidence_ref,
        exit_code=completed.exit_code,
    )
    status = _terminal_status_for(completed) or report.status
    has_error_diag = any(d.severity.lower() == "error" for d in report.diagnostics)
    has_failure_detail = bool(report.failures) or has_error_diag
    if status is VerificationStatus.PASSED:
        if has_failure_detail:
            # 解析出失败诊断/用例时绝不报告 passed
            status = VerificationStatus.FAILED
        elif completed.exit_code not in (0, None):
            # 非零退出码且无法解析失败详情：fail-closed
            status = (
                VerificationStatus.FAILED
                if report.failures
                else VerificationStatus.PARSE_FAILED
            )
    elif (
        status is VerificationStatus.FAILED
        and not has_failure_detail
        and completed.exit_code in (0, None)
    ):
        # 适配器报告失败却既无失败项又退出码为 0：标记解析失败避免矛盾
        status = VerificationStatus.PARSE_FAILED
    diagnostics = report.diagnostics[:MAX_REPORT_DIAGNOSTICS]
    failures = report.failures[:MAX_REPORT_FAILURES]
    refs = report.raw_evidence_refs
    if evidence_ref and evidence_ref not in refs:
        refs = (*refs, evidence_ref)
    actions = list(report.next_actions[:5])
    if status is not VerificationStatus.PASSED and not actions:
        default_action = _default_action(status, report.tool)
        if default_action:
            actions = [default_action]
    return replace(
        report,
        status=status,
        execution=execution,
        diagnostics=diagnostics,
        failures=failures,
        raw_evidence_refs=refs,
        next_actions=tuple(actions)[:5],
    )


def run_adapter(
    adapter: VerificationAdapter,
    context: VerificationContext,
    *,
    executor: Executor | None = None,
    evidence_dir: Path | None = None,
) -> VerificationReport:
    """运行单个适配器：生成命令、执行、留底原文、解析并归一同一种状态。"""
    context = replace(context, args=context.args.model_copy(update={
        "output_budget": clamp_output_budget(context.args.output_budget)
    }))
    argv = adapter.build_argv(context.args, context)
    if not argv:
        return _skipped_report(adapter, context)
    timeout = clamp_timeout(context.args.timeout_seconds)
    run = executor if executor is not None else run_subprocess
    completed = run(
        argv,
        cwd=str(context.root),
        timeout_seconds=timeout,
        env=dict(context.env),
        workspace_root=str(context.resolved_workspace()),
        git_head=context.git_head,
        dirty=context.dirty,
    )
    evidence_ref: str | None = None
    raw = completed.combined_output()
    if raw:
        with contextlib.suppress(OSError):
            evidence_ref = save_evidence(raw, evidence_dir)
    report = adapter.parse(completed, context)
    return finalize_report(report, completed, evidence_ref)


def run_adapters(
    adapters: Sequence[VerificationAdapter],
    context: VerificationContext,
    *,
    executor: Executor | None = None,
    evidence_dir: Path | None = None,
) -> list[VerificationReport]:
    if len(adapters) <= 1 or executor is not None or context.args.serial:
        return [
            run_adapter(adapter, context, executor=executor, evidence_dir=evidence_dir)
            for adapter in adapters
        ]
    with ThreadPoolExecutor(max_workers=len(adapters), thread_name_prefix="xsgent-verify") as pool:
        futures = [
            pool.submit(run_adapter, adapter, context, executor=executor, evidence_dir=evidence_dir)
            for adapter in adapters
        ]
        return [future.result() for future in futures]


def verify_args_defaults() -> VerifyArgs:
    return VerifyArgs()
