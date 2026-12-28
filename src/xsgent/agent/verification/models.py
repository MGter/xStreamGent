"""可信 Harness 验证协议的数据模型（设计 0028 §4–§5）。

所有验证工具共享统一执行外壳（状态、执行环境、证据引用、预算），
各工具的领域结果保留在 ``diagnostics`` / ``failures`` 里，不强行合并语义。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, cast


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class VerificationStatus(StrEnum):
    """一次验证执行的可信状态（解析失败/超时/拒绝绝不等于通过）。"""

    PASSED = "passed"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    TOOL_MISSING = "tool_missing"
    PARSE_FAILED = "parse_failed"
    DENIED = "denied"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


VALID_VERIFICATION_STATUSES: frozenset[str] = frozenset(s.value for s in VerificationStatus)
# 被视为“未通过或未完成”的状态（用于门禁判定，skipped 不算失败也不算通过）
FAILURE_STATUSES: frozenset[VerificationStatus] = frozenset(
    {
        VerificationStatus.FAILED,
        VerificationStatus.TIMED_OUT,
        VerificationStatus.TOOL_MISSING,
        VerificationStatus.PARSE_FAILED,
        VerificationStatus.DENIED,
        VerificationStatus.CANCELLED,
        VerificationStatus.UNKNOWN,
    }
)


@dataclass(frozen=True)
class ExecutionEnvironment:
    """验证执行环境：用于回放与比较，不把环境差异伪装成确定性结果。"""

    cwd: str
    workspace_root: str
    git_head: str | None = None
    dirty: bool | None = None
    tool_version: str | None = None
    python_version: str | None = None
    platform: str | None = None
    seed: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cwd": self.cwd,
            "workspace_root": self.workspace_root,
            "git_head": self.git_head,
            "dirty": self.dirty,
            "tool_version": self.tool_version,
            "python_version": self.python_version,
            "platform": self.platform,
            "seed": self.seed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExecutionEnvironment:
        return cls(
            cwd=str(data.get("cwd") or ""),
            workspace_root=str(data.get("workspace_root") or ""),
            git_head=_opt_str(data.get("git_head")),
            dirty=bool(data["dirty"]) if isinstance(data.get("dirty"), bool) else None,
            tool_version=_opt_str(data.get("tool_version")),
            python_version=_opt_str(data.get("python_version")),
            platform=_opt_str(data.get("platform")),
            seed=int(data["seed"]) if isinstance(data.get("seed"), int) else None,
        )


@dataclass(frozen=True)
class ExecutionMetadata:
    """单次命令执行的元数据（不含完整原始输出，原始输出走证据引用）。"""

    command_id: str
    argv: tuple[str, ...]
    cwd: str
    started_at: str
    duration_ms: int
    environment: ExecutionEnvironment
    evidence_ref: str | None = None
    exit_code: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "argv": list(self.argv),
            "cwd": self.cwd,
            "started_at": self.started_at,
            "duration_ms": self.duration_ms,
            "environment": self.environment.to_dict(),
            "evidence_ref": self.evidence_ref,
            "exit_code": self.exit_code,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ExecutionMetadata:
        raw_argv = data.get("argv") or []
        raw_exit = data.get("exit_code")
        raw_env = data.get("environment")
        env_data: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
        return cls(
            command_id=str(data.get("command_id") or ""),
            argv=tuple(str(x) for x in raw_argv) if isinstance(raw_argv, list) else (),
            cwd=str(data.get("cwd") or ""),
            started_at=str(data.get("started_at") or ""),
            duration_ms=int(data.get("duration_ms") or 0),
            environment=ExecutionEnvironment.from_dict(env_data),
            evidence_ref=_opt_str(data.get("evidence_ref")),
            exit_code=(
                raw_exit
                if isinstance(raw_exit, int) and not isinstance(raw_exit, bool)
                else None
            ),
        )


@dataclass(frozen=True)
class Diagnostic:
    """单条静态诊断（ruff / pyright 等）。"""

    file: str
    line: int | None = None
    column: int | None = None
    severity: str = "error"
    rule: str = ""
    message: str = ""
    fix: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "line": self.line,
            "column": self.column,
            "severity": self.severity,
            "rule": self.rule,
            "message": self.message,
            "fix": self.fix,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Diagnostic:
        raw_line = data.get("line")
        raw_col = data.get("column")
        return cls(
            file=str(data.get("file") or ""),
            line=raw_line if isinstance(raw_line, int) and not isinstance(raw_line, bool) else None,
            column=raw_col if isinstance(raw_col, int) and not isinstance(raw_col, bool) else None,
            severity=str(data.get("severity") or "error"),
            rule=str(data.get("rule") or ""),
            message=str(data.get("message") or ""),
            fix=str(data.get("fix") or ""),
        )


@dataclass(frozen=True)
class Failure:
    """单条结构化失败（测试用例、错误或不可解析结果）。"""

    case: str
    message: str = ""
    kind: str = "test"  # test / error / lint / type
    file: str = ""
    outcome: str = "failed"  # failed / error
    thread: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "case": self.case,
            "message": self.message,
            "kind": self.kind,
            "file": self.file,
            "outcome": self.outcome,
            "thread": self.thread,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Failure:
        return cls(
            case=str(data.get("case") or ""),
            message=str(data.get("message") or ""),
            kind=str(data.get("kind") or "test"),
            file=str(data.get("file") or ""),
            outcome=str(data.get("outcome") or "failed"),
            thread=str(data.get("thread") or ""),
        )


@dataclass(frozen=True)
class VerificationReport:
    """统一验证报告：摘要给模型，原始证据留在证据存储。"""

    report_id: str
    task_id: str | None
    status: VerificationStatus
    tool: str
    execution: ExecutionMetadata
    summary: str
    diagnostics: tuple[Diagnostic, ...] = ()
    failures: tuple[Failure, ...] = ()
    next_actions: tuple[str, ...] = ()
    raw_evidence_refs: tuple[str, ...] = ()
    execution_scope: str = ""
    affected_scope: tuple[str, ...] = ()
    display_scope: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "task_id": self.task_id,
            "status": self.status.value,
            "tool": self.tool,
            "execution": self.execution.to_dict(),
            "summary": self.summary,
            "diagnostics": [d.to_dict() for d in self.diagnostics],
            "failures": [f.to_dict() for f in self.failures],
            "next_actions": list(self.next_actions),
            "raw_evidence_refs": list(self.raw_evidence_refs),
            "execution_scope": self.execution_scope,
            "affected_scope": list(self.affected_scope),
            "display_scope": self.display_scope,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VerificationReport:
        raw_status = str(data.get("status") or "parse_failed")
        status: VerificationStatus = (
            VerificationStatus(raw_status)
            if raw_status in VALID_VERIFICATION_STATUSES
            else VerificationStatus.PARSE_FAILED
        )
        raw_diags = data.get("diagnostics") or []
        raw_fails = data.get("failures") or []
        raw_refs = data.get("raw_evidence_refs") or []
        raw_affected = data.get("affected_scope") or []
        raw_execution = data.get("execution")
        execution_data: dict[str, Any] = raw_execution if isinstance(raw_execution, dict) else {}
        return cls(
            report_id=str(data.get("report_id") or ""),
            task_id=_opt_str(data.get("task_id")),
            status=status,
            tool=str(data.get("tool") or ""),
            execution=ExecutionMetadata.from_dict(execution_data),
            summary=str(data.get("summary") or ""),
            diagnostics=tuple(
                Diagnostic.from_dict(d) for d in raw_diags if isinstance(d, dict)
            ),
            failures=tuple(Failure.from_dict(f) for f in raw_fails if isinstance(f, dict)),
            next_actions=tuple(str(a) for a in data.get("next_actions") or ()),
            raw_evidence_refs=tuple(str(r) for r in raw_refs),
            execution_scope=str(data.get("execution_scope") or ""),
            affected_scope=tuple(str(a) for a in raw_affected),
            display_scope=str(data.get("display_scope") or ""),
        )

    def to_compact_dict(self) -> dict[str, Any]:
        """给审计/模型摘要用的紧凑视图：截断列表，不内嵌完整原始输出。"""
        return {
            "report_id": self.report_id,
            "task_id": self.task_id,
            "status": self.status.value,
            "tool": self.tool,
            "summary": self.summary[:400],
            "exit_code": self.execution.exit_code,
            "command": " ".join(self.execution.argv)[:400],
            "cwd": self.execution.cwd,
            "duration_ms": self.execution.duration_ms,
            "evidence_ref": self.execution.evidence_ref,
            "diagnostic_count": len(self.diagnostics),
            "failure_count": len(self.failures),
            "diagnostics": [d.to_dict() for d in self.diagnostics[:20]],
            "failures": [f.to_dict() for f in self.failures[:20]],
            "next_actions": list(self.next_actions[:5]),
        }


GuardCandidateSource = Literal["verifier", "tool", "test", "human_review", "merge_check"]
GuardCandidateCategory = Literal[
    "schema", "static_guard", "runtime_guard", "test", "verifier", "prompt_only"
]
VALID_GUARD_SOURCES: frozenset[str] = frozenset(
    {"verifier", "tool", "test", "human_review", "merge_check"}
)
VALID_GUARD_CATEGORIES: frozenset[str] = frozenset(
    {"schema", "static_guard", "runtime_guard", "test", "verifier", "prompt_only"}
)


@dataclass(frozen=True)
class GuardCandidate:
    """``harness/guard_candidate`` 事件模型（设计 0028 §5.4）。

    只提出护栏候选，不自动修改代码或自动启用规则。
    """

    task_id: str | None
    source: GuardCandidateSource
    category: GuardCandidateCategory
    reason: str
    recurrence: str
    summary: str
    evidence_refs: tuple[str, ...] = ()
    proposed_guard: str = "test"
    owner_module: str = ""
    at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": "harness/guard_candidate",
            "task_id": self.task_id,
            "source": self.source,
            "category": self.category,
            "reason": self.reason,
            "recurrence": self.recurrence,
            "summary": self.summary,
            "evidence_refs": list(self.evidence_refs),
            "proposed_guard": self.proposed_guard,
            "owner_module": self.owner_module,
            "at": self.at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GuardCandidate:
        raw_source = str(data.get("source") or "test")
        source: GuardCandidateSource = (
            cast(GuardCandidateSource, raw_source)
            if raw_source in VALID_GUARD_SOURCES
            else "test"
        )
        raw_cat = str(data.get("category") or "test")
        category: GuardCandidateCategory = (
            cast(GuardCandidateCategory, raw_cat)
            if raw_cat in VALID_GUARD_CATEGORIES
            else "test"
        )
        raw_refs = data.get("evidence_refs") or []
        return cls(
            task_id=_opt_str(data.get("task_id")),
            source=source,
            category=category,
            reason=str(data.get("reason") or ""),
            recurrence=str(data.get("recurrence") or "single"),
            summary=str(data.get("summary") or ""),
            evidence_refs=tuple(str(r) for r in raw_refs),
            proposed_guard=str(data.get("proposed_guard") or "test"),
            owner_module=str(data.get("owner_module") or ""),
            at=str(data.get("at") or now_iso()),
        )


def _opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
