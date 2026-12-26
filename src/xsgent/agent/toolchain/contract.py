"""统一执行结果契约 ``execution-result-v2``。

本模块只定义**公共外壳**与可扩展的领域条目模型：

- 四个维度相互独立：``execution``（执行状态）、``coverage``（覆盖情况）、
  ``verdict``（业务结论）、展示条数（``issues`` / ``omitted``）；
- 诊断条目与测试失败条目保留各自领域字段，不把所有领域塞进一个万能结构；
- 任何超时、工具缺失或输出不可解析都不得推导出 ``clean``；
- 旧版结果缺少执行状态时无法补证，只能返回「结论未知」并提示按新协议重跑。
"""

from __future__ import annotations

import json
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, Literal, cast

from pydantic import BaseModel, Field, ValidationError

if TYPE_CHECKING:
    from xsgent.agent.tools import ToolContext


class ExecutionState(StrEnum):
    """本轮检查进程的执行状态。"""

    COMPLETED = "completed"
    TIMEOUT = "timeout"
    ERROR = "error"


class Coverage(StrEnum):
    """计划内检查是否全部完成。"""

    COMPLETE = "complete"
    PARTIAL = "partial"


class Verdict(StrEnum):
    """业务结论；与执行状态、覆盖情况独立。"""

    CLEAN = "clean"
    ISSUES_FOUND = "issues_found"
    UNKNOWN = "unknown"


class IssueChange(StrEnum):
    """与上一轮可比基线对比后的变化分类（参考 0022 §3.4）。"""

    NEW = "new"
    UNCHANGED = "unchanged"
    MOVED = "moved"
    UNCERTAIN = "uncertain"


class ExecutionCounts(BaseModel):
    """问题计数；基线不可用时增量字段留空（None），不得猜测。"""

    total: int = 0
    new: int | None = None
    resolved: int | None = None
    unchanged: int | None = None


class DiagnosticIssue(BaseModel):
    """代码诊断条目（对齐 LSP Diagnostic 的关键字段）。"""

    kind: Literal["diagnostic"] = "diagnostic"
    source: str
    file: str
    line: int = Field(ge=1)
    column: int | None = None
    severity: str = "error"
    rule: str | None = None
    message: str
    change: IssueChange | None = None
    in_changed_files: bool = False
    fix_available: bool = False
    # 以下字段用于基线行号漂移匹配与证据展示，不参与用户可见的核心摘要
    context: str | None = None
    symbol: str | None = None


class TestFailureIssue(BaseModel):
    """测试失败条目：保留规则、用例与产物等领域字段。"""

    kind: Literal["test_failure"] = "test_failure"
    source: str = "pytest"
    file: str | None = None
    line: int | None = None
    severity: str = "error"
    rule: str = "failed"
    message: str
    change: IssueChange | None = None
    in_changed_files: bool = False
    test: str
    outcome: str = "failed"
    artifact: str | None = None
    context: str | None = None
    symbol: str | None = None


Issue = Annotated[DiagnosticIssue | TestFailureIssue, Field(discriminator="kind")]


class CheckResult(BaseModel):
    """单个检查（适配器一次调用）的执行与覆盖细节。"""

    name: str
    source: str
    kind: Literal["lint", "type", "test"] = "lint"
    execution: ExecutionState
    coverage: Coverage
    issue_count: int = 0
    exit_code: int | None = None
    error_kind: str | None = None
    detail: str = ""
    recovery: str | None = None
    inconsistent: bool = False
    duration_ms: int = 0
    argv: list[str] = Field(default_factory=list)
    scope: str = "project"


class ExecutionResult(BaseModel):
    """``execution-result-v2`` 统一执行结果契约。"""

    contract: Literal["execution-result-v2"] = "execution-result-v2"
    kind: Literal["diagnose", "verify"] = "diagnose"
    snapshot: str
    execution: ExecutionState
    coverage: Coverage
    verdict: Verdict
    checked: list[str] = Field(default_factory=list)
    baseline: str | None = None
    baseline_available: bool = False
    counts: ExecutionCounts = Field(default_factory=ExecutionCounts)
    issues: list[Issue] = Field(default_factory=list)
    omitted: int = 0
    evidence_ref: str | None = None
    checks: list[CheckResult] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    next_actions: list[str] = Field(default_factory=list)
    inconsistent: bool = False
    legacy: bool = False

    def to_contract(self) -> dict[str, Any]:
        """导出可序列化的统一契约字典。"""
        return self.model_dump(mode="json")

    def incomplete_checks(self) -> list[CheckResult]:
        """执行未完成或覆盖不完整的检查。"""
        return [
            check
            for check in self.checks
            if check.execution is not ExecutionState.COMPLETED
            or check.coverage is not Coverage.COMPLETE
        ]


def source_label(source: str) -> str:
    """检查来源的中文标签，用于摘要说明。"""
    return {
        "ruff": "Ruff 静态检查",
        "pyright": "Pyright 类型检查",
        "pytest": "测试",
    }.get(source, source)


def error_kind_label(error_kind: str | None) -> str:
    """把错误分类转成摘要中的中文说明。"""
    return {
        "timeout": "超时",
        "tool_missing": "工具缺失",
        "parse_failed": "输出无法解析",
        "denied": "被权限或沙箱拒绝",
        "unsupported_adapter": "不支持的适配器",
        "inconsistent": "状态不一致",
    }.get(error_kind or "", "执行出错")


def _status_sentence(result: ExecutionResult) -> str:
    """生成一句明确的结论说明，显式列出未完成检查。"""
    incomplete = result.incomplete_checks()
    if (
        result.execution is ExecutionState.COMPLETED
        and result.coverage is Coverage.COMPLETE
        and result.verdict is Verdict.CLEAN
        and not result.inconsistent
    ):
        return "已完成，未发现问题"
    if result.verdict is Verdict.ISSUES_FOUND:
        total = result.counts.total
        if incomplete:
            names = "、".join(
                f"{check.name}（{error_kind_label(check.error_kind)}）" for check in incomplete
            )
            return f"已发现 {total} 项问题；另有检查未完成：{names}，结论不完整"
        return f"已发现 {total} 项问题"
    if incomplete:
        names = "、".join(
            f"{check.name}（{error_kind_label(check.error_kind)}）" for check in incomplete
        )
        return f"检查未完成：{names}；结论未知"
    if result.notes:
        return f"结论未知：{result.notes[0]}"
    return "结论未知"


def _counts_line(result: ExecutionResult) -> str:
    counts = result.counts
    if result.baseline_available and counts.new is not None and counts.resolved is not None:
        unchanged = counts.unchanged if counts.unchanged is not None else 0
        return (
            f"数量：总计 {counts.total}（新增 {counts.new}、"
            f"已解决 {counts.resolved}、未变 {unchanged}）"
        )
    return f"数量：总计 {counts.total}（增量不可用）"


def _issue_line(issue: DiagnosticIssue | TestFailureIssue, *, show_change: bool) -> str:
    change = f"[{issue.change.value}] " if show_change and issue.change is not None else ""
    scope_tag = "" if issue.in_changed_files else "（未改动文件）"
    if isinstance(issue, TestFailureIssue):
        loc = issue.file or "?"
        if issue.line:
            loc = f"{loc}:{issue.line}"
        artifact = f" artifact={issue.artifact}" if issue.artifact else ""
        message = f" {issue.message}" if issue.message else ""
        return (
            f"- {change}{issue.source} {loc} rule={issue.rule} test={issue.test} "
            f"outcome={issue.outcome}{artifact}{message}{scope_tag}"
        )
    loc = f"{issue.file}:{issue.line}"
    if issue.column:
        loc += f":{issue.column}"
    rule = f" {issue.rule}" if issue.rule else ""
    fix = "（可安全自动修复）" if issue.fix_available else ""
    return f"- {change}{issue.source} {loc}{rule} {issue.message}{fix}{scope_tag}"


def render_execution_result(
    result: ExecutionResult,
    *,
    detail: Literal["brief", "summary", "full"] = "summary",
) -> str:
    """按渐进披露层级渲染结果文本。

    - ``brief``：结论、缺失检查与关键数量；
    - ``summary``：再附新增/已解决、检查明细、代表性失败与证据引用；
    - ``full``：在摘要后附完整结构化契约 JSON（原始证据仍用 result_read 回读）。
    """
    title = "诊断结果" if result.kind == "diagnose" else "验证结果"
    checked = "、".join(result.checked) if result.checked else "（无）"
    lines: list[str] = [
        f"{title}（execution-result-v2；快照 {result.snapshot}）",
        f"检查项：{checked}",
        f"结论：{result.verdict.value} — {_status_sentence(result)}",
        _counts_line(result),
    ]
    if detail == "brief":
        if result.evidence_ref:
            lines.append(f"证据：{result.evidence_ref}")
        return "\n".join(lines)

    if result.baseline_available and result.baseline:
        lines.append(f"基线：{result.baseline}（可比）")
    else:
        lines.append("基线：不可用")
    for note in result.notes:
        lines.append(f"说明：{note}")
    for check in result.checks:
        status = error_kind_label(check.error_kind) if check.error_kind else "完成"
        line = (
            f"检查 {check.name}：{status}（execution={check.execution.value}，"
            f"coverage={check.coverage.value}，问题 {check.issue_count} 项）"
        )
        if check.detail:
            line += f" — {check.detail}"
        lines.append(line)
        if check.recovery:
            lines.append(f"  恢复建议：{check.recovery}")
    if result.issues:
        lines.append("问题：")
        show_change = result.baseline_available
        for issue in result.issues:
            lines.append(_issue_line(issue, show_change=show_change))
    if result.omitted:
        lines.append(f"……其余 {result.omitted} 项已省略，完整清单见证据。")
    if result.evidence_ref:
        lines.append(
            f"证据：{result.evidence_ref}"
            "（完整记录与原始输出，用 result_read / result_search 回读）"
        )
    for action in result.next_actions:
        lines.append(f"下一步：{action}")
    if detail == "full":
        lines.append("结构化详情：")
        lines.append(json.dumps(result.to_contract(), ensure_ascii=False, indent=2))
    return "\n".join(lines)


def _legacy_issues(payload: dict[str, Any]) -> list[DiagnosticIssue]:
    """从旧版结果里尽力保留已有诊断条目（不因此宣称已完成检查）。"""
    raw = payload.get("issues") or payload.get("diagnostics")
    if not isinstance(raw, list):
        return []
    issues: list[DiagnosticIssue] = []
    for item in raw[:200]:
        if not isinstance(item, dict):
            continue
        try:
            line = int(item.get("line") or item.get("row") or 1)
        except (TypeError, ValueError):
            line = 1
        file_value = item.get("file") or item.get("filename") or ""
        if not isinstance(file_value, str) or not file_value:
            continue
        rule = item.get("rule") or item.get("code")
        message = item.get("message")
        issues.append(
            DiagnosticIssue(
                source=str(item.get("source") or "legacy"),
                file=file_value,
                line=max(1, line),
                column=item.get("column") if isinstance(item.get("column"), int) else None,
                severity=str(item.get("severity") or "error"),
                rule=str(rule) if rule else None,
                message=str(message or ""),
            )
        )
    return issues


def normalize_execution_result(
    payload: Any,
    *,
    context: ToolContext | None = None,
) -> ExecutionResult:
    """读取并规范化执行结果；旧版缺少执行状态时退回「结论未知」。

    旧结果无法补证执行状态，因此不得默认视为已完成或通过；会显式标记
    ``legacy=True``、``verdict=unknown`` 并提示按新协议重跑。
    """
    if isinstance(payload, ExecutionResult):
        return payload
    data: Any = payload
    if isinstance(payload, str):
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            data = None
    if isinstance(data, dict):
        has_v2 = data.get("contract") == "execution-result-v2" or {
            "execution",
            "coverage",
            "verdict",
            "checked",
            "snapshot",
        }.issubset(data.keys())
        if has_v2:
            try:
                return ExecutionResult.model_validate(data)
            except ValidationError:
                pass
        legacy_issues = _legacy_issues(data)
        snapshot = str(data.get("snapshot") or "legacy-unknown")
    else:
        legacy_issues = []
        snapshot = "legacy-unknown"
    result = ExecutionResult(
        kind="diagnose",
        snapshot=snapshot,
        execution=ExecutionState.ERROR,
        coverage=Coverage.PARTIAL,
        verdict=Verdict.UNKNOWN,
        checked=[],
        baseline=None,
        baseline_available=False,
        counts=ExecutionCounts(total=len(legacy_issues)),
        issues=[],
        notes=[
            "旧版结果缺少执行状态且无法补证，状态未知；不得视为已完成或通过",
            "可按 execution-result-v2 新协议重新运行 diagnose / verify 获取可信结论",
        ],
        next_actions=["按 execution-result-v2 重新运行检查，重新生成带执行状态与覆盖情况的结果"],
        legacy=True,
    )
    if context is not None:
        try:
            from xsgent.agent.result_tools import save_spill

            raw_text = json.dumps(
                payload if not isinstance(payload, ExecutionResult) else payload.to_contract(),
                ensure_ascii=False,
                default=str,
            )
            result.evidence_ref = save_spill(context, raw_text)
        except (OSError, TypeError):
            result.evidence_ref = None
    if legacy_issues:
        result.issues = cast(list[Issue], legacy_issues[:20])
        result.omitted = max(0, len(legacy_issues) - len(result.issues))
    return result


def aggregate_execution(checks: list[CheckResult]) -> ExecutionState:
    """汇总执行状态：超时优先于错误，错误优先于完成。"""
    if not checks:
        return ExecutionState.ERROR
    if any(check.execution is ExecutionState.TIMEOUT for check in checks):
        return ExecutionState.TIMEOUT
    if any(check.execution is ExecutionState.ERROR for check in checks):
        return ExecutionState.ERROR
    return ExecutionState.COMPLETED


def aggregate_coverage(checks: list[CheckResult]) -> Coverage:
    """只有计划内检查全部完成且覆盖完整时才算 complete。"""
    if not checks:
        return Coverage.PARTIAL
    if all(
        check.execution is ExecutionState.COMPLETED and check.coverage is Coverage.COMPLETE
        for check in checks
    ):
        return Coverage.COMPLETE
    return Coverage.PARTIAL


def aggregate_verdict(
    *,
    issues: list[DiagnosticIssue | TestFailureIssue],
    execution: ExecutionState,
    coverage: Coverage,
    inconsistent: bool,
) -> Verdict:
    """业务结论与执行状态独立推导：有已知问题先报问题，否则未完成绝不报 clean。"""
    if issues:
        return Verdict.ISSUES_FOUND
    if execution is ExecutionState.COMPLETED and coverage is Coverage.COMPLETE and not inconsistent:
        return Verdict.CLEAN
    return Verdict.UNKNOWN
