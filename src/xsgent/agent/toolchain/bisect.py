"""Git Bisect 定位回归（设计 0024 §5 表第 1 行）。

在隔离的临时 git worktree 中按提交历史做确定性二分，每步复用阶段 1 公共执行层
（:class:`CheckRunner` / :class:`SandboxedRunner`）与超时策略运行稳定复现脚本：

- 退出码为 0 判为 ``good``，非零判为 ``bad``；
- 复现脚本返回 125（git bisect 的 skip 约定）或输出命中构建失败特征时标为 ``skip``，
  绝不会误判为 ``bad``；
- 超时同样按不确定处理为 ``skip``；命令缺失/被拒/启动失败则直接报执行错误，不给出伪造结论；
- 结束时返回候选提交、完整步骤记录（每步提交与判定结果）与剩余预算，供模型解释因果关系。
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from xsgent.agent.git_state import GitStateError, Repo, ensure_excluded, open_repo
from xsgent.agent.toolchain.runner import CheckRunner, ExecSpec, RawExecution, SandboxedRunner
from xsgent.agent.toolchain.worker import run_thread_settled
from xsgent.agent.tools import ToolContext, shell_argv

BISECT_WORK_RELATIVE_DIR = Path(".xsgent") / "localize" / "worktrees"
DEFAULT_SKIP_EXIT_CODES: tuple[int, ...] = (125,)
DEFAULT_BUILD_FAILURE_PATTERNS: tuple[str, ...] = (
    "BUILD_FAILED",
    "build failed",
    "build error",
    "cannot build",
    "compile error",
)
MAX_OUTPUT_EXCERPT = 400
SKIP_EXIT_CODE = 125

ERR_BISECT_BAD_REVISION = "BISECT_BAD_REVISION"
ERR_BISECT_NOT_ANCESTOR = "BISECT_NOT_ANCESTOR"
ERR_BISECT_INVALID = "BISECT_INVALID"
ERR_BISECT_NOT_GIT = "BISECT_NOT_GIT_REPO"
ERR_BISECT_WORKTREE_FAILED = "BISECT_WORKTREE_FAILED"
ERR_BISECT_EXECUTION_FAILED = "BISECT_EXECUTION_FAILED"


class BisectError(Exception):
    """二分定位错误：带稳定错误码、恢复建议与可选结构化数据。"""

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


class BisectRequest(BaseModel):
    """一次二分定位请求：good/bad 提交与稳定复现脚本。"""

    good: str = Field(description="已知正常的提交/引用。")
    bad: str = Field(default="HEAD", description="已知出错的提交/引用（默认 HEAD）。")
    argv: list[str] | None = Field(
        default=None,
        description="复现脚本 argv 数组（不经 shell）；与 command 二选一。",
    )
    command: str | None = Field(
        default=None,
        description="复现脚本命令字符串（经平台 shell 包装）；与 argv 二选一。",
    )
    timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        le=600.0,
        description="单次复现运行超时秒数；超时按不确定 skip 处理，不判 bad。",
    )
    max_steps: int = Field(
        default=64,
        ge=1,
        le=1000,
        description="最多执行多少次复现探测（含端点校验）；耗尽则返回预算不足。",
    )
    skip_exit_codes: list[int] = Field(
        default_factory=lambda: list(DEFAULT_SKIP_EXIT_CODES),
        description="判为无法构建/跳过（skip）的退出码，默认 [125]。",
    )
    skip_patterns: list[str] = Field(
        default_factory=lambda: list(DEFAULT_BUILD_FAILURE_PATTERNS),
        description="输出命中即判 skip 的构建失败特征子串（大小写不敏感）。",
    )
    validate_endpoints: bool = Field(
        default=True,
        description="为 true 时先确认 bad 确实失败、good 确实通过，避免错误端点误导二分。",
    )


class BisectStep(BaseModel):
    """二分过程中一次复现探测记录。"""

    phase: Literal["verify_good", "verify_bad", "bisect"]
    commit: str
    verdict: Literal["good", "bad", "skip"]
    exit_code: int | None = None
    reason: str = ""
    output_excerpt: str = ""
    duration_ms: int = 0


class BisectReport(BaseModel):
    """二分定位结果：候选提交、步骤记录与剩余预算。"""

    status: Literal["found", "inconclusive", "budget_exhausted", "invalid_endpoint"]
    candidate_commit: str | None = None
    good: str
    bad: str
    total_commits: int = 0
    steps: list[BisectStep] = Field(default_factory=list)
    skipped_commits: list[str] = Field(default_factory=list)
    budget: dict[str, int] = Field(default_factory=dict)
    note: str = ""
    isolated_worktree: bool = True


def _excerpt(raw: RawExecution) -> str:
    """截取输出摘要，供模型快速判断；完整输出仍由步骤记录留存。"""
    parts = [part for part in (raw.stdout, raw.stderr, raw.error or "") if part]
    text = "\n".join(parts).strip()
    if len(text) <= MAX_OUTPUT_EXCERPT:
        return text
    return text[:MAX_OUTPUT_EXCERPT] + "…"


class BisectLocator:
    """在隔离 worktree 中二分定位引入故障的候选提交。"""

    def __init__(
        self,
        root: Path,
        *,
        runner: CheckRunner | None = None,
        repo: Repo | None = None,
        work_dir: Path | None = None,
    ) -> None:
        self.root = root.resolve()
        self.runner: CheckRunner = runner or SandboxedRunner()
        self._repo = repo
        self.work_dir = work_dir

    def _require_repo(self) -> Repo:
        if self._repo is not None:
            return self._repo
        repo = open_repo(self.root, allow_shadow=False)
        if repo is None:
            raise BisectError(
                ERR_BISECT_NOT_GIT,
                f"目录不是 git 仓库：{self.root}",
                next_action="在 git 仓库内使用 git_bisect_locate，并先提交 good/bad 版本",
            )
        return repo

    def _resolve_commit(self, repo: Repo, ref: str) -> str:
        if not ref.strip():
            raise BisectError(ERR_BISECT_BAD_REVISION, "提交引用为空")
        try:
            sha = repo.run("rev-parse", "--verify", f"{ref}^{{commit}}", isolate=True).strip()
        except GitStateError as exc:
            raise BisectError(
                ERR_BISECT_BAD_REVISION,
                f"无法解析提交引用：{ref}（{exc}）",
                next_action="确认 good/bad 提交存在且可解析",
            ) from exc
        if not sha:
            raise BisectError(ERR_BISECT_BAD_REVISION, f"无法解析提交引用：{ref}")
        return sha

    def _build_argv(self, request: BisectRequest) -> list[str]:
        if request.argv:
            return list(request.argv)
        if request.command and request.command.strip():
            return shell_argv(request.command)
        raise BisectError(
            ERR_BISECT_INVALID,
            "必须提供稳定复现脚本的 argv 或 command",
            next_action="提供 argv（不经 shell）或 command 字符串",
        )

    def _probe_context(self, base: ToolContext | None, path: Path) -> ToolContext:
        if base is None:
            return ToolContext(root=path, confine=False)
        return ToolContext(
            root=path,
            confine=base.confine,
            policy=base.policy,
            provider=base.provider,
        )

    def _classify(self, raw: RawExecution, request: BisectRequest) -> tuple[str, str]:
        """把一次执行结果分类为 good / bad / skip，并给出原因。"""
        if raw.timed_out:
            return "skip", "复现脚本超时：结果不确定，按 skip 处理，不判 bad"
        if raw.denied:
            raise BisectError(
                ERR_BISECT_EXECUTION_FAILED,
                f"复现脚本被权限/沙箱拒绝：{raw.error or ''}".strip(),
                next_action="在允许执行复现脚本的权限模式下重试",
            )
        if raw.missing:
            raise BisectError(
                ERR_BISECT_EXECUTION_FAILED,
                f"复现脚本可执行文件缺失：{raw.error or ''}".strip(),
                next_action="检查复现脚本 argv 或依赖工具是否可用",
            )
        if raw.error is not None:
            raise BisectError(
                ERR_BISECT_EXECUTION_FAILED,
                f"复现脚本启动/执行失败：{raw.error}",
                next_action="修复复现脚本运行环境后重试",
            )
        output = "\n".join(part for part in (raw.stdout, raw.stderr) if part)
        exit_code = raw.exit_code
        if exit_code is not None and exit_code in set(request.skip_exit_codes):
            return "skip", f"退出码 {exit_code} 属于跳过约定（如无法构建），不判 bad"
        lowered = output.lower()
        for pattern in request.skip_patterns:
            if pattern and pattern.lower() in lowered:
                return "skip", f"输出命中构建失败特征 {pattern!r}，按 skip 处理，不判 bad"
        if exit_code == 0:
            return "good", "复现脚本返回 0（未复现故障）"
        return "bad", f"复现脚本返回退出码 {exit_code}（复现故障）"

    async def _probe(
        self,
        repo: Repo,
        worktree: Path,
        commit: str,
        request: BisectRequest,
        argv: list[str],
        base_context: ToolContext | None,
        phase: Literal["verify_good", "verify_bad", "bisect"],
    ) -> BisectStep:
        try:
            await run_thread_settled(
                Repo(worktree).run, "checkout", "--detach", commit, isolate=True
            )
        except GitStateError as exc:
            raise BisectError(
                ERR_BISECT_WORKTREE_FAILED,
                f"隔离 worktree 检出提交 {commit[:12]} 失败：{exc}",
                next_action="检查 git worktree 状态后重试",
            ) from exc
        spec = ExecSpec(
            name="bisect-reproduce",
            source="bisect",
            argv=argv,
            timeout_seconds=request.timeout_seconds,
        )
        raw = await self.runner.run(spec, self._probe_context(base_context, worktree))
        verdict, reason = self._classify(raw, request)
        del repo
        return BisectStep(
            phase=phase,
            commit=commit,
            verdict=verdict,  # type: ignore[arg-type]
            exit_code=raw.exit_code,
            reason=reason,
            output_excerpt=_excerpt(raw),
            duration_ms=raw.duration_ms,
        )

    async def locate(
        self,
        request: BisectRequest,
        *,
        context: ToolContext | None = None,
    ) -> BisectReport:
        """在隔离 worktree 中二分，返回候选提交与完整步骤记录。"""
        repo = self._require_repo()
        argv = self._build_argv(request)
        good_sha = self._resolve_commit(repo, request.good)
        bad_sha = self._resolve_commit(repo, request.bad)
        if good_sha == bad_sha:
            raise BisectError(
                ERR_BISECT_INVALID,
                "good 与 bad 指向同一提交，没有可二分的范围",
                next_action="提供不同的 good 与 bad 提交",
            )
        try:
            merge_base = (
                await asyncio.to_thread(repo.run, "merge-base", good_sha, bad_sha, isolate=True)
            ).strip()
        except GitStateError as exc:
            raise BisectError(
                ERR_BISECT_BAD_REVISION,
                f"无法计算 merge-base：{exc}",
            ) from exc
        if merge_base != good_sha:
            raise BisectError(
                ERR_BISECT_NOT_ANCESTOR,
                "good 不是 bad 的祖先，无法用线性--first-parent 二分定位",
                next_action="确认 good 位于 bad 的历史上，或先检查两个提交的共同祖先",
            )
        try:
            raw_rev = await asyncio.to_thread(
                repo.run,
                "rev-list",
                "--first-parent",
                "--reverse",
                f"{good_sha}..{bad_sha}",
                isolate=True,
            )
            commits = [line.strip() for line in raw_rev.splitlines() if line.strip()]
        except GitStateError as exc:
            raise BisectError(
                ERR_BISECT_BAD_REVISION,
                f"无法读取提交历史：{exc}",
            ) from exc

        parent = self.work_dir or (self.root / BISECT_WORK_RELATIVE_DIR)
        worktree = parent / f"bisect-{uuid.uuid4().hex[:8]}"

        def _setup_wt() -> None:
            parent.mkdir(parents=True, exist_ok=True)
            ensure_excluded(repo, "/.xsgent/")
            repo.run("worktree", "add", "--detach", str(worktree), bad_sha, isolate=True)

        steps: list[BisectStep] = []
        skipped: set[str] = set()
        max_steps = request.max_steps
        budget: dict[str, int] = {"max_steps": max_steps, "used_steps": 0, "remaining_steps": 0}
        status: Literal["found", "inconclusive", "budget_exhausted", "invalid_endpoint"] = "found"
        note = ""

        def finish(
            candidate: str | None,
            finish_status: Literal["found", "inconclusive", "budget_exhausted", "invalid_endpoint"],
            finish_note: str,
        ) -> BisectReport:
            used = len(steps)
            budget["used_steps"] = used
            budget["remaining_steps"] = max(0, max_steps - used)
            return BisectReport(
                status=finish_status,
                candidate_commit=candidate,
                good=good_sha,
                bad=bad_sha,
                total_commits=len(commits),
                steps=list(steps),
                skipped_commits=[c for c in commits if c in skipped],
                budget=dict(budget),
                note=finish_note,
            )

        try:
            try:
                await run_thread_settled(_setup_wt)
            except GitStateError as exc:
                raise BisectError(
                    ERR_BISECT_WORKTREE_FAILED,
                    f"创建隔离 worktree 失败：{exc}",
                    next_action="检查 git worktree 状态后重试",
                ) from exc
            # 端点校验：避免 good 本身已失败或 bad 未复现时给出误导结论
            if request.validate_endpoints:
                if len(steps) >= max_steps:
                    return finish(bad_sha, "budget_exhausted", "预算不足以校验端点")
                bad_step = await self._probe(
                    repo, worktree, bad_sha, request, argv, context, "verify_bad"
                )
                steps.append(bad_step)
                if bad_step.verdict == "skip":
                    skipped.add(bad_sha)
                    return finish(
                        None,
                        "inconclusive",
                        "bad 端点被跳过（无法构建或超时），无法确认故障可复现",
                    )
                if bad_step.verdict != "bad":
                    return finish(
                        None,
                        "invalid_endpoint",
                        "bad 端点未复现故障（复现脚本返回 0），请检查复现脚本或 bad 提交",
                    )
                if len(steps) >= max_steps:
                    return finish(bad_sha, "budget_exhausted", "预算不足以校验 good 端点")
                good_step = await self._probe(
                    repo, worktree, good_sha, request, argv, context, "verify_good"
                )
                steps.append(good_step)
                if good_step.verdict == "skip":
                    skipped.add(good_sha)
                    return finish(
                        None,
                        "inconclusive",
                        "good 端点被跳过（无法构建或超时），无法确认基线正常",
                    )
                if good_step.verdict != "good":
                    return finish(
                        None,
                        "invalid_endpoint",
                        "good 端点未通过（复现脚本仍失败），请检查 good 提交或复现脚本",
                    )

            # rev-list good..bad 已包含 bad、不包含 good；bad 本身作为上界不再重复探测
            remaining = [commit for commit in commits if commit != bad_sha]
            hi_bad = bad_sha
            budget_exhausted = False
            while remaining:
                if len(steps) >= max_steps:
                    budget_exhausted = True
                    break
                mid = len(remaining) // 2
                commit = remaining[mid]
                step = await self._probe(repo, worktree, commit, request, argv, context, "bisect")
                steps.append(step)
                if step.verdict == "bad":
                    hi_bad = commit
                    remaining = remaining[:mid]
                elif step.verdict == "good":
                    remaining = remaining[mid + 1 :]
                else:
                    skipped.add(commit)
                    remaining = remaining[:mid] + remaining[mid + 1 :]

            if budget_exhausted:
                status = "budget_exhausted"
                note = (
                    f"探测预算耗尽（{max_steps} 步），候选提交为当前已知上界；"
                    "可增大 max_steps 后重试"
                )
                if skipped:
                    note += f"；已有 {len(skipped)} 个提交被跳过（无法构建/超时），候选可能不精确"
                return finish(hi_bad, status, note)

            note = f"二分完成：候选提交 {hi_bad[:12]} 是当前已知最早的失败边界"
            if skipped:
                note += (
                    f"；有 {len(skipped)} 个提交被跳过（无法构建/超时），"
                    "若跳过提交位于 good 与候选之间，候选边界可能不精确，需人工核对跳过区间"
                )
            return finish(hi_bad, status, note)
        finally:

            def _cleanup_wt() -> None:
                with contextlib.suppress(GitStateError):
                    repo.run(
                        "worktree", "remove", "--force", str(worktree), check=False, isolate=True
                    )
                with contextlib.suppress(GitStateError):
                    repo.run("worktree", "prune", check=False, isolate=True)
                with contextlib.suppress(OSError):
                    if worktree.exists():
                        shutil.rmtree(worktree, ignore_errors=True)

            await run_thread_settled(_cleanup_wt)
