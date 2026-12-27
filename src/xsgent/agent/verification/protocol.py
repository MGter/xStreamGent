"""验证适配器协议、参数模型与执行上下文（设计 0028 §4.3、§6.2–§6.3）。"""

from __future__ import annotations

import itertools
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, Field, field_validator

from xsgent.agent.verification.models import (
    Diagnostic,
    ExecutionEnvironment,
    ExecutionMetadata,
    Failure,
    VerificationReport,
    VerificationStatus,
)

DEFAULT_VERIFY_TIMEOUT_SECONDS = 120
MAX_VERIFY_TIMEOUT_SECONDS = 600
DEFAULT_OUTPUT_BUDGET_CHARS = 12_000
MIN_OUTPUT_BUDGET_CHARS = 1_000
MAX_OUTPUT_BUDGET_CHARS = 50_000
MAX_REPORT_DIAGNOSTICS = 200
MAX_REPORT_FAILURES = 100
VALID_VERIFY_LEVELS: tuple[str, ...] = ("L1", "L2", "L3")
VALID_VERIFY_SCOPES: tuple[str, ...] = ("changed", "module", "all")


class VerificationRequestError(ValueError):
    """验证请求本身不合法（非法参数、未知模块等），不是测试失败。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}：{message}")
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


class VerifyArgs(BaseModel):
    """验证入口的语义参数；固定 flag 与安全选项由适配器生成。"""

    level: str = Field(default="L1", description="验证层级：L1=ruff，L2=+pyright，L3=+pytest。")
    scope: str = Field(default="changed", description="范围：changed / module / all。")
    modules: tuple[str, ...] = Field(default=(), description="scope=module 时的功能地图模块名。")
    timeout_seconds: int | None = Field(
        default=None,
        ge=1,
        le=MAX_VERIFY_TIMEOUT_SECONDS,
        description="单条验证命令超时秒数；不能绕过全局上限。",
    )
    output_budget: int = Field(
        default=DEFAULT_OUTPUT_BUDGET_CHARS,
        ge=MIN_OUTPUT_BUDGET_CHARS,
        le=MAX_OUTPUT_BUDGET_CHARS,
        description="摘要输出预算字符数。",
    )
    background: bool = Field(
        default=False,
        description="true 时必须经现有 JobManager 后台执行（脚本入口不支持）。",
    )
    base_ref: str | None = Field(
        default=None,
        description="scope=changed 时的 Git 对比基线（默认 HEAD）。",
    )
    serial: bool = Field(
        default=False,
        description="为 true 时禁用 pytest-xdist 多核并行与适配器并发执行。",
    )
    marker_expr: str | None = Field(
        default=None,
        description="传递给 pytest -m 的 marker 过滤表达式（如 'not slow'）。",
    )

    @field_validator("level")
    @classmethod
    def _validate_level(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if cleaned not in VALID_VERIFY_LEVELS:
            raise ValueError(f"level 只能是 {' / '.join(VALID_VERIFY_LEVELS)}，收到：{value!r}")
        return cleaned

    @field_validator("scope")
    @classmethod
    def _validate_scope(cls, value: str) -> str:
        cleaned = value.strip().lower()
        if cleaned not in VALID_VERIFY_SCOPES:
            raise ValueError(f"scope 只能是 {' / '.join(VALID_VERIFY_SCOPES)}，收到：{value!r}")
        return cleaned


@dataclass(frozen=True)
class VerificationContext:
    """一次验证请求的只读上下文（由调用方/应用服务构造）。"""

    root: Path
    args: VerifyArgs
    changed_files: tuple[str, ...] = ()
    module_paths: Mapping[str, str] = field(default_factory=dict)
    module_guards: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    shared_core_modules: frozenset[str] = field(default_factory=frozenset)
    artifact_dir: Path | None = None
    task_id: str | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    workspace_root: Path | None = None
    git_head: str | None = None
    dirty: bool | None = None
    scope_label: str = ""

    def resolved_workspace(self) -> Path:
        return self.workspace_root if self.workspace_root is not None else self.root

    def execution_scope(self) -> str:
        if self.scope_label:
            return self.scope_label
        if self.args.scope == "all":
            return "all"
        if self.args.scope == "module":
            return "module:" + ",".join(self.args.modules)
        return "changed"


@dataclass(frozen=True)
class CompletedExecution:
    """执行器返回的原始结果（不经解析、不做判断）。"""

    argv: tuple[str, ...]
    cwd: str
    exit_code: int | None
    stdout: str
    stderr: str
    duration_ms: int
    started_at: str
    environment: ExecutionEnvironment
    timed_out: bool = False
    cancelled: bool = False
    denied: bool = False
    tool_missing: bool = False

    def combined_output(self) -> str:
        parts = [self.stdout.rstrip("\n"), self.stderr.rstrip("\n")]
        return "\n".join(part for part in parts if part)


class VerificationAdapter(Protocol):
    """单个验证工具的适配器：生成固定命令并解析为统一报告。"""

    name: str
    level: str

    def build_argv(self, args: VerifyArgs, context: VerificationContext) -> list[str]:
        """生成完整 argv；返回空列表表示当前范围没有可验证目标（跳过执行）。"""
        ...

    def parse(
        self,
        completed: CompletedExecution,
        context: VerificationContext,
    ) -> VerificationReport: ...


def tool_prefix(context: VerificationContext) -> list[str]:
    """项目工具前缀：有 pyproject.toml 且环境提供 uv 时使用 ``uv run``。"""
    import shutil

    if (context.root / "pyproject.toml").is_file() and shutil.which("uv"):
        return ["uv", "run"]
    return []


_REPORT_SEQ = itertools.count(1)


def new_report_id() -> str:
    """生成进程内单调的报告 ID（时间戳 + 序号，便于审计排序）。"""
    millis = int(time.time() * 1000)
    return f"vr-{millis}-{next(_REPORT_SEQ)}"


def make_report(
    tool: str,
    context: VerificationContext,
    completed: CompletedExecution,
    *,
    status: VerificationStatus,
    summary: str,
    diagnostics: Sequence[Diagnostic] = (),
    failures: Sequence[Failure] = (),
    next_actions: Sequence[str] = (),
    report_id: str | None = None,
) -> VerificationReport:
    """由适配器构造报告骨架：执行元数据、证据引用与最终状态由 runner 统一填充。"""
    rid = report_id or new_report_id()
    execution = ExecutionMetadata(
        command_id=rid,
        argv=completed.argv,
        cwd=completed.cwd,
        started_at=completed.started_at,
        duration_ms=completed.duration_ms,
        environment=completed.environment,
        evidence_ref=None,
        exit_code=completed.exit_code,
    )
    return VerificationReport(
        report_id=rid,
        task_id=context.task_id,
        status=status,
        tool=tool,
        execution=execution,
        summary=summary[: context.args.output_budget],
        diagnostics=tuple(diagnostics)[:MAX_REPORT_DIAGNOSTICS],
        failures=tuple(failures)[:MAX_REPORT_FAILURES],
        next_actions=tuple(next_actions)[:5],
        raw_evidence_refs=(),
        execution_scope=context.execution_scope(),
        affected_scope=tuple(context.changed_files)[:100],
        display_scope=context.execution_scope(),
    )
