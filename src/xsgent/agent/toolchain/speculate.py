"""推测执行：多候选假设在隔离环境中按同一验收口径并行比较（设计 0024 §5 表第 5 行）。

- 所有假设从**同一 ``base_commit``** 在各自独立的临时 git worktree 中执行（``git worktree add
  --detach``），执行结束立即回收，不合并、不修改共享主线，也不会因某条探索路径扩大授权；
- 所有假设使用**同一套验收条件**（由 ``acceptance`` + ``acceptance_criteria`` 计算指纹固定），
  若执行器返回了不同验收指纹则直接判为不合法，避免“给不同路径选不同标准”；
- 限制总预算：最大并发 ``max_concurrency``、步数 ``max_steps``、token ``max_tokens`` 与总耗时
  ``max_time_seconds``；预算不足的假设明确标为 ``budget_exhausted``，不静默跳过；
- 汇总每个假设的结果与证据，并按统一口径给出能否区分各假设的明确结论（唯一胜出 / 并列 /
  全部失败 / 不确定 / 预算耗尽）。是否采纳某假设由模型或用户决定。
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from xsgent.agent.git_state import GitStateError, Repo, ensure_excluded, open_repo
from xsgent.agent.toolchain.fork import acceptance_fingerprint
from xsgent.agent.toolchain.runner import CheckRunner, ExecSpec, RawExecution, SandboxedRunner
from xsgent.agent.tools import ToolContext, shell_argv

ANALYSIS_RELATIVE_DIR = Path(".xsgent") / "analysis"
SPECULATE_WORK_RELATIVE_DIR = ANALYSIS_RELATIVE_DIR / "worktrees"
MAX_OUTPUT_EXCERPT = 400

ERR_SPECULATE_NOT_GIT = "SPECULATE_NOT_GIT_REPO"
ERR_SPECULATE_BAD_BASE = "SPECULATE_BAD_BASE_COMMIT"
ERR_SPECULATE_INVALID = "SPECULATE_INVALID"
ERR_SPECULATE_WORKTREE_FAILED = "SPECULATE_WORKTREE_FAILED"

HypothesisExecutor = Callable[
    ["HypothesisSpec", Path], "HypothesisOutcome | Awaitable[HypothesisOutcome]"
]


class SpeculateError(Exception):
    """推测执行错误：带稳定错误码与恢复建议。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        next_action: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}：{message}")
        self.code = code
        self.message = message
        self.next_action = next_action
        self.data = data or {}

    def to_dict(self) -> dict[str, Any]:
        """导出结构化错误信息。"""
        return {
            "ok": False,
            "error": {"code": self.code, "message": self.message},
            "next_action": self.next_action,
            "data": self.data,
        }


def _clip(text: str, limit: int = MAX_OUTPUT_EXCERPT) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "…"


class HypothesisSpec(BaseModel):
    """一个候选假设：描述、可选执行命令与预算估算。"""

    hypothesis_id: str = Field(description="假设唯一标识（如 H1）。")
    description: str = Field(default="", description="假设说明，供模型解释取舍。")
    argv: list[str] | None = Field(
        default=None,
        description="验证假设的命令 argv（不经 shell）；与 command 二选一；注入执行器时可省略。",
    )
    command: str | None = Field(
        default=None,
        description="验证假设的命令字符串（经平台 shell 包装）；与 argv 二选一。",
    )
    estimated_steps: int = Field(
        default=1, ge=1, le=100, description="预估消耗步数（用于预算预留）。"
    )
    estimated_tokens: int = Field(
        default=0, ge=0, le=10_000_000, description="预估消耗 token（用于预算预留）。"
    )

    @model_validator(mode="after")
    def _check_id(self) -> HypothesisSpec:
        if not self.hypothesis_id.strip():
            raise ValueError("hypothesis_id 不能为空")
        return self


class HypothesisOutcome(BaseModel):
    """执行器返回的单个假设结果（可附带验收指纹与预算消耗）。"""

    passed: bool | None = Field(
        default=None,
        description="按统一验收口径是否通过；None 表示结果不确定（超时/执行错误）。",
    )
    evidence: str = Field(default="", description="支持结论的证据摘要或引用。")
    notes: list[str] = Field(default_factory=list, description="补充说明/不确定点。")
    steps: int | None = Field(default=None, ge=0, description="实际消耗步数；None 用预估。")
    tokens: int | None = Field(default=None, ge=0, description="实际消耗 token；None 用预估。")
    duration_ms: int = Field(default=0, ge=0, description="执行耗时毫秒。")
    acceptance_fingerprint: str | None = Field(
        default=None,
        description="可选：执行器声明的验收标准指纹；与统一口径不一致时判为不合法。",
    )


class HypothesisResult(BaseModel):
    """一个假设在推测执行中的完整结果。"""

    hypothesis_id: str
    description: str = ""
    status: Literal["completed", "budget_exhausted", "timeout", "error"]
    passed: bool | None = None
    evidence: str = ""
    notes: list[str] = Field(default_factory=list)
    steps: int = 0
    tokens: int = 0
    duration_ms: int = 0
    worktree_isolated: bool = True
    error: str | None = None


class SpeculationBudget(BaseModel):
    """总预算与实际消耗。"""

    max_concurrency: int
    max_steps: int
    max_tokens: int
    max_time_seconds: float
    steps_used: int = 0
    tokens_used: int = 0
    elapsed_ms: int = 0
    hypotheses_total: int = 0
    hypotheses_executed: int = 0
    hypotheses_skipped: int = 0
    peak_concurrency: int = 0


class SpeculationReport(BaseModel):
    """推测执行报告：每假设结果、预算消耗与可区分性结论。"""

    base_commit: str
    acceptance: list[str] = Field(default_factory=list)
    acceptance_fingerprint: str
    status: Literal[
        "distinguished",
        "tied",
        "all_failed",
        "inconclusive",
        "budget_exhausted",
    ]
    discriminable: bool = False
    winner_id: str | None = None
    results: list[HypothesisResult] = Field(default_factory=list)
    budget: SpeculationBudget
    note: str = ""


class SpeculationRequest(BaseModel):
    """一次推测执行请求：统一基准、候选假设、统一验收与总预算。"""

    base_commit: str = Field(default="HEAD", description="统一基准提交/引用（所有假设的起点）。")
    hypotheses: list[HypothesisSpec] = Field(
        description="候选假设列表（hypothesis_id 不可重复）。"
    )
    acceptance: list[str] = Field(description="统一验收条目列表（非空，所有假设完全相同）。")
    acceptance_criteria: dict[str, Any] = Field(
        default_factory=dict, description="附加的统一验收标准（参与验收指纹）。"
    )
    max_concurrency: int = Field(default=2, ge=1, le=16, description="最大并行假设数。")
    max_steps: int = Field(default=16, ge=1, le=1000, description="总步数预算上限。")
    max_tokens: int = Field(
        default=0, ge=0, le=100_000_000, description="总 token 预算上限；0 表示不限制 token。"
    )
    max_time_seconds: float = Field(
        default=300.0, gt=0, le=3600.0, description="总耗时预算上限（秒）。"
    )
    timeout_seconds: float = Field(
        default=120.0, gt=0, le=600.0, description="单个假设执行允许的最大耗时（秒）。"
    )

    @model_validator(mode="after")
    def _check(self) -> SpeculationRequest:
        if not self.hypotheses:
            raise ValueError("hypotheses 不能为空")
        ids = [item.hypothesis_id for item in self.hypotheses]
        if len(set(ids)) != len(ids):
            raise ValueError("hypothesis_id 不能重复")
        if not self.acceptance:
            raise ValueError("acceptance 不能为空（所有假设必须使用同一套验收条件）")
        return self


class SpeculationRunner:
    """在隔离 worktree 中并行执行候选假设并比较统一验收结果。"""

    def __init__(
        self,
        root: Path,
        *,
        runner: CheckRunner | None = None,
        context: ToolContext | None = None,
        executor: HypothesisExecutor | None = None,
        work_dir: Path | None = None,
    ) -> None:
        self.root = root.resolve()
        self.runner: CheckRunner = runner or SandboxedRunner()
        self.context = context
        self.executor = executor
        self.work_dir = work_dir

    def _require_repo(self) -> Repo:
        repo = open_repo(self.root, allow_shadow=False)
        if repo is None:
            raise SpeculateError(
                ERR_SPECULATE_NOT_GIT,
                f"目录不是 git 仓库：{self.root}",
                next_action="在 git 仓库内使用推测执行，并先提交 base_commit",
            )
        return repo

    def _resolve_base(self, repo: Repo, ref: str) -> str:
        if not ref.strip():
            raise SpeculateError(ERR_SPECULATE_BAD_BASE, "base_commit 为空")
        try:
            sha = repo.run("rev-parse", "--verify", f"{ref}^{{commit}}", isolate=True).strip()
        except GitStateError as exc:
            raise SpeculateError(
                ERR_SPECULATE_BAD_BASE,
                f"无法解析基准提交：{ref}（{exc}）",
                next_action="确认 base_commit 存在且可解析",
            ) from exc
        if not sha:
            raise SpeculateError(ERR_SPECULATE_BAD_BASE, f"无法解析基准提交：{ref}")
        return sha

    def _child_context(self, base: ToolContext | None, path: Path) -> ToolContext:
        if base is None:
            return ToolContext(root=path, confine=False)
        return ToolContext(
            root=path,
            confine=base.confine,
            policy=base.policy,
            provider=base.provider,
        )

    def _create_worktree(self, repo: Repo, base_sha: str, tag: str) -> Path:
        parent = self.work_dir or (self.root / SPECULATE_WORK_RELATIVE_DIR)
        parent.mkdir(parents=True, exist_ok=True)
        ensure_excluded(repo, "/.xsgent/")
        path = parent / f"spec-{tag}-{uuid.uuid4().hex[:8]}"
        try:
            repo.run("worktree", "add", "--detach", str(path), base_sha, isolate=True)
        except GitStateError as exc:
            raise SpeculateError(
                ERR_SPECULATE_WORKTREE_FAILED,
                f"创建假设 {tag} 的隔离 worktree 失败：{exc}",
                next_action="检查 git worktree 状态后重试",
            ) from exc
        return path

    def _cleanup_worktree(self, repo: Repo, path: Path) -> None:
        with contextlib.suppress(GitStateError):
            repo.run("worktree", "remove", "--force", str(path), check=False, isolate=True)
        with contextlib.suppress(GitStateError):
            repo.run("worktree", "prune", check=False, isolate=True)
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)

    async def _default_execute(
        self,
        spec: HypothesisSpec,
        worktree: Path,
        request: SpeculationRequest,
        context: ToolContext | None,
    ) -> HypothesisOutcome:
        if spec.argv:
            argv = list(spec.argv)
        elif spec.command and spec.command.strip():
            argv = shell_argv(spec.command)
        else:
            raise SpeculateError(
                ERR_SPECULATE_INVALID,
                f"假设 {spec.hypothesis_id} 缺少 argv/command 且未注入执行器",
                next_action="为假设提供 argv/command，或注入自定义 executor",
            )
        child = self._child_context(context or self.context, worktree)
        raw = await self.runner.run(
            ExecSpec(
                name=f"speculate-{spec.hypothesis_id}",
                source="speculate",
                argv=argv,
                timeout_seconds=request.timeout_seconds,
            ),
            child,
        )
        return self._outcome_from_raw(raw, spec)

    def _outcome_from_raw(self, raw: RawExecution, spec: HypothesisSpec) -> HypothesisOutcome:
        output = "\n".join(part for part in (raw.stdout, raw.stderr, raw.error or "") if part)
        evidence = _clip(f"exit_code={raw.exit_code}；{output}")
        if raw.timed_out or raw.denied or raw.missing or raw.error is not None:
            return HypothesisOutcome(
                passed=None,
                evidence=evidence or "执行超时/被拒/出错，结果不确定",
                notes=["命令未正常完成，按不确定处理"],
                steps=spec.estimated_steps,
                tokens=spec.estimated_tokens,
                duration_ms=raw.duration_ms,
            )
        return HypothesisOutcome(
            passed=raw.exit_code == 0,
            evidence=evidence,
            steps=spec.estimated_steps,
            tokens=spec.estimated_tokens,
            duration_ms=raw.duration_ms,
        )

    async def run(
        self,
        request: SpeculationRequest,
        *,
        context: ToolContext | None = None,
        executor: HypothesisExecutor | None = None,
    ) -> SpeculationReport:
        """并行运行候选假设并返回统一口径比较报告。"""
        repo = self._require_repo()
        base_sha = self._resolve_base(repo, request.base_commit)
        fingerprint = acceptance_fingerprint(request.acceptance, request.acceptance_criteria)
        active_executor = executor or self.executor

        semaphore = asyncio.Semaphore(request.max_concurrency)
        lock = asyncio.Lock()
        started = time.monotonic()
        deadline = started + request.max_time_seconds
        steps_used = 0
        tokens_used = 0
        active_count = 0
        peak_concurrency = 0
        skipped = 0

        async def run_one(spec: HypothesisSpec) -> HypothesisResult:
            nonlocal steps_used, tokens_used, active_count, peak_concurrency, skipped
            est_steps = spec.estimated_steps
            est_tokens = spec.estimated_tokens
            async with lock:
                remaining_time = deadline - time.monotonic()
                token_exceeded = (
                    request.max_tokens > 0 and tokens_used + est_tokens > request.max_tokens
                )
                steps_exceeded = steps_used + est_steps > request.max_steps
                if remaining_time <= 0 or token_exceeded or steps_exceeded:
                    skipped += 1
                    reasons: list[str] = []
                    if remaining_time <= 0:
                        reasons.append("总耗时预算耗尽")
                    if steps_exceeded:
                        reasons.append("步数预算耗尽")
                    if token_exceeded:
                        reasons.append("token 预算耗尽")
                    return HypothesisResult(
                        hypothesis_id=spec.hypothesis_id,
                        description=spec.description,
                        status="budget_exhausted",
                        passed=None,
                        evidence="；".join(reasons) + "，该假设未执行",
                        notes=["预算耗尽：未执行，不能视为失败或通过"],
                        error="BUDGET_EXHAUSTED",
                    )
                steps_used += est_steps
                tokens_used += est_tokens

            worktree: Path | None = None
            try:
                worktree = self._create_worktree(repo, base_sha, spec.hypothesis_id)
            except SpeculateError as exc:
                async with lock:
                    steps_used -= est_steps
                    tokens_used -= est_tokens
                return HypothesisResult(
                    hypothesis_id=spec.hypothesis_id,
                    description=spec.description,
                    status="error",
                    passed=None,
                    evidence=f"隔离环境创建失败：{exc.message}",
                    error=exc.code,
                )

            outcome: HypothesisOutcome | None = None
            status: Literal["completed", "timeout", "error"] = "completed"
            error_code: str | None = None
            notes: list[str] = []
            evidence = ""
            try:
                async with semaphore:
                    async with lock:
                        active_count += 1
                        peak_concurrency = max(peak_concurrency, active_count)
                    try:
                        remaining = deadline - time.monotonic()
                        per_run_timeout = min(request.timeout_seconds, max(remaining, 0.01))
                        if active_executor is not None:
                            raw_outcome = active_executor(spec, worktree)
                            if inspect.isawaitable(raw_outcome):
                                raw_outcome = await asyncio.wait_for(
                                    raw_outcome, timeout=per_run_timeout
                                )
                        else:
                            raw_outcome = await asyncio.wait_for(
                                self._default_execute(spec, worktree, request, context),
                                timeout=per_run_timeout,
                            )
                        if not isinstance(raw_outcome, HypothesisOutcome):
                            raise TypeError("执行器必须返回 HypothesisOutcome")
                        outcome = raw_outcome
                    except TimeoutError:
                        status = "timeout"
                        error_code = "SPECULATE_TIMEOUT"
                        evidence = "假设执行超过单次或总耗时预算，结果不确定"
                        notes.append("超时按不确定处理，不判为失败或通过")
                    except SpeculateError as exc:
                        status = "error"
                        error_code = exc.code
                        evidence = exc.message
                    except Exception as exc:  # 执行器异常不击穿整个推测执行
                        status = "error"
                        error_code = "SPECULATE_EXECUTOR_ERROR"
                        evidence = f"执行器异常：{exc}"
                    finally:
                        async with lock:
                            active_count -= 1
            finally:
                self._cleanup_worktree(repo, worktree)

            passed: bool | None = None
            actual_steps = est_steps
            actual_tokens = est_tokens
            duration_ms = 0
            if status == "completed" and outcome is not None:
                actual_steps = outcome.steps if outcome.steps is not None else est_steps
                actual_tokens = outcome.tokens if outcome.tokens is not None else est_tokens
                duration_ms = outcome.duration_ms
                evidence = outcome.evidence
                notes.extend(outcome.notes)
                if (
                    outcome.acceptance_fingerprint is not None
                    and outcome.acceptance_fingerprint != fingerprint
                ):
                    status = "error"
                    error_code = "SPECULATE_ACCEPTANCE_MISMATCH"
                    passed = None
                    evidence = (
                        "执行器返回的验收标准指纹与统一口径不一致，拒绝接受该结果："
                        f"expected={fingerprint[:12]} actual={outcome.acceptance_fingerprint[:12]}"
                    )
                else:
                    passed = outcome.passed
            async with lock:
                steps_used += actual_steps - est_steps
                tokens_used += actual_tokens - est_tokens
            return HypothesisResult(
                hypothesis_id=spec.hypothesis_id,
                description=spec.description,
                status=status,
                passed=passed,
                evidence=evidence,
                notes=notes,
                steps=actual_steps if status != "error" or outcome is not None else 0,
                tokens=actual_tokens if status != "error" or outcome is not None else 0,
                duration_ms=duration_ms,
                error=error_code,
            )

        results = list(await asyncio.gather(*(run_one(spec) for spec in request.hypotheses)))
        elapsed_ms = int((time.monotonic() - started) * 1000)
        executed = [item for item in results if item.status == "completed"]
        unfinished = [item for item in results if item.status != "completed"]
        passed_items = [item for item in executed if item.passed is True]
        failed_items = [item for item in executed if item.passed is False]
        unknown_items = [item for item in executed if item.passed is None]

        status_out: Literal[
            "distinguished", "tied", "all_failed", "inconclusive", "budget_exhausted"
        ]
        winner_id: str | None = None
        if not executed and all(item.status == "budget_exhausted" for item in results):
            status_out = "budget_exhausted"
            note_tail = "全部假设因预算耗尽未执行，无法比较；请提高预算或拆分任务。"
        elif unfinished or unknown_items:
            status_out = "inconclusive"
            passed_ids = [item.hypothesis_id for item in passed_items]
            note_tail = "存在未完成/超时/出错或结果不确定的假设，无法按统一口径区分全部假设"
            if passed_ids:
                note_tail += f"；目前通过候选：{passed_ids}"
            note_tail += "。"
        elif len(passed_items) == 1 and len(failed_items) == len(results) - 1:
            status_out = "distinguished"
            winner_id = passed_items[0].hypothesis_id
            note_tail = f"仅假设 {winner_id} 通过统一验收，其余假设明确失败，可按统一口径区分。"
        elif not passed_items:
            status_out = "all_failed"
            note_tail = "全部假设均未通过统一验收，无胜出假设；需重新提出假设。"
        elif len(passed_items) == len(results):
            status_out = "tied"
            note_tail = "全部假设均通过统一验收，当前口径无法唯一区分优劣，需补充可区分验收条件。"
        else:
            status_out = "tied"
            note_tail = (
                f"多个假设同时通过统一验收（{[item.hypothesis_id for item in passed_items]}），"
                "无法唯一区分，需补充验收条件。"
            )

        budget = SpeculationBudget(
            max_concurrency=request.max_concurrency,
            max_steps=request.max_steps,
            max_tokens=request.max_tokens,
            max_time_seconds=request.max_time_seconds,
            steps_used=steps_used,
            tokens_used=tokens_used,
            elapsed_ms=elapsed_ms,
            hypotheses_total=len(results),
            hypotheses_executed=len(executed),
            hypotheses_skipped=skipped,
            peak_concurrency=peak_concurrency,
        )
        note = (
            "各假设只在同一 base_commit 的独立临时 worktree 中并行执行，未合并或修改共享主线，"
            "也未扩大任何授权；按同一验收口径判定，是否采纳某假设由模型/用户决定。"
            + note_tail
        )
        return SpeculationReport(
            base_commit=base_sha,
            acceptance=list(request.acceptance),
            acceptance_fingerprint=fingerprint,
            status=status_out,
            discriminable=status_out == "distinguished",
            winner_id=winner_id,
            results=results,
            budget=budget,
            note=note,
        )
