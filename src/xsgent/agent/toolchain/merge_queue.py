"""本地合并队列：候选组合、隔离验收、轮次记录与交付校验（设计 0024 §4.4）。

核心约束：

- 队列状态以原子方式持久化到工作区 ``.xsgent/merge-queue.json``（复用 worktrees 的
  ``atomic_write_json``），不污染主工作区；
- 每轮在隔离 git worktree 中基于目标分支组合候选（目标 M + 候选 A/B…），验收完成后回收，
  不修改目标分支；候选在目标前进（M→M′）后自动以新基线重建并重新验证；
- 依赖未齐备时候选进入 ``waiting``，不把半套迁移误判为独立缺陷；
- 集成验收可调用阶段 1 的 ``run_verify`` / ``run_diagnose``，也可注入 fake runner 或验收回调；
- 失败时保留最小失败用例、真实输出、候选标识，并生成交给具体任务的最小复现；
- 交付前核对实际目标 HEAD 与已验证候选起点一致；无合并权限时只交付补丁、测试报告和剩余风险，
  不自行扩大授权、不 push。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import shutil
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, Field, ValidationError

from xsgent.agent.git_state import GitStateError, Repo, ensure_excluded, open_repo
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.storage.locks import hold_io_lock
from xsgent.agent.toolchain.contract import (
    Coverage,
    DiagnosticIssue,
    ExecutionState,
    TestFailureIssue,
    Verdict,
)
from xsgent.agent.toolchain.facade import (
    DiagnoseRequest,
    VerifyRequest,
    run_diagnose,
    run_verify,
)
from xsgent.agent.toolchain.isolation import (
    IsolationError,
    check_write_scope,
)
from xsgent.agent.toolchain.runner import CheckRunner
from xsgent.agent.toolchain.task_contract import TaskContract, acceptance_items_of
from xsgent.agent.toolchain.worker import drain_settled_worker, run_thread_settled
from xsgent.agent.worktrees import WorktreeError, WorktreeStore, atomic_write_json

if TYPE_CHECKING:
    from xsgent.agent.tools import ToolContext

QUEUE_SCHEMA_VERSION = 1
QUEUE_RELATIVE_PATH = Path(".xsgent") / "merge-queue.json"
QUEUE_WORK_DIR = Path(".xsgent") / "merge-queue"
VERIFIED_REF_PREFIX = "refs/xsgent/merge-queue/verified"
MAX_RAW_OUTPUT_CHARS = 16_000

ERR_QUEUE_NOT_GIT = "QUEUE_NOT_GIT_REPO"
ERR_QUEUE_LOAD_FAILED = "QUEUE_LOAD_FAILED"
ERR_QUEUE_CANDIDATE_INVALID = "QUEUE_CANDIDATE_INVALID"
ERR_QUEUE_CONTRACT_INVALID = "QUEUE_CONTRACT_INVALID"
ERR_QUEUE_TARGET_INVALID = "QUEUE_TARGET_INVALID"
ERR_QUEUE_COMBO_FAILED = "QUEUE_COMBO_FAILED"
ERR_QUEUE_DELIVERY_BLOCKED = "QUEUE_DELIVERY_BLOCKED"

CandidateState = Literal[
    "waiting",
    "queued",
    "verifying",
    "passed",
    "failed",
    "stale",
    "delivered",
    "blocked",
]
DeliveryMode = Literal["patch_only", "merge", "blocked"]

_DYNAMIC_DEPENDENCY_RISK = (
    "关键读取依赖第一版只跟踪契约显式声明项，可能漏掉动态依赖；"
    "即使已通过组合集成验证，隐式依赖仍需在交付后关注"
)


def _now() -> str:
    """返回 UTC 时间戳字符串。"""
    return datetime.now(UTC).isoformat(timespec="seconds")


def _short(commit: str | None) -> str:
    """缩短提交哈希用于展示。"""
    return (commit or "")[:12]


def _truncate(text: str, limit: int = MAX_RAW_OUTPUT_CHARS) -> str:
    """截断过长文本并保留截断说明。"""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n...[输出过长已截断，原始长度 {len(text)} 字符]"


class MergeQueueError(Exception):
    """合并队列错误：带稳定错误码、原因与恢复建议。"""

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

    def to_tool_message(self) -> str:
        """生成给模型看的紧凑错误文本。"""
        text = f"错误：{self.code}：{self.message}"
        if self.next_action:
            text += f" 建议：{self.next_action}"
        return text


class AcceptanceFailure(BaseModel):
    """失败样例：最小失败用例、真实失败信息与可选输入/预期/实际。"""

    test: str | None = None
    file: str | None = None
    line: int | None = None
    outcome: str | None = None
    message: str = ""
    input: str | None = None
    expected: str | None = None
    actual: str | None = None
    raw_output: str = ""


class AcceptanceOutcome(BaseModel):
    """一次组合集成验收的结果。"""

    passed: bool
    summary: str = ""
    item_results: dict[str, bool] = Field(default_factory=dict)
    failures: list[AcceptanceFailure] = Field(default_factory=list)
    checks: list[dict[str, Any]] = Field(default_factory=list)
    verdict: str | None = None
    execution: str | None = None
    coverage: str | None = None
    raw_output: str = ""
    evidence_ref: str | None = None
    suspected_files: list[str] = Field(default_factory=list)
    owner_task_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class AcceptanceRequest:
    """交给验收器/验收回调的一次组合请求。"""

    combo_root: Path
    contracts: list[TaskContract]
    target_head: str
    combo_commit: str | None
    round_number: int
    context: ToolContext
    acceptance_items: list[str]
    candidate_commits: dict[str, str]


class AcceptanceRunner(Protocol):
    """可注入的验收器协议：默认走阶段 1 run_verify/run_diagnose，测试可注入回调。"""

    async def run(self, request: AcceptanceRequest) -> AcceptanceOutcome:
        """在隔离组合工作区上执行集成验收。"""
        ...


FailureRouter = Callable[[AcceptanceOutcome, dict[str, list[str]], list[str]], str | None]


def _combo_context(
    base: ToolContext | None,
    combo_root: Path,
    spill_dir: Path,
) -> ToolContext:
    """构造以隔离组合目录为工作区的工具上下文，沿用调用方权限模式与沙箱后端。"""
    from xsgent.agent.tools import ToolContext

    if base is None:
        return ToolContext(root=combo_root, confine=False, spill_dir=spill_dir)
    base_pol = base.effective_policy
    policy = SandboxExecutionPolicy(
        mode=base_pol.mode,
        workspace_root=combo_root,
        network_mode=base_pol.network_mode,
        strict_isolation=base_pol.strict_isolation,
        read_only_roots=base_pol.read_only_roots,
        env_profile=base_pol.env_profile,
    )
    return ToolContext(
        root=combo_root,
        confine=base.confine,
        policy=policy,
        provider=base.provider,
        spill_dir=spill_dir,
    )


def _failure_matches_target(target: str, failure: AcceptanceFailure) -> bool:
    """判断失败样例是否落在某个验收目标（文件、目录或 pytest 节点）内。"""
    raw = target.strip().replace("\\", "/")
    if not raw:
        return False
    test = (failure.test or "").strip().replace("\\", "/")
    file = (failure.file or "").strip().replace("\\", "/")
    if "::" in raw:
        return test == raw or test.startswith(raw + "[")
    prefix = raw.rstrip("/")
    return (
        file == prefix
        or test == prefix
        or test.startswith(prefix + "/")
        or test.startswith(prefix + "::")
    )


def _summarize_checks(result: Any) -> list[dict[str, Any]]:
    """把 ExecutionResult.checks 压缩成适合持久化的检查摘要。"""
    return [
        {
            "name": check.name,
            "source": check.source,
            "kind": check.kind,
            "execution": str(check.execution),
            "coverage": str(check.coverage),
            "issue_count": check.issue_count,
            "exit_code": check.exit_code,
            "error_kind": check.error_kind,
            "detail": check.detail,
            "duration_ms": check.duration_ms,
            "argv": list(check.argv),
        }
        for check in result.checks
    ]


@dataclass
class ToolchainAcceptanceRunner:
    """默认验收器：调用阶段 1 ``run_verify``，失败时可选调用 ``run_diagnose``。

    支持注入 ``runner``（fake CheckRunner）与 ``command_lookup``，保证测试确定性；
    ``acceptance_map`` 把契约验收条目映射到具体测试目标，例如
    ``{"C2": ["tests/test_e2e.py::test_c2_timeout"]}``。
    """

    runner: CheckRunner | None = None
    command_lookup: Callable[[str], list[str] | None] | None = None
    versions: dict[str, str] | None = None
    checks: list[str] | None = None
    targets: list[str] | None = None
    timeout_seconds: float | None = None
    acceptance_map: dict[str, list[str]] | None = None
    diagnose_on_failure: bool = False
    diagnose_targets: list[str] | None = None
    diagnose_adapters: list[str] | None = None
    max_issues: int = 50

    async def run(self, request: AcceptanceRequest) -> AcceptanceOutcome:
        """在组合工作区执行 verify，并把结果转换成验收结论。"""
        from xsgent.agent.result_tools import load_spill

        items = list(request.acceptance_items)
        mapped: list[str] = []
        if self.acceptance_map:
            for item in items:
                mapped.extend(self.acceptance_map.get(item, []))
        if self.targets is not None:
            targets = list(self.targets)
        elif mapped:
            targets = list(dict.fromkeys(mapped))
        else:
            targets = None

        verify_request = VerifyRequest(
            targets=targets,
            checks=self.checks,
            detail="summary",
            max_issues=self.max_issues,
            timeout_seconds=self.timeout_seconds,
        )
        result = await run_verify(
            verify_request,
            request.context,
            runner=self.runner,
            command_lookup=self.command_lookup,
            versions=self.versions,
        )
        raw_output = ""
        if result.evidence_ref:
            try:
                raw_output = _truncate(load_spill(request.context, result.evidence_ref))
            except Exception:
                raw_output = ""

        failures: list[AcceptanceFailure] = []
        for issue in result.issues:
            if isinstance(issue, TestFailureIssue):
                failures.append(
                    AcceptanceFailure(
                        test=issue.test,
                        file=issue.file,
                        line=issue.line,
                        outcome=issue.outcome,
                        message=issue.message,
                    )
                )
            elif isinstance(issue, DiagnosticIssue):
                failures.append(
                    AcceptanceFailure(
                        file=issue.file,
                        line=issue.line,
                        outcome="diagnostic",
                        message=issue.message,
                    )
                )
        for failure in failures:
            failure.raw_output = raw_output

        overall_clean = (
            result.execution is ExecutionState.COMPLETED
            and result.coverage is Coverage.COMPLETE
            and result.verdict is Verdict.CLEAN
            and not result.inconsistent
        )
        execution_ok = (
            result.execution is ExecutionState.COMPLETED
            and result.coverage is Coverage.COMPLETE
            and not result.inconsistent
        )
        item_results: dict[str, bool] = {}
        for item in items:
            if self.acceptance_map and item in self.acceptance_map:
                mapped_targets = self.acceptance_map[item]
                failed = any(
                    _failure_matches_target(target, failure)
                    for target in mapped_targets
                    for failure in failures
                )
                item_results[item] = execution_ok and not failed
                continue
            matching_checks = [
                check for check in result.checks if check.name == item or check.source == item
            ]
            if matching_checks:
                item_results[item] = all(
                    check.execution is ExecutionState.COMPLETED
                    and check.coverage is Coverage.COMPLETE
                    and check.issue_count == 0
                    and not check.inconsistent
                    for check in matching_checks
                )
            else:
                item_results[item] = overall_clean

        checked_text = "、".join(result.checked) or "无"
        if overall_clean:
            summary = f"verify 结论 clean（已检查：{checked_text}）"
        else:
            summary = (
                f"verify 结论 {result.verdict.value}"
                f"（执行 {result.execution.value}，覆盖 {result.coverage.value}，"
                f"问题 {result.counts.total} 项；已检查：{checked_text}）"
            )
        details: dict[str, Any] = {
            "checked": list(result.checked),
            "counts": result.counts.model_dump(mode="json"),
            "notes": list(result.notes),
            "inconsistent": result.inconsistent,
            "evidence_ref": result.evidence_ref,
        }
        if self.diagnose_on_failure and not overall_clean:
            diagnose_result = await run_diagnose(
                DiagnoseRequest(
                    targets=self.diagnose_targets
                    if self.diagnose_targets is not None
                    else self.targets,
                    adapters=self.diagnose_adapters,
                    detail="summary",
                    max_issues=self.max_issues,
                    timeout_seconds=self.timeout_seconds,
                ),
                request.context,
                runner=self.runner,
                command_lookup=self.command_lookup,
                versions=self.versions,
            )
            diagnose_raw = ""
            if diagnose_result.evidence_ref:
                try:
                    diagnose_raw = _truncate(
                        load_spill(request.context, diagnose_result.evidence_ref), 4_000
                    )
                except Exception:
                    diagnose_raw = ""
            details["diagnose"] = {
                "verdict": diagnose_result.verdict.value,
                "execution": diagnose_result.execution.value,
                "coverage": diagnose_result.coverage.value,
                "issues": diagnose_result.counts.total,
                "checked": list(diagnose_result.checked),
                "evidence_ref": diagnose_result.evidence_ref,
                "raw_excerpt": diagnose_raw,
            }

        return AcceptanceOutcome(
            passed=overall_clean,
            summary=summary,
            item_results=item_results,
            failures=failures,
            checks=_summarize_checks(result),
            verdict=result.verdict.value,
            execution=result.execution.value,
            coverage=result.coverage.value,
            raw_output=raw_output,
            evidence_ref=result.evidence_ref,
            details=details,
        )


class RoundCandidate(BaseModel):
    """轮次里的一个候选：任务 id、原始候选提交与组合内实际提交。"""

    task_id: str
    candidate_commit: str
    applied_commit: str | None = None
    writer_generation: int | None = None
    contract_digest: str | None = None
    rebuilt: bool = False


class MinimalReproduction(BaseModel):
    """交给具体任务的最小复现。"""

    task_id: str | None = None
    addressed_to: list[str] = Field(default_factory=list)
    target_head: str
    combo_commit: str | None = None
    round: int
    failed_items: list[str] = Field(default_factory=list)
    failing_test: str | None = None
    failing_file: str | None = None
    input: str | None = None
    expected: str | None = None
    actual: str | None = None
    failure_message: str = ""
    observed_output: str = ""
    repro_command: str = ""
    candidate_ids: dict[str, str] = Field(default_factory=dict)
    suspected_files: list[str] = Field(default_factory=list)
    message: str = ""


class QueueRound(BaseModel):
    """一轮候选组合的验收记录（轮次表基础数据）。"""

    round: int
    target_head: str
    previous_target_head: str | None = None
    rebuilt_on_new_target: bool = False
    candidates: list[RoundCandidate] = Field(default_factory=list)
    combo_commit: str | None = None
    verified_ref: str | None = None
    acceptance_items: list[str] = Field(default_factory=list)
    passed: bool = False
    verdict: str | None = None
    execution: str | None = None
    coverage: str | None = None
    checks: list[dict[str, Any]] = Field(default_factory=list)
    actual_observation: str = ""
    scheduler_action: str = ""
    conflicts: list[str] = Field(default_factory=list)
    failure: AcceptanceFailure | None = None
    reproduction: MinimalReproduction | None = None
    observed_at: str = ""
    verify_digest: str | None = None


def _canonical_digest(data: Any) -> str:
    return hashlib.sha256(json.dumps(
        data, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _contract_digest(contract: TaskContract) -> str:
    return _canonical_digest(contract.model_dump(mode="json"))


def _round_digest(round_record: QueueRound) -> str:
    # Binds exact candidate commits, scope/acceptance contracts, generations and
    # actual checks to the combo. This is consistency evidence, not a signature.
    return _canonical_digest(round_record.model_dump(mode="json", exclude={"verify_digest"}))


class QueueCandidate(BaseModel):
    """队列中的单个任务候选。"""

    contract: TaskContract
    candidate_commit: str
    state: CandidateState = "queued"
    worktree_id: str | None = None
    writer_generation: int | None = None
    changed_files: list[str] = Field(default_factory=list)
    out_of_scope_files: list[str] = Field(default_factory=list)
    submission_notes: list[str] = Field(default_factory=list)
    waiting_for: list[str] = Field(default_factory=list)
    blocking_reason: str | None = None
    verified_target_head: str | None = None
    verified_combo_commit: str | None = None
    verified_applied_commit: str | None = None
    verified_round: int | None = None
    last_round: int | None = None
    last_observation: str | None = None
    failure: MinimalReproduction | None = None
    stale_reason: str | None = None
    submitted_at: str = ""
    updated_at: str = ""

    @property
    def task_id(self) -> str:
        """任务 id 快捷访问。"""
        return self.contract.task_id


class QueueState(BaseModel):
    """合并队列完整持久化状态。"""

    schema_version: int = QUEUE_SCHEMA_VERSION
    target_ref: str = "HEAD"
    target_head: str | None = None
    round: int = 0
    satisfied_dependencies: list[str] = Field(default_factory=list)
    candidates: dict[str, QueueCandidate] = Field(default_factory=dict)
    rounds: list[QueueRound] = Field(default_factory=list)
    deliveries: list[dict[str, Any]] = Field(default_factory=list)
    pending_delivery: dict[str, Any] | None = None
    updated_at: str = ""


class DeliveryReport(BaseModel):
    """交付前一致性核对与补丁/报告/剩余风险。"""

    ready: bool
    consistent: bool
    mode: DeliveryMode
    target_ref: str
    actual_target_head: str
    verified_target_head: str | None = None
    verified_combo_commit: str | None = None
    tasks: list[str] = Field(default_factory=list)
    merge_permission: bool = False
    patch: str = ""
    test_report: dict[str, Any] = Field(default_factory=dict)
    remaining_risks: list[str] = Field(default_factory=list)
    message: str = ""
    operation_id: str | None = None
    settlement: (
        Literal["cancelled_before_commit", "committed", "patch_only", "unknown_conflict"] | None
    ) = None
    cancel_requested: bool = False


@dataclass
class QueueRunReport:
    """一次 process 调用的结果。"""

    target_head: str
    target_previous_head: str | None
    target_moved: bool
    rounds: list[QueueRound] = field(default_factory=list)
    waiting: list[dict[str, Any]] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    queue_path: str = ""

    @property
    def passed(self) -> bool | None:
        """本轮验收结论；没有运行验收轮次时为 None。"""
        if not self.rounds:
            return None
        return self.rounds[-1].passed

    def to_dict(self) -> dict[str, Any]:
        """导出结构化摘要。"""
        return {
            "target_head": self.target_head,
            "target_previous_head": self.target_previous_head,
            "target_moved": self.target_moved,
            "rounds": [round_item.model_dump(mode="json") for round_item in self.rounds],
            "waiting": list(self.waiting),
            "messages": list(self.messages),
            "queue_path": self.queue_path,
        }


@dataclass
class _ComboBuild:
    """隔离组合工作树的构建结果。"""

    path: Path | None = None
    combo_commit: str | None = None
    applied: dict[str, str] = field(default_factory=dict)
    conflict_task: str | None = None
    conflict_files: list[str] = field(default_factory=list)
    error: str = ""


def render_rounds_table(rounds: Sequence[QueueRound]) -> str:
    """把轮次记录渲染成 Markdown 表格：轮次、候选组合、实际观察、调度器动作。"""

    def cell(text: str) -> str:
        return text.replace("|", "\\|").replace("\n", " ").strip()

    lines = [
        "| 轮次 | 候选组合 | 实际观察 | 调度器动作 |",
        "| --- | --- | --- | --- |",
    ]
    if not rounds:
        lines.append("| - | （无验收轮次） | - | - |")
        return "\n".join(lines)
    for item in rounds:
        combo_parts = [f"M@{_short(item.target_head)}"]
        combo_parts.extend(
            f"{candidate.task_id}@{_short(candidate.candidate_commit)}"
            for candidate in item.candidates
        )
        lines.append(
            "| "
            + " | ".join(
                [
                    str(item.round),
                    cell(" + ".join(combo_parts)),
                    cell(item.actual_observation),
                    cell(item.scheduler_action),
                ]
            )
            + " |"
        )
    return "\n".join(lines)


def _paths_overlap(left: str, right: str) -> bool:
    """判断两个仓库相对路径是否有覆盖关系。"""
    a = left.strip().replace("\\", "/").strip("/")
    b = right.strip().replace("\\", "/").strip("/")
    if not a or not b:
        return False
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


@dataclass(frozen=True)
class _DeliveryPlan:
    """交付前校验通过后的只读交付计划快照（在队列锁内构建，不持有第二份状态）。"""

    actual_head: str
    verified_target: str
    combo_commit: str
    requested_tasks: list[str]
    selected: list[str]
    candidates: list[QueueCandidate]
    round_record: QueueRound
    round_task_set: set[str]


class MergeQueue:
    """本地合并队列：持久化状态、依赖等待、隔离组合验收与交付核对。"""

    def __init__(
        self,
        repo_root: Path,
        *,
        target_ref: str = "HEAD",
        queue_path: Path | None = None,
    ) -> None:
        self.root = Path(repo_root).resolve()
        self.queue_path = (queue_path or (self.root / QUEUE_RELATIVE_PATH)).resolve()
        self._lock_path = self.queue_path.with_suffix(".lock")
        repo = self._repo()
        ensure_excluded(repo, "/.xsgent/")
        with self._queue_lock(), self._workspace_lifecycle_lock(repo):
            if self.queue_path.exists():
                self.state = self._load_state()
                self.target_ref = self.state.target_ref
                with contextlib.suppress(MergeQueueError):
                    self._reconcile_pending_delivery(repo, self.resolve_target_head())
            else:
                self.target_ref = target_ref
                self.state = QueueState(target_ref=target_ref, updated_at=_now())
                self._save()

    # ------------------------------------------------------------------
    # 持久化与 git 基础操作
    # ------------------------------------------------------------------

    def _repo(self) -> Repo:
        repo = open_repo(self.root, allow_shadow=False)
        if repo is None:
            raise MergeQueueError(
                ERR_QUEUE_NOT_GIT,
                f"合并队列需要 git 仓库：{self.root}",
                next_action="在 git 仓库中初始化或使用合并队列",
            )
        return repo

    @contextlib.contextmanager
    def _queue_lock(self):
        with hold_io_lock(self._lock_path, exclusive=True, blocking=False) as locked:
            if not locked:
                raise MergeQueueError(
                    ERR_QUEUE_LOAD_FAILED,
                    f"合并队列正在执行其他事务或无法获取锁：{self._lock_path}",
                    next_action="稍后重试或检查占用队列锁的进程",
                )
            yield

    @contextlib.contextmanager
    def _workspace_lifecycle_lock(self, repo: Repo):
        try:
            with WorktreeStore(self.root)._workspace_apply_lock(repo):
                yield
        except WorktreeError as exc:
            raise MergeQueueError(
                ERR_QUEUE_DELIVERY_BLOCKED, str(exc),
                next_action="人工核对工作树所有权与状态",
            ) from exc

    def _reload_state(self) -> None:
        # 已持有队列锁，磁盘为唯一真相源；时间戳不能用来区分相邻原子写。
        self.state = self._load_state()
        self.target_ref = self.state.target_ref

    def _reconcile_pending_delivery(self, repo: Repo, target_head: str) -> bool:
        intent = self.state.pending_delivery
        if not intent:
            return False
        if intent.get("status") == "unknown_conflict":
            return False
        expected_old = intent.get("expected_old_head")
        combo_commit = intent.get("combo_commit")
        intent_tasks = list(intent.get("tasks") or [])
        op_id = intent.get("operation_id")
        dirty = repo.run("status", "--porcelain", "-uall", isolate=True).strip()
        changed = any(
            tid not in self.state.candidates
            or not self._candidate_writer_valid(self.state.candidates[tid])
            for tid in intent_tasks
        )
        if dirty or changed:
            intent["status"] = "unknown_conflict"
            intent["observed_target_head"] = target_head
            intent["recovery_reason"] = (
                "target_workspace_not_clean" if dirty else "candidate_writer_or_version_changed"
            )
            self._save()
            return True
        if combo_commit and target_head == combo_commit:
            verified = next(
                (
                    r
                    for r in reversed(self.state.rounds)
                    if r.round == intent.get("round")
                    and r.passed
                    and r.combo_commit == combo_commit
                    and r.target_head == expected_old
                ),
                None,
            )
            expected = (
                {rc.task_id: rc.candidate_commit for rc in verified.candidates} if verified else {}
            )
            applied = (
                {
                    rc.task_id: rc.applied_commit
                    for rc in verified.candidates
                    if rc.applied_commit is not None
                }
                if verified
                else {}
            )
            if (
                verified is None
                or not expected
                or not op_id
                or len(intent_tasks) != len(expected)
                or set(intent_tasks) != set(expected)
                or intent.get("candidate_commits") != expected
                or intent.get("applied_commits") != applied
                or (
                    intent.get("verify_digest") is not None
                    and (
                        intent["verify_digest"] != verified.verify_digest
                        or verified.verify_digest != _round_digest(verified)
                    )
                )
                or (
                    any(rc.writer_generation is not None for rc in verified.candidates)
                    and intent.get("writer_generations") != {
                        rc.task_id: rc.writer_generation for rc in verified.candidates
                    }
                )
                or any(
                    tid not in self.state.candidates
                    or self.state.candidates[tid].candidate_commit != commit
                    for tid, commit in expected.items()
                )
            ):
                intent["status"] = "unknown_conflict"
                intent["observed_target_head"] = target_head
                intent["recovery_reason"] = "verified_round_or_candidate_mismatch"
                self._save()
                return True
            now = _now()
            for tid in intent_tasks:
                cand = self.state.candidates.get(tid)
                if cand is not None:
                    cand.state = "delivered"
                    cand.updated_at = now
            already_recorded = any(
                d.get("operation_id") == op_id for d in self.state.deliveries if op_id
            )
            if not already_recorded:
                self.state.deliveries.append(
                    {
                        "operation_id": op_id,
                        "delivered_at": now,
                        "mode": "merge",
                        "target_ref": self.target_ref,
                        "target_head": expected_old,
                        "new_target_head": target_head,
                        "combo_commit": combo_commit,
                        "round": intent.get("round"),
                        "tasks": intent_tasks,
                        "merge_permission": bool(intent.get("merge_permission", True)),
                        "merged": True,
                        "settlement": "committed",
                        "recovered": True,
                    }
                )
            self.state.pending_delivery = None
            self._save()
            return True
        if expected_old and target_head == expected_old:
            self.state.pending_delivery = None
            self._save()
            return True
        intent["status"] = "unknown_conflict"
        intent["observed_target_head"] = target_head
        intent["reconciled_at"] = _now()
        self._save()
        return True

    def _load_state(self) -> QueueState:
        try:
            text = self.queue_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise MergeQueueError(
                ERR_QUEUE_LOAD_FAILED,
                f"读取合并队列状态失败：{self.queue_path}（{exc}）",
                next_action="检查队列文件权限或重新初始化队列",
            ) from exc
        try:
            state = QueueState.model_validate_json(text)
        except ValidationError as exc:
            raise MergeQueueError(
                ERR_QUEUE_LOAD_FAILED,
                f"合并队列状态文件损坏或格式不兼容：{self.queue_path}（{exc.errors()[0]['msg']}）",
                next_action="修复或备份后删除损坏的队列状态文件",
                data={"errors": exc.errors()[:5]},
            ) from exc
        if state.schema_version != QUEUE_SCHEMA_VERSION:
            raise MergeQueueError(
                ERR_QUEUE_LOAD_FAILED,
                f"合并队列状态版本不受支持：{state.schema_version}",
                next_action=f"使用 schema_version={QUEUE_SCHEMA_VERSION} 的队列状态",
            )
        return state

    def _save(self) -> None:
        self.state.updated_at = _now()
        atomic_write_json(self.queue_path, self.state.model_dump(mode="json"))

    def resolve_target_head(self) -> str:
        """解析目标分支当前提交。"""
        repo = self._repo()
        try:
            return repo.run("rev-parse", "--verify", f"{self.target_ref}^{{commit}}").strip()
        except GitStateError as exc:
            raise MergeQueueError(
                ERR_QUEUE_TARGET_INVALID,
                f"无法解析目标引用：{self.target_ref}",
                next_action="确认目标分支/引用存在",
                data={"target_ref": self.target_ref},
            ) from exc

    def _normalize_load_states(self, repo: Repo, target_head: str) -> bool:
        """恢复中断的 verifying 状态；目标前进时把已验证候选标成 stale。"""
        changed = False
        for candidate in self.state.candidates.values():
            if candidate.state == "verifying":
                candidate.state = "queued"
                candidate.updated_at = _now()
                changed = True
            if (
                candidate.state == "passed"
                and candidate.verified_target_head is not None
                and (candidate.verified_target_head != target_head or not any(
                    r.round == candidate.verified_round and r.verify_digest
                    and r.verify_digest == _round_digest(r) for r in self.state.rounds
                ))
            ):
                old_head = candidate.verified_target_head
                candidate.state = "stale"
                candidate.stale_reason = (
                    f"目标分支前进 {_short(old_head)}→{_short(target_head)}，"
                    "需要在新基线上重建并重新验证"
                )
                candidate.updated_at = _now()
                changed = True
        return changed

    def _is_ancestor(self, repo: Repo, commit: str, target: str) -> bool:
        """判断 commit 是否已是 target 的祖先（已在目标分支中）。"""
        try:
            base = repo.run("merge-base", commit, target, check=False).strip()
        except (OSError, GitStateError):
            return False
        return bool(base) and base == commit

    def _resolve(self, repo: Repo, ref: str) -> str | None:
        """宽松解析提交引用；失败返回 None。"""
        try:
            return (
                repo.run("rev-parse", "--verify", f"{ref}^{{commit}}", check=False).strip() or None
            )
        except (OSError, GitStateError):
            return None

    # ------------------------------------------------------------------
    # 入队与依赖状态
    # ------------------------------------------------------------------

    def enqueue(
        self,
        contract: TaskContract,
        candidate_commit: str,
        *,
        worktree_id: str | None = None,
    ) -> QueueCandidate:
        """把任务候选加入队列，并记录写入范围核对结果。"""
        with self._queue_lock(), self._workspace_lifecycle_lock(self._repo()):
            self._reload_state()
            repo = self._repo()
            self._reconcile_pending_delivery(repo, self.resolve_target_head())
            if self.state.pending_delivery:
                raise MergeQueueError(
                    ERR_QUEUE_DELIVERY_BLOCKED,
                    "存在未结算的交付事务，禁止更新候选",
                    next_action="核对目标 HEAD 与 pending_delivery 后恢复",
                )
            return self._enqueue_unlocked(contract, candidate_commit, worktree_id=worktree_id)

    def _pending_worktrees(self) -> set[str]:
        return WorktreeStore(self.root).pending_settlement_ids()

    def _candidate_writer_generation(self, worktree_id: str | None, commit: str) -> int | None:
        if not worktree_id:
            return None
        try:
            return WorktreeStore(self.root).candidate_writer_generation(worktree_id, commit)
        except (WorktreeError, GitStateError, OSError) as exc:
            raise MergeQueueError(
                ERR_QUEUE_DELIVERY_BLOCKED, f"候选工作树版本或写者无法核对：{exc}",
                next_action="重新核对并提交当前工作树候选",
            ) from exc

    def _candidate_writer_valid(self, candidate: QueueCandidate) -> bool:
        try:
            generation = self._candidate_writer_generation(
                candidate.worktree_id, candidate.candidate_commit,
            )
            return generation == candidate.writer_generation
        except MergeQueueError:
            return False

    def _enqueue_unlocked(
        self,
        contract: TaskContract,
        candidate_commit: str,
        *,
        worktree_id: str | None = None,
    ) -> QueueCandidate:
        if worktree_id and worktree_id in self._pending_worktrees():
            raise MergeQueueError(
                ERR_QUEUE_DELIVERY_BLOCKED, "候选工作树尚未结算，禁止入队",
                next_action="人工核对后台写者及工作树状态",
            )
        repo = self._repo()
        try:
            resolved = repo.run("rev-parse", "--verify", f"{candidate_commit}^{{commit}}").strip()
        except GitStateError as exc:
            raise MergeQueueError(
                ERR_QUEUE_CANDIDATE_INVALID,
                f"无法解析候选提交：{candidate_commit}",
                next_action="传入提交哈希或引用（如 worktree 分支）",
            ) from exc
        generation = self._candidate_writer_generation(worktree_id, resolved)
        comments: list[str] = []
        changed_files: list[str] = []
        out_of_scope: list[str] = []
        try:
            scope = check_write_scope(
                self.root, contract.base_commit, resolved, contract.write_scope
            )
            changed_files = scope.changed_files
            out_of_scope = scope.out_of_scope_files
        except IsolationError as exc:
            raise MergeQueueError(
                ERR_QUEUE_CONTRACT_INVALID,
                f"任务 {contract.task_id} 的写入范围检查失败：{exc.message}",
                next_action=exc.next_action,
                data=exc.data,
            ) from exc
        if out_of_scope:
            comments.append(
                "实际改动超出 write_scope（交付前需单独授权）：" + "、".join(out_of_scope)
            )
        now = _now()
        candidate = QueueCandidate(
            contract=contract,
            candidate_commit=resolved,
            state="queued",
            worktree_id=worktree_id,
            writer_generation=generation,
            changed_files=changed_files,
            out_of_scope_files=out_of_scope,
            submission_notes=comments,
            submitted_at=now,
            updated_at=now,
        )
        self.state.candidates[contract.task_id] = candidate
        target_head = self.resolve_target_head()
        self._refresh_waiting(repo, target_head)
        self._save()
        return self.state.candidates[contract.task_id]

    def _dependency_check(
        self,
        repo: Repo,
        target_head: str,
        tid: str,
        candidates: dict[str, QueueCandidate],
        memo: dict[str, tuple[bool, list[str], list[str]]],
        stack: list[str],
    ) -> tuple[bool, list[str], list[str]]:
        """递归判断候选依赖是否齐备；返回 (是否就绪, 等待原因, 缺失/未通过任务 id)。"""
        if tid in memo:
            return memo[tid]
        candidate = candidates.get(tid)
        if candidate is None:
            result = (False, [f"{tid}（队列中不存在）"], [tid])
            memo[tid] = result
            return result
        if candidate.state in ("passed", "delivered"):
            result = (True, [], [])
            memo[tid] = result
            return result
        if candidate.state == "failed":
            result = (False, [f"{tid}（依赖任务未通过）"], [tid])
            memo[tid] = result
            return result
        if candidate.state == "blocked":
            result = (False, [f"{tid}（依赖任务被阻塞）"], [tid])
            memo[tid] = result
            return result
        if tid in stack:
            result = (False, [f"{tid}（依赖成环）"], [tid])
            memo[tid] = result
            return result
        stack.append(tid)
        reasons: list[str] = []
        missing_ids: list[str] = []
        for dep in candidate.contract.depends_on:
            if dep in self.state.satisfied_dependencies:
                continue
            dep_candidate = candidates.get(dep)
            if dep_candidate is None:
                reasons.append(f"{dep}（队列中不存在）")
                missing_ids.append(dep)
                continue
            if dep_candidate.state in ("passed", "delivered"):
                continue
            if dep_candidate.state == "failed":
                reasons.append(f"{dep}（依赖任务未通过）")
                missing_ids.append(dep)
                continue
            if dep_candidate.state == "blocked":
                reasons.append(f"{dep}（依赖任务被阻塞）")
                missing_ids.append(dep)
                continue
            if self._is_ancestor(repo, dep_candidate.candidate_commit, target_head):
                continue
            dep_ok, dep_reasons, dep_missing = self._dependency_check(
                repo, target_head, dep, candidates, memo, stack
            )
            if not dep_ok:
                if dep_missing:
                    missing_ids.extend(dep_missing)
                else:
                    missing_ids.append(dep)
                reasons.extend(dep_reasons or [f"{dep}（等待前置任务）"])
        stack.pop()
        ok = not reasons
        dedup_missing = list(dict.fromkeys(missing_ids))
        result = (ok, list(dict.fromkeys(reasons)), dedup_missing)
        memo[tid] = result
        return result

    def _refresh_waiting(
        self, repo: Repo, target_head: str
    ) -> tuple[list[str], list[dict[str, Any]]]:
        """刷新 waiting/queued 状态，返回就绪候选与等待摘要。"""
        candidates = self.state.candidates
        pending_worktrees = (
            self._pending_worktrees() if any(c.worktree_id for c in candidates.values()) else set()
        )
        for candidate in candidates.values():
            if candidate.state != "delivered" and (
                candidate.worktree_id in pending_worktrees
                or not self._candidate_writer_valid(candidate)
            ):
                candidate.state = "blocked"
                candidate.blocking_reason = "候选工作树尚有待结算写者或版本已变化"
        memo: dict[str, tuple[bool, list[str], list[str]]] = {}
        ready: list[str] = []
        for tid in sorted(candidates):
            candidate = candidates[tid]
            if candidate.state not in ("waiting", "queued", "stale", "verifying"):
                continue
            ok, reasons, missing = self._dependency_check(
                repo, target_head, tid, candidates, memo, []
            )
            if ok:
                if candidate.state == "waiting" or candidate.state == "verifying":
                    candidate.state = "queued"
                candidate.waiting_for = []
                candidate.blocking_reason = None
                ready.append(tid)
            else:
                candidate.state = "waiting"
                candidate.waiting_for = missing
                candidate.blocking_reason = "依赖未齐备：" + "；".join(reasons)
            candidate.updated_at = _now()
        waiting = [
            {
                "task_id": tid,
                "state": candidate.state,
                "waiting_for": list(candidate.waiting_for),
                "blocking_reason": candidate.blocking_reason,
            }
            for tid, candidate in sorted(candidates.items())
            if candidate.state == "waiting"
        ]
        return ready, waiting

    def _combo_order(self, repo: Repo, target_head: str, ready_ids: Sequence[str]) -> list[str]:
        """就绪候选加上未在目标中的依赖候选，按依赖拓扑排序。"""
        candidates = self.state.candidates
        selected: set[str] = set(ready_ids)
        stack = list(ready_ids)
        while stack:
            tid = stack.pop()
            if tid not in candidates:
                continue
            for dep in candidates[tid].contract.depends_on:
                if dep not in candidates or dep in selected:
                    continue
                dep_candidate = candidates[dep]
                if dep_candidate.state in ("failed", "blocked"):
                    continue
                if self._is_ancestor(repo, dep_candidate.candidate_commit, target_head) or (
                    dep_candidate.verified_applied_commit
                    and self._is_ancestor(repo, dep_candidate.verified_applied_commit, target_head)
                ):
                    continue
                selected.add(dep)
                stack.append(dep)
        ordered: list[str] = []
        remaining = set(selected)
        while remaining:
            layer = sorted(
                tid
                for tid in remaining
                if all(
                    dep not in selected or dep in ordered
                    for dep in candidates[tid].contract.depends_on
                )
            )
            if not layer:
                layer = sorted(remaining)
            ordered.extend(layer)
            remaining.difference_update(layer)
        return ordered

    # ------------------------------------------------------------------
    # 隔离组合构建
    # ------------------------------------------------------------------

    def _cleanup_worktree(self, repo: Repo, path: Path) -> None:
        """回收隔离组合 worktree。"""
        with contextlib.suppress(OSError, GitStateError):
            repo.run("worktree", "remove", "--force", str(path), check=False, isolate=True)
        shutil.rmtree(path, ignore_errors=True)
        with contextlib.suppress(OSError, GitStateError):
            repo.run("worktree", "prune", check=False, isolate=True)

    def _build_combo(
        self,
        repo: Repo,
        target_head: str,
        combo_ids: Sequence[str],
        round_number: int,
    ) -> _ComboBuild:
        """在隔离 git worktree 中按顺序 cherry-pick 候选提交。"""
        parent = self.root / QUEUE_WORK_DIR / "worktrees"
        parent.mkdir(parents=True, exist_ok=True)
        path = parent / f"r{round_number:03d}-{uuid.uuid4().hex[:8]}"
        try:
            repo.run(
                "worktree",
                "add",
                "--detach",
                str(path),
                target_head,
                isolate=True,
            )
        except GitStateError as exc:
            raise MergeQueueError(
                ERR_QUEUE_COMBO_FAILED,
                f"创建隔离组合工作树失败：{exc}",
                next_action="检查 git worktree 状态后重试",
            ) from exc
        combo = Repo(path)
        applied: dict[str, str] = {}
        for tid in combo_ids:
            candidate = self.state.candidates[tid]
            candidate_commit = candidate.candidate_commit
            try:
                current = combo.run("rev-parse", "HEAD").strip()
                merge_base = combo.run(
                    "merge-base", current, candidate_commit, isolate=True
                ).strip()
                if not merge_base:
                    raise GitStateError("候选与目标历史没有共同祖先")
                if merge_base == candidate_commit:
                    applied[tid] = current
                    continue
                commits = [
                    line.strip()
                    for line in combo.run(
                        "rev-list",
                        "--reverse",
                        f"{merge_base}..{candidate_commit}",
                        isolate=True,
                    ).splitlines()
                    if line.strip()
                ]
                if not commits:
                    applied[tid] = current
                    continue
                combo.run(
                    "-c",
                    "commit.gpgsign=false",
                    "cherry-pick",
                    "--allow-empty",
                    *commits,
                    isolate=True,
                )
            except GitStateError as exc:
                conflicts_out = combo.run(
                    "diff", "--name-only", "--diff-filter=U", check=False, isolate=True
                )
                conflict_files = sorted(
                    {
                        line.strip().replace("\\", "/")
                        for line in conflicts_out.splitlines()
                        if line.strip()
                    }
                )
                combo.run("cherry-pick", "--abort", check=False, isolate=True)
                combo.run("reset", "--hard", target_head, check=False, isolate=True)
                self._cleanup_worktree(repo, path)
                return _ComboBuild(
                    path=None,
                    applied=applied,
                    conflict_task=tid,
                    conflict_files=conflict_files,
                    error=f"应用任务 {tid} 的候选提交时冲突：{exc}",
                )
            applied[tid] = combo.run("rev-parse", "HEAD").strip()
        combo_commit = combo.run("rev-parse", "HEAD").strip()
        return _ComboBuild(path=path, combo_commit=combo_commit, applied=applied)

    # ------------------------------------------------------------------
    # 失败路由与最小复现
    # ------------------------------------------------------------------

    def _route_failure(
        self,
        outcome: AcceptanceOutcome,
        failure: AcceptanceFailure | None,
        changed_files: dict[str, list[str]],
        combo_ids: list[str],
        failure_router: FailureRouter | None,
    ) -> str | None:
        """决定失败最小复现交给哪个任务：回调优先，其次疑似文件与唯一候选。"""
        if failure_router is not None:
            try:
                routed = failure_router(outcome, changed_files, combo_ids)
            except Exception:
                routed = None
            if routed in combo_ids:
                return routed
        if outcome.owner_task_id in combo_ids:
            return outcome.owner_task_id
        if outcome.suspected_files:
            matches = [
                tid
                for tid in combo_ids
                if any(
                    _paths_overlap(suspect, changed)
                    for suspect in outcome.suspected_files
                    for changed in changed_files.get(tid, [])
                )
            ]
            if len(matches) == 1:
                return matches[0]
        if failure is not None and failure.file:
            matches = [
                tid
                for tid in combo_ids
                if any(
                    _paths_overlap(failure.file or "", changed)
                    for changed in changed_files.get(tid, [])
                )
            ]
            if len(matches) == 1:
                return matches[0]
        if len(combo_ids) == 1:
            return combo_ids[0]
        return None

    def _build_reproduction(
        self,
        *,
        round_number: int,
        target_head: str,
        combo_commit: str | None,
        combo_ids: Sequence[str],
        failed_items: Sequence[str],
        failure: AcceptanceFailure | None,
        raw_output: str,
        assignee: str | None,
        suspected_files: Sequence[str],
    ) -> MinimalReproduction:
        """生成交给具体任务（或候选组合）的最小复现文本与结构化字段。"""
        candidate_ids = {
            tid: self.state.candidates[tid].candidate_commit
            for tid in combo_ids
            if tid in self.state.candidates
        }
        failing = failure or AcceptanceFailure(message="集成验收未通过（未提供具体失败信息）")
        failing_test = failing.test
        failing_file = failing.file
        repro_command = (
            f"pytest -q {failing_test}"
            if failing_test
            else (f"运行失败检查（{failing_file}）" if failing_file else "运行组合集成验收检查")
        )
        observed = raw_output or failing.raw_output or failing.message
        observed = _truncate(observed)
        addressees = [assignee] if assignee else list(combo_ids)
        combo_label = " + ".join(
            [f"M@{_short(target_head)}"]
            + [f"{tid}@{_short(candidate_ids.get(tid))}" for tid in combo_ids]
        )
        addressee_text = "、".join(addressees)
        head_line = (
            f"致任务 {addressee_text}：候选组合 {combo_label} "
            f"集成验收失败（第 {round_number} 轮）。"
        )
        lines = [head_line]
        if failed_items:
            lines.append(f"未通过的验收条目：{'、'.join(failed_items)}")
        if failing_test:
            lines.append(f"最小失败用例：{failing_test}")
        elif failing_file:
            lines.append(f"最小失败位置：{failing_file}")
        if failing.input:
            lines.append(f"失败输入：{failing.input}")
        if failing.expected:
            lines.append(f"预期行为：{failing.expected}")
        if failing.actual:
            lines.append(f"实际行为：{failing.actual}")
        if failing.message:
            lines.append(f"失败信息：{failing.message}")
        lines.append(f"复现命令：{repro_command}")
        lines.append(
            "候选标识："
            + "；".join(f"{tid}={commit}" for tid, commit in candidate_ids.items())
            + (f"；组合提交={combo_commit}" if combo_commit else "")
        )
        if observed:
            excerpt = observed[:1_500] + ("…" if len(observed) > 1_500 else "")
            lines.append("真实输出（摘录）：\n" + excerpt)
        lines.append("请修复后重新提交该任务候选，并重新运行合并队列验证。")
        return MinimalReproduction(
            task_id=assignee,
            addressed_to=addressees,
            target_head=target_head,
            combo_commit=combo_commit,
            round=round_number,
            failed_items=list(failed_items),
            failing_test=failing_test,
            failing_file=failing_file,
            input=failing.input,
            expected=failing.expected,
            actual=failing.actual,
            failure_message=failing.message,
            observed_output=observed,
            repro_command=repro_command,
            candidate_ids=candidate_ids,
            suspected_files=list(suspected_files),
            message="\n".join(lines),
        )

    # ------------------------------------------------------------------
    # 队列处理：一轮候选组合验收
    # ------------------------------------------------------------------

    async def process(
        self,
        acceptance_runner: AcceptanceRunner | None = None,
        *,
        context: ToolContext | None = None,
        retry_failed: bool = False,
        failure_router: FailureRouter | None = None,
    ) -> QueueRunReport:
        """同一队列的验收、入队、交付使用同一排他事务；忙时明确拒绝而非覆盖状态。"""
        with self._queue_lock():
            self._reload_state()
            repo = self._repo()
            with self._workspace_lifecycle_lock(repo):
                self._reconcile_pending_delivery(repo, self.resolve_target_head())
            if self.state.pending_delivery:
                raise MergeQueueError(
                    ERR_QUEUE_DELIVERY_BLOCKED,
                    "存在未结算的交付事务，禁止启动新验收",
                    next_action="核对目标 HEAD 与 pending_delivery 后恢复",
                )
            try:
                return await self._process_unlocked(
                    acceptance_runner,
                    context=context,
                    retry_failed=retry_failed,
                    failure_router=failure_router,
                )
            except BaseException:
                # 不保留未落盘的半成品候选状态；后续事务从持久化事实重新开始。
                self.state = self._load_state()
                raise

    async def _process_unlocked(
        self,
        acceptance_runner: AcceptanceRunner | None = None,
        *,
        context: ToolContext | None = None,
        retry_failed: bool = False,
        failure_router: FailureRouter | None = None,
    ) -> QueueRunReport:
        repo = self._repo()
        target_head = self.resolve_target_head()
        previous_target = self.state.target_head
        target_moved = previous_target is not None and previous_target != target_head
        self.target_head = target_head
        self._normalize_load_states(repo, target_head)
        if retry_failed:
            for candidate in self.state.candidates.values():
                if candidate.state == "failed":
                    candidate.state = "queued"
                    candidate.failure = None
                    candidate.updated_at = _now()
        ready, waiting = self._refresh_waiting(repo, target_head)
        self.state.target_head = target_head
        report = QueueRunReport(
            target_head=target_head,
            target_previous_head=previous_target,
            target_moved=target_moved,
            waiting=waiting,
            queue_path=str(self.queue_path),
        )
        if not ready:
            if waiting:
                report.messages.append(
                    "依赖尚未齐备，候选进入 waiting，未执行验收也未标记失败："
                    + "、".join(item["task_id"] for item in waiting)
                )
            else:
                report.messages.append("当前没有待验收的候选")
            self._save()
            return report

        combo_ids = self._combo_order(repo, target_head, ready)
        candidates = self.state.candidates
        # 记录重建来源：已验收过的旧目标或契约起点落后于当前目标
        old_heads: dict[str, str] = {}
        rebuilt_reasons: list[str] = []
        for tid in combo_ids:
            candidate = candidates[tid]
            if (
                candidate.verified_target_head is not None
                and candidate.verified_target_head != target_head
            ):
                old_heads[tid] = candidate.verified_target_head
            resolved_base = self._resolve(repo, candidate.contract.base_commit)
            if resolved_base is not None and resolved_base != target_head:
                rebuilt_reasons.append(
                    f"任务 {tid} 契约起点 {_short(resolved_base)}"
                    f" 落后于目标基线 {_short(target_head)}"
                )
        rebuilt = target_moved or bool(old_heads) or bool(rebuilt_reasons)
        round_number = self.state.round + 1
        round_previous = previous_target if target_moved else None
        if round_previous is None and old_heads:
            round_previous = next(iter(old_heads.values()))
        rebuild_prefix = ""
        if target_moved and previous_target:
            rebuild_prefix = (
                f"目标分支前进 {_short(previous_target)}→{_short(target_head)}，"
                "在新基线上重建候选并重新验证；"
            )
        elif old_heads:
            old_head = next(iter(old_heads.values()))
            rebuild_prefix = (
                f"目标分支前进 {_short(old_head)}→{_short(target_head)}，"
                "在新基线上重建候选并重新验证；"
            )
        elif rebuilt_reasons:
            rebuild_prefix = "候选起点落后于目标基线，在新基线上重建并重新验证；"

        for tid in combo_ids:
            candidates[tid].state = "verifying"
            candidates[tid].updated_at = _now()

        runner: AcceptanceRunner = acceptance_runner or ToolchainAcceptanceRunner()
        build_task = asyncio.create_task(
            asyncio.to_thread(self._build_combo, repo, target_head, combo_ids, round_number)
        )
        try:
            build = await asyncio.shield(build_task)
        except asyncio.CancelledError:
            # to_thread 取消不停止 Git；先等待它结束再释放队列事务锁。
            # 即使再次取消，仍取得实际 build 结果，清理其私有工作树。
            with contextlib.suppress(Exception, asyncio.CancelledError):
                build = await drain_settled_worker(build_task)
                if build.path is not None:
                    await run_thread_settled(self._cleanup_worktree, repo, build.path)
            raise
        round_candidates = [
            RoundCandidate(
                task_id=tid,
                candidate_commit=candidates[tid].candidate_commit,
                applied_commit=build.applied.get(tid),
                writer_generation=candidates[tid].writer_generation,
                contract_digest=_contract_digest(candidates[tid].contract),
                rebuilt=rebuilt,
            )
            for tid in combo_ids
        ]
        contracts = [candidates[tid].contract for tid in combo_ids]
        acceptance_items = acceptance_items_of(contracts)
        now = _now()

        if build.path is None:
            # 组合冲突：保留冲突文件与候选标识，退回冲突任务
            conflict_task = build.conflict_task
            conflict_files = build.conflict_files
            failure = AcceptanceFailure(
                file=conflict_files[0] if conflict_files else None,
                message=build.error,
                raw_output=build.error,
            )
            assignee = conflict_task if conflict_task in combo_ids else None
            reproduction = self._build_reproduction(
                round_number=round_number,
                target_head=target_head,
                combo_commit=None,
                combo_ids=combo_ids,
                failed_items=[],
                failure=failure,
                raw_output=build.error,
                assignee=assignee,
                suspected_files=conflict_files,
            )
            observation = (
                rebuild_prefix
                + f"组合冲突：应用任务 {conflict_task} 时冲突"
                + (f"（文件：{'、'.join(conflict_files)}）" if conflict_files else "")
            )
            if assignee:
                action = f"保留冲突文件与候选标识；退回任务 {assignee} 解决冲突"
            else:
                action = "保留冲突文件与候选标识；待路由到具体任务"
            for tid in combo_ids:
                cand = candidates[tid]
                cand.updated_at = now
                cand.last_round = round_number
                cand.last_observation = observation
                if tid == assignee:
                    cand.state = "failed"
                    cand.failure = reproduction
                else:
                    cand.state = "queued"
            round_record = QueueRound(
                round=round_number,
                target_head=target_head,
                previous_target_head=round_previous,
                rebuilt_on_new_target=rebuilt,
                candidates=round_candidates,
                combo_commit=None,
                acceptance_items=acceptance_items,
                passed=False,
                actual_observation=observation,
                scheduler_action=action,
                conflicts=conflict_files,
                failure=failure,
                reproduction=reproduction,
                observed_at=now,
            )
            self.state.round = round_number
            self.state.rounds.append(round_record)
            self._save()
            report.rounds.append(round_record)
            report.messages.append(observation)
            return report

        combo_path = build.path
        combo_commit = build.combo_commit
        spill_dir = self.root / QUEUE_WORK_DIR / "spill" / f"round-{round_number:03d}"
        accept_context = _combo_context(context, combo_path, spill_dir)
        request = AcceptanceRequest(
            combo_root=combo_path,
            contracts=contracts,
            target_head=target_head,
            combo_commit=combo_commit,
            round_number=round_number,
            context=accept_context,
            acceptance_items=acceptance_items,
            candidate_commits={tid: candidates[tid].candidate_commit for tid in combo_ids},
        )
        try:
            try:
                outcome = await runner.run(request)
                if outcome.passed:
                    combo_repo = Repo(combo_path)
                    actual_combo, dirty_combo = await run_thread_settled(
                        lambda: (
                            combo_repo.run("rev-parse", "--verify", "HEAD", isolate=True).strip(),
                            combo_repo.run("status", "--porcelain", "-uall", isolate=True).strip(),
                        )
                    )
                    if actual_combo != combo_commit or dirty_combo:
                        raise GitStateError("验收期间组合工作树变化，不能复用原提交的验收结论")
                    if not all(self._candidate_writer_valid(candidates[tid]) for tid in combo_ids):
                        raise GitStateError("验收期间候选工作树写者或版本变化，必须重新验收")
            except Exception as exc:
                message = f"验收执行异常：{type(exc).__name__}: {exc}"
                outcome = AcceptanceOutcome(
                    passed=False,
                    summary=message,
                    failures=[AcceptanceFailure(message=message, raw_output=message)],
                    raw_output=message,
                )
        finally:
            await run_thread_settled(self._cleanup_worktree, repo, combo_path)

        failed_items = [
            item for item in acceptance_items if not bool(outcome.item_results.get(item, False))
        ]
        if not acceptance_items:
            failed_items = [item for item, ok in outcome.item_results.items() if not ok]
        effective_passed = outcome.passed and not failed_items
        summary_parts = [outcome.summary or ("集成验收通过" if outcome.passed else "集成验收失败")]
        if failed_items and outcome.passed:
            summary_parts.append("验收条目未通过： " + "、".join(failed_items))
        elif failed_items and not any(item in (outcome.summary or "") for item in failed_items):
            summary_parts.append("未通过的验收条目： " + "、".join(failed_items))
        if outcome.failures and outcome.failures[0].test:
            summary_parts.append(
                "失败用例："
                + "、".join(
                    item.test or item.file or "未知失败"
                    for item in outcome.failures[:3]
                    if item.test or item.file
                )
            )
        observation = rebuild_prefix + "；".join(summary_parts)
        failure: AcceptanceFailure | None = outcome.failures[0] if outcome.failures else None
        if failure is None and not effective_passed:
            failure = AcceptanceFailure(
                message="；".join(summary_parts),
                raw_output=outcome.raw_output,
            )
        raw_output = outcome.raw_output or (failure.raw_output if failure else "")

        if effective_passed:
            verified_ref: str | None = None
            if combo_commit:
                verified_ref = f"{VERIFIED_REF_PREFIX}-{round_number:03d}"
                with contextlib.suppress(OSError, GitStateError):
                    await run_thread_settled(
                        repo.run, "update-ref", verified_ref, combo_commit, isolate=True
                    )
            action = (
                "记录已验收候选与证据"
                + (f"（{verified_ref}）" if verified_ref else "")
                + "；可交付补丁与测试报告"
            )
            if rebuild_prefix:
                action += "；已完成新基线重建与重新验证"
            round_record = QueueRound(
                round=round_number,
                target_head=target_head,
                previous_target_head=round_previous,
                rebuilt_on_new_target=rebuilt,
                candidates=round_candidates,
                combo_commit=combo_commit,
                verified_ref=verified_ref,
                acceptance_items=acceptance_items,
                passed=True,
                verdict=outcome.verdict,
                execution=outcome.execution,
                coverage=outcome.coverage,
                checks=list(outcome.checks),
                actual_observation=observation,
                scheduler_action=action,
                observed_at=now,
            )
            round_record.verify_digest = _round_digest(round_record)
            for tid in combo_ids:
                cand = candidates[tid]
                cand.state = "passed"
                cand.verified_target_head = target_head
                cand.verified_combo_commit = combo_commit
                cand.verified_applied_commit = build.applied.get(tid)
                cand.verified_round = round_number
                cand.last_round = round_number
                cand.last_observation = observation
                cand.failure = None
                cand.waiting_for = []
                cand.blocking_reason = None
                cand.stale_reason = None
                cand.updated_at = now
            self.state.round = round_number
            self.state.rounds.append(round_record)
            self._save()
            report.rounds.append(round_record)
            report.messages.append(observation)
            return report

        # 失败：路由最小复现到具体任务（或候选组合）
        changed_by_task = {tid: list(candidates[tid].changed_files) for tid in combo_ids}
        assignee = self._route_failure(outcome, failure, changed_by_task, combo_ids, failure_router)
        reproduction = self._build_reproduction(
            round_number=round_number,
            target_head=target_head,
            combo_commit=combo_commit,
            combo_ids=combo_ids,
            failed_items=failed_items,
            failure=failure,
            raw_output=raw_output,
            assignee=assignee,
            suspected_files=outcome.suspected_files,
        )
        if assignee:
            action = f"保留失败输入、真实输出和候选标识；将最小复现交给任务 {assignee} 修复"
        else:
            action = "保留失败输入、真实输出和候选标识；待路由到具体任务"
        if rebuild_prefix:
            action += "；目标分支已前进，失败发生在重建后的新基线上"
        round_record = QueueRound(
            round=round_number,
            target_head=target_head,
            previous_target_head=round_previous,
            rebuilt_on_new_target=rebuilt,
            candidates=round_candidates,
            combo_commit=combo_commit,
            acceptance_items=acceptance_items,
            passed=False,
            verdict=outcome.verdict,
            execution=outcome.execution,
            coverage=outcome.coverage,
            checks=list(outcome.checks),
            actual_observation=observation,
            scheduler_action=action,
            failure=failure,
            reproduction=reproduction,
            observed_at=now,
        )
        for tid in combo_ids:
            cand = candidates[tid]
            cand.updated_at = now
            cand.last_round = round_number
            cand.last_observation = observation
            if assignee is None or tid == assignee:
                cand.state = "failed"
                cand.failure = reproduction
            else:
                cand.state = "queued"
                cand.stale_reason = None
        self.state.round = round_number
        self.state.rounds.append(round_record)
        self._save()
        report.rounds.append(round_record)
        report.messages.append(observation)
        return report

    # ------------------------------------------------------------------
    # 交付前核对与补丁/报告
    # ------------------------------------------------------------------

    def _delivery_closure(self, repo: Repo, target_head: str, task_ids: Sequence[str]) -> list[str]:
        """交付任务集合包含未在目标中的依赖候选。"""
        candidates = self.state.candidates
        selected: set[str] = set()
        for tid in task_ids:
            if tid not in candidates:
                raise MergeQueueError(
                    ERR_QUEUE_DELIVERY_BLOCKED,
                    f"交付请求包含未知任务：{tid}",
                    next_action="检查任务 id 或先加入队列",
                )
            selected.add(tid)
        stack = list(selected)
        while stack:
            tid = stack.pop()
            for dep in candidates[tid].contract.depends_on:
                if dep not in candidates or dep in selected:
                    continue
                dep_candidate = candidates[dep]
                if self._is_ancestor(repo, dep_candidate.candidate_commit, target_head):
                    continue
                selected.add(dep)
                stack.append(dep)
        return sorted(selected)

    def _combo_changed_files(self, repo: Repo, base: str, combo_commit: str) -> list[str]:
        out = repo.run(
            "diff", "--name-only", "--no-renames", "-z", base, combo_commit, "--", isolate=True
        )
        return sorted({path for path in out.split("\0") if path})

    def _validate_combo_scope(
        self, repo: Repo, verified_target: str, combo_commit: str, cands: Sequence[QueueCandidate]
    ) -> list[str]:
        from xsgent.agent.toolchain.isolation import path_in_scope

        combined_scope = [pattern for cand in cands for pattern in cand.contract.write_scope]
        if not combined_scope:
            return []
        combo_files = self._combo_changed_files(repo, verified_target, combo_commit)
        return sorted(path for path in combo_files if not path_in_scope(path, combined_scope))

    def _prepare_delivery_plan(
        self,
        repo: Repo,
        actual_head: str,
        *,
        merge_permission: bool,
        task_ids: Sequence[str] | None,
    ) -> _DeliveryPlan | DeliveryReport:
        """在队列锁内完成交付前全量一致性与凭据门禁校验，返回交付计划或拦截报告。"""
        if (
            self.state.pending_delivery
            and self.state.pending_delivery.get("status") == "unknown_conflict"
        ):
            intent = self.state.pending_delivery
            risks = [
                _DYNAMIC_DEPENDENCY_RISK,
                "存在未结算的交付冲突：目标 HEAD 既不是预期旧基线也不是目标组合提交，"
                "未自动 reset 工作区，需人工核对后重新验证",
            ]
            return DeliveryReport(
                ready=False,
                consistent=False,
                mode="blocked",
                target_ref=self.target_ref,
                actual_target_head=actual_head,
                verified_target_head=intent.get("expected_old_head"),
                verified_combo_commit=intent.get("combo_commit"),
                tasks=list(intent.get("tasks") or []),
                merge_permission=merge_permission,
                test_report={
                    "passed": False,
                    "error": "pending_delivery_conflict",
                    "pending_delivery": dict(intent),
                },
                remaining_risks=risks,
                message=(
                    "交付被拦截：检测到未结算的合并交付冲突（目标 HEAD 已偏离预期），"
                    "不会自动重置工作区；请核对仓库状态并重新验收"
                ),
            )

        candidates = self.state.candidates
        requested_tasks: list[str]
        if task_ids is None:
            requested_tasks = sorted(
                tid for tid, candidate in candidates.items() if candidate.state == "passed"
            )
            selected = (
                self._delivery_closure(repo, actual_head, requested_tasks)
                if requested_tasks
                else []
            )
        else:
            requested_tasks = list(dict.fromkeys(task_ids))
            selected = self._delivery_closure(repo, actual_head, requested_tasks)

        if not selected:
            risks = [_DYNAMIC_DEPENDENCY_RISK]
            message = "没有已通过的候选可交付；请先运行合并队列验收"
            return DeliveryReport(
                ready=False,
                consistent=True,
                mode="blocked",
                target_ref=self.target_ref,
                actual_target_head=actual_head,
                merge_permission=merge_permission,
                remaining_risks=risks,
                message=message,
            )

        cands = [candidates[tid] for tid in selected]
        pending_worktrees = (
            self._pending_worktrees() if any(c.worktree_id for c in cands) else set()
        )
        pending_tasks = [
            c.contract.task_id for c in cands
            if c.worktree_id in pending_worktrees or not self._candidate_writer_valid(c)
        ]
        if pending_tasks:
            return DeliveryReport(
                ready=False, consistent=False, mode="blocked", target_ref=self.target_ref,
                actual_target_head=actual_head, tasks=selected, merge_permission=merge_permission,
                remaining_risks=["候选工作树尚有待结算写者"],
                message="禁止交付未结算工作树：" + "、".join(pending_tasks),
            )
        non_passed = [tid for tid in selected if candidates[tid].state != "passed"]
        if non_passed:
            risks = [_DYNAMIC_DEPENDENCY_RISK]
            message = "候选状态不是 passed，不能交付：" + "、".join(
                f"{tid}={candidates[tid].state}" for tid in non_passed
            )
            return DeliveryReport(
                ready=False,
                consistent=True,
                mode="blocked",
                target_ref=self.target_ref,
                actual_target_head=actual_head,
                tasks=selected,
                merge_permission=merge_permission,
                remaining_risks=risks,
                message=message,
            )

        verified_heads = {cand.verified_target_head for cand in cands}
        verified_combos = {cand.verified_combo_commit for cand in cands}
        if (
            len(verified_heads) != 1
            or len(verified_combos) != 1
            or None in verified_heads
            or None in verified_combos
        ):
            risks = [_DYNAMIC_DEPENDENCY_RISK]
            message = "候选不在同一个已验证组合中，无法生成一致的交付补丁；请重新运行合并队列"
            return DeliveryReport(
                ready=False,
                consistent=False,
                mode="blocked",
                target_ref=self.target_ref,
                actual_target_head=actual_head,
                tasks=selected,
                merge_permission=merge_permission,
                remaining_risks=risks,
                message=message,
            )
        verified_target = next(iter(verified_heads))
        combo_commit = next(iter(verified_combos))
        assert verified_target is not None and combo_commit is not None

        if actual_head != verified_target:
            now = _now()
            for cand in cands:
                if cand.state == "passed" and cand.verified_target_head != actual_head:
                    cand.state = "stale"
                    cand.stale_reason = (
                        f"目标分支前进 {_short(verified_target)}→{_short(actual_head)}，"
                        "已验证候选过期，需重新运行合并队列"
                    )
                    cand.updated_at = now
            self._save()
            risks = [
                _DYNAMIC_DEPENDENCY_RISK,
                f"交付前一致性校验失败：已验证起点 {verified_target}，"
                f"实际目标 HEAD {actual_head}；"
                "目标分支已前进，候选必须在新基线上重建并重新验证",
            ]
            message = (
                "交付被拦截：实际目标 HEAD 与已验证候选起点不一致（"
                f"{_short(actual_head)} != {_short(verified_target)}）；"
                "请重新运行合并队列（merge_queue_process）重建并重验候选"
            )
            return DeliveryReport(
                ready=False,
                consistent=False,
                mode="blocked",
                target_ref=self.target_ref,
                actual_target_head=actual_head,
                verified_target_head=verified_target,
                verified_combo_commit=combo_commit,
                tasks=selected,
                merge_permission=merge_permission,
                remaining_risks=risks,
                message=message,
            )

        # 权威 QueueRound 凭据校验（严格精确集合匹配，缺失/篡改/替换一律 fail-closed）
        round_record: QueueRound | None = None
        for item in reversed(self.state.rounds):
            if (
                item.passed
                and item.combo_commit == combo_commit
                and item.target_head == verified_target
                and item.candidates
            ):
                round_record = item
                break

        if round_record is None:
            risks = [
                _DYNAMIC_DEPENDENCY_RISK,
                "缺失与当前组合提交及目标基线匹配的已通过验收轮次凭据，禁止交付",
            ]
            return DeliveryReport(
                ready=False,
                consistent=False,
                mode="blocked",
                target_ref=self.target_ref,
                actual_target_head=actual_head,
                verified_target_head=verified_target,
                verified_combo_commit=combo_commit,
                tasks=selected,
                merge_permission=merge_permission,
                test_report={
                    "round": None,
                    "target_head": verified_target,
                    "combo_commit": combo_commit,
                    "tasks": selected,
                    "requested_tasks": requested_tasks,
                    "passed": False,
                    "checks": [],
                    "error": "missing_verified_round",
                },
                remaining_risks=risks,
                message=(
                    "交付被拦截：找不到对应组合提交的已通过验收轮次记录（QueueRound），"
                    "拒绝无凭据交付；请重新运行 merge_queue_process"
                ),
            )

        round_task_ids = [rc.task_id for rc in round_record.candidates]
        if len(round_task_ids) != len(set(round_task_ids)):
            risks = [_DYNAMIC_DEPENDENCY_RISK, "验收轮次凭据中存在重复任务 ID"]
            return DeliveryReport(
                ready=False,
                consistent=False,
                mode="blocked",
                target_ref=self.target_ref,
                actual_target_head=actual_head,
                verified_target_head=verified_target,
                verified_combo_commit=combo_commit,
                tasks=selected,
                merge_permission=merge_permission,
                test_report={
                    "round": round_record.round,
                    "passed": False,
                    "error": "duplicate_round_tasks",
                },
                remaining_risks=risks,
                message="交付被拦截：验收轮次记录包含重复任务 ID，凭据不一致",
            )

        round_task_set = set(round_task_ids)
        selected_set = set(selected)
        if round_task_set != selected_set:
            extra_unselected = sorted(round_task_set - selected_set)
            missing_from_round = sorted(selected_set - round_task_set)
            added_deps = sorted(selected_set - set(requested_tasks))
            detail_parts: list[str] = []
            if extra_unselected:
                detail_parts.append("组合中包含未选择任务：" + "、".join(extra_unselected))
            if missing_from_round:
                detail_parts.append(
                    "所选任务不在该验收轮次中：" + "、".join(missing_from_round)
                )
            detail = "；".join(detail_parts)
            risks = [
                _DYNAMIC_DEPENDENCY_RISK,
                f"交付集合与已验收组合集合不一致（{detail}）；禁止从整包组合中选择性交付",
            ]
            return DeliveryReport(
                ready=False,
                consistent=False,
                mode="blocked",
                target_ref=self.target_ref,
                actual_target_head=actual_head,
                verified_target_head=verified_target,
                verified_combo_commit=combo_commit,
                tasks=selected,
                merge_permission=merge_permission,
                test_report={
                    "round": round_record.round,
                    "target_head": verified_target,
                    "combo_commit": combo_commit,
                    "passed": False,
                    "error": "delivery_set_mismatch",
                    "requested_tasks": requested_tasks,
                    "dependency_closure": selected,
                    "added_dependencies": added_deps,
                    "verified_tasks": sorted(round_task_set),
                    "extra_unselected_tasks": extra_unselected,
                    "missing_tasks": missing_from_round,
                },
                remaining_risks=risks,
                message=(
                    f"交付被拦截：所选交付集合与已验收组合集合不相等（{detail}）；"
                    "请交付完整已验收集合，或仅针对所需任务重新验收后再交付"
                ),
            )

        # 校验候选提交与验收轮次冻结的提交完全一致，防止同 task_id 替换复用旧证据
        mismatched_commits: list[str] = []
        for rc in round_record.candidates:
            cand = candidates.get(rc.task_id)
            if (
                cand is None
                or cand.candidate_commit != rc.candidate_commit
                or cand.writer_generation != rc.writer_generation
                or rc.contract_digest != _contract_digest(cand.contract)
                or (
                    cand.verified_round is not None
                    and cand.verified_round != round_record.round
                )
            ):
                mismatched_commits.append(rc.task_id)
        if mismatched_commits:
            risks = [
                _DYNAMIC_DEPENDENCY_RISK,
                "候选提交与已验收轮次冻结提交不一致：" + "、".join(sorted(mismatched_commits)),
            ]
            return DeliveryReport(
                ready=False,
                consistent=False,
                mode="blocked",
                target_ref=self.target_ref,
                actual_target_head=actual_head,
                verified_target_head=verified_target,
                verified_combo_commit=combo_commit,
                tasks=selected,
                merge_permission=merge_permission,
                test_report={
                    "round": round_record.round,
                    "passed": False,
                    "error": "candidate_commit_mismatch",
                    "mismatched_tasks": sorted(mismatched_commits),
                },
                remaining_risks=risks,
                message=(
                    "交付被拦截：候选提交已被更新，与已验收轮次凭据不匹配（"
                    + "、".join(sorted(mismatched_commits))
                    + "）；请重新运行 merge_queue_process"
                ),
            )

        if (
            not round_record.verify_digest
            or round_record.verify_digest != _round_digest(round_record)
        ):
            return DeliveryReport(
                ready=False, consistent=False, mode="blocked", target_ref=self.target_ref,
                actual_target_head=actual_head, verified_target_head=verified_target,
                verified_combo_commit=combo_commit, tasks=selected,
                merge_permission=merge_permission,
                test_report={"passed": False, "error": "verify_digest_stale"},
                message="验收证据摘要缺失或变化，必须重新验收",
            )

        if self._resolve(repo, combo_commit) != combo_commit:
            risks = [
                _DYNAMIC_DEPENDENCY_RISK,
                f"已验证组合提交 {combo_commit} 在仓库中不可解析，禁止交付",
            ]
            return DeliveryReport(
                ready=False,
                consistent=False,
                mode="blocked",
                target_ref=self.target_ref,
                actual_target_head=actual_head,
                verified_target_head=verified_target,
                verified_combo_commit=combo_commit,
                tasks=selected,
                merge_permission=merge_permission,
                test_report={
                    "round": round_record.round,
                    "passed": False,
                    "error": "combo_commit_unresolvable",
                },
                remaining_risks=risks,
                message=f"交付被拦截：组合提交 {_short(combo_commit)} 不可解析",
            )

        out_of_scope = sorted(
            {path for cand in cands for path in cand.out_of_scope_files}
            | set(self._validate_combo_scope(repo, verified_target, combo_commit, cands))
        )
        if out_of_scope:
            risks = [
                _DYNAMIC_DEPENDENCY_RISK,
                "实际改动超出 write_scope 授权范围（未自行扩大授权）："
                + "、".join(out_of_scope),
            ]
            message = (
                "交付被拦截：候选存在授权写入范围外的改动，需单独确认/授权后再交付："
                + "、".join(out_of_scope)
            )
            return DeliveryReport(
                ready=False,
                consistent=True,
                mode="blocked",
                target_ref=self.target_ref,
                actual_target_head=actual_head,
                verified_target_head=verified_target,
                verified_combo_commit=combo_commit,
                tasks=selected,
                merge_permission=merge_permission,
                remaining_risks=risks,
                message=message,
            )

        return _DeliveryPlan(
            actual_head=actual_head,
            verified_target=verified_target,
            combo_commit=combo_commit,
            requested_tasks=requested_tasks,
            selected=selected,
            candidates=cands,
            round_record=round_record,
            round_task_set=round_task_set,
        )

    def _build_delivery_test_report(
        self, plan: _DeliveryPlan
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """基于已校验的交付计划组装测试报告与已应用提交映射。"""
        round_record = plan.round_record
        applied_commits = {
            rc.task_id: rc.applied_commit
            for rc in round_record.candidates
            if rc.applied_commit is not None
        }
        test_report: dict[str, Any] = {
            "round": round_record.round,
            "target_head": plan.verified_target,
            "combo_commit": plan.combo_commit,
            "verified_ref": round_record.verified_ref,
            "tasks": plan.selected,
            "requested_tasks": plan.requested_tasks,
            "verified_tasks": sorted(plan.round_task_set),
            "acceptance_items": list(round_record.acceptance_items),
            "passed": True,
            "verdict": round_record.verdict,
            "execution": round_record.execution,
            "coverage": round_record.coverage,
            "checks": list(round_record.checks),
            "observation": round_record.actual_observation,
            "candidate_commits": {
                tid: self.state.candidates[tid].candidate_commit for tid in plan.selected
            },
            "applied_commits": applied_commits,
        }
        return test_report, applied_commits

    def deliver(
        self,
        *,
        merge_permission: bool = False,
        task_ids: Sequence[str] | None = None,
        _cancel_event: Event | None = None,
    ) -> DeliveryReport:
        """交付前核对实际目标 HEAD 与已验证候选起点，输出补丁、报告与剩余风险。

        默认没有合并权限：只交付补丁、测试报告与剩余风险，不修改目标分支、不 push。
        显式 ``merge_permission=True`` 且目标为当前干净检出的分支时才尝试快进合并。
        取消在启动 merge 前生效；已启动的 Git 操作必须完成并核对实际 HEAD，
        不能按调用方取消猜测是否提交。
        """
        with self._queue_lock(), self._workspace_lifecycle_lock(self._repo()):
            self._reload_state()
            repo = self._repo()
            actual_head = self.resolve_target_head()
            self._reconcile_pending_delivery(repo, actual_head)
            operation_id = uuid.uuid4().hex[:12]

            def cancelled() -> bool:
                return _cancel_event is not None and _cancel_event.is_set()

            def stop_before_commit(plan: _DeliveryPlan | None = None) -> DeliveryReport | None:
                if not cancelled():
                    return None
                # 只撤销本次尚未提交 Git 的 intent，既有冲突事务不能在取消时清除。
                intent = self.state.pending_delivery
                if intent is not None and intent.get("operation_id") == operation_id:
                    self.state.pending_delivery = None
                current_head = self.resolve_target_head()
                tasks = list(plan.selected if plan else task_ids or [])
                self.state.deliveries.append(
                    {
                        "operation_id": operation_id,
                        "delivered_at": _now(),
                        "mode": "blocked",
                        "target_ref": self.target_ref,
                        "target_head": current_head,
                        "tasks": tasks,
                        "merge_permission": merge_permission,
                        "merged": False,
                        "settlement": "cancelled_before_commit",
                        "cancel_requested": True,
                    }
                )
                self._save()
                return DeliveryReport(
                    ready=False,
                    consistent=False,
                    mode="blocked",
                    target_ref=self.target_ref,
                    actual_target_head=current_head,
                    tasks=tasks,
                    merge_permission=merge_permission,
                    verified_target_head=plan.verified_target if plan else None,
                    verified_combo_commit=plan.combo_commit if plan else None,
                    test_report={"passed": False, "error": "delivery_cancelled"},
                    operation_id=operation_id,
                    settlement="cancelled_before_commit",
                    cancel_requested=True,
                    message="交付已取消；本次未提交目标分支。",
                )

            if (stopped := stop_before_commit()) is not None:
                return stopped
            plan_or_blocked = self._prepare_delivery_plan(
                repo,
                actual_head,
                merge_permission=merge_permission,
                task_ids=task_ids,
            )
            if isinstance(plan_or_blocked, DeliveryReport):
                return plan_or_blocked
            plan = plan_or_blocked
            if (stopped := stop_before_commit(plan)) is not None:
                return stopped

            try:
                patch = repo.run(
                    "diff",
                    "--binary",
                    plan.verified_target,
                    plan.combo_commit,
                    "--",
                    isolate=True,
                )
            except GitStateError as exc:
                raise MergeQueueError(
                    ERR_QUEUE_DELIVERY_BLOCKED,
                    f"生成交付补丁失败：{exc}",
                    next_action="确认已验证组合提交仍可访问后重试",
                ) from exc

            test_report, applied_commits = self._build_delivery_test_report(plan)
            remaining_risks = [_DYNAMIC_DEPENDENCY_RISK]
            mode: DeliveryMode = "patch_only"
            merged = False
            if (stopped := stop_before_commit(plan)) is not None:
                return stopped
            if merge_permission:
                current_branch = repo.run(
                    "symbolic-ref", "--quiet", "--short", "HEAD", check=False, isolate=True
                ).strip()
                target_is_current = self.target_ref == "HEAD" or self.target_ref == current_branch
                if not target_is_current:
                    remaining_risks.append(
                        "目标分支不是当前检出分支，未自动合并；已交付补丁，不自行扩大授权"
                    )
                else:
                    dirty = repo.run("status", "--porcelain", check=False, isolate=True)
                    if dirty.strip():
                        remaining_risks.append("主工作区不干净，无法安全快进合并；回退为补丁交付")
                    else:
                        if (stopped := stop_before_commit(plan)) is not None:
                            return stopped
                        self.state.pending_delivery = {
                            "operation_id": operation_id,
                            "expected_old_head": plan.actual_head,
                            "combo_commit": plan.combo_commit,
                            "round": plan.round_record.round,
                            "tasks": list(plan.selected),
                            "candidate_commits": dict(test_report["candidate_commits"]),
                            "applied_commits": dict(applied_commits),
                            "writer_generations": {
                                c.task_id: c.writer_generation for c in plan.candidates
                            },
                            "verify_digest": plan.round_record.verify_digest,
                            "merge_permission": True,
                            "created_at": _now(),
                        }
                        self._save()
                        try:
                            if (
                                self.resolve_target_head() != plan.actual_head
                                or repo.run("status", "--porcelain", "-uall", isolate=True).strip()
                                or not all(self._candidate_writer_valid(c) for c in plan.candidates)
                            ):
                                raise GitStateError("交付前版本或写者已变化，拒绝执行快进")
                            # 这是不可逆提交边界。取消发生在此边界之后时，
                            # 继续执行下面的 HEAD 核对与 journal 结算。
                            if (stopped := stop_before_commit(plan)) is not None:
                                return stopped
                            repo.run("merge", "--ff-only", plan.combo_commit, isolate=True)
                        except GitStateError as exc:
                            remaining_risks.append(f"快进命令异常，重新核对实际 HEAD：{exc}")
                        # 即使命令异常，也可能已经修改引用；不能提前删除事务凭据。
                        new_head = self.resolve_target_head()
                        clean_after = not repo.run(
                            "status", "--porcelain", "-uall", isolate=True
                        ).strip()
                        if new_head == plan.combo_commit and clean_after:
                            merged = True
                            mode = "merge"
                        elif new_head == plan.actual_head and clean_after:
                            self.state.pending_delivery = None
                            remaining_risks.append("目标 HEAD 未改变，回退为补丁交付")
                        else:
                            self._reconcile_pending_delivery(repo, new_head)
                            return DeliveryReport(
                                ready=False,
                                consistent=False,
                                mode="blocked",
                                target_ref=self.target_ref,
                                actual_target_head=new_head,
                                verified_target_head=plan.verified_target,
                                verified_combo_commit=plan.combo_commit,
                                tasks=plan.selected,
                                merge_permission=merge_permission,
                                test_report={"passed": False, "error": "pending_delivery_conflict"},
                                remaining_risks=remaining_risks,
                                message="交付后 HEAD 与预期不符，保留事务现场，需人工核对",
                                operation_id=operation_id,
                                settlement="unknown_conflict",
                                cancel_requested=cancelled(),
                            )
                if merged:
                    now = _now()
                    for cand in plan.candidates:
                        cand.state = "delivered"
                        cand.updated_at = now
                    self.state.pending_delivery = None
                    remaining_risks.append("已按显式 merge_permission 快进目标分支；未执行 push")
                else:
                    mode = "patch_only"
            else:
                remaining_risks.append(
                    "无合并权限：仅交付补丁、测试报告与剩余风险；未修改目标分支，未执行 push"
                )

            if not merged and (stopped := stop_before_commit(plan)) is not None:
                return stopped
            cancel_requested = cancelled()
            if merged and cancel_requested:
                remaining_risks.append("收到取消请求时 Git 合并已提交，已按实际 HEAD 结算")
            settlement = "committed" if merged else "patch_only"
            if mode == "merge":
                message = (
                    f"已核对目标 HEAD 与已验证候选起点一致（{_short(plan.verified_target)}），"
                    f"并按显式合并权限快进合并任务 {'、'.join(plan.selected)}；未 push。"
                )
            else:
                message = (
                    f"已核对目标 HEAD 与已验证候选起点一致（{_short(plan.verified_target)}）；"
                    f"交付方式：补丁（{len(patch)} 字符）+ 测试报告 + 剩余风险；"
                    "未修改目标分支、未 push。"
                )
            report = DeliveryReport(
                ready=True,
                consistent=True,
                mode=mode,
                target_ref=self.target_ref,
                actual_target_head=plan.actual_head,
                verified_target_head=plan.verified_target,
                verified_combo_commit=plan.combo_commit,
                tasks=plan.selected,
                merge_permission=merge_permission,
                patch=patch,
                test_report=test_report,
                remaining_risks=remaining_risks,
                message=message,
                operation_id=operation_id,
                settlement=settlement,
                cancel_requested=cancel_requested,
            )
            self.state.deliveries.append(
                {
                    "operation_id": operation_id,
                    "delivered_at": _now(),
                    "mode": mode,
                    "target_ref": self.target_ref,
                    "target_head": plan.actual_head,
                    "new_target_head": plan.combo_commit if merged else plan.actual_head,
                    "combo_commit": plan.combo_commit,
                    "round": plan.round_record.round,
                    "tasks": list(plan.selected),
                    "merge_permission": merge_permission,
                    "merged": merged,
                    "settlement": settlement,
                    "cancel_requested": cancel_requested,
                }
            )
            self._save()
            return report

    # ------------------------------------------------------------------
    # 状态查询
    # ------------------------------------------------------------------

    def summary(self) -> dict[str, Any]:
        """导出队列状态摘要（含轮次表与等待列表）。"""
        waiting = [
            {
                "task_id": tid,
                "state": candidate.state,
                "waiting_for": list(candidate.waiting_for),
                "blocking_reason": candidate.blocking_reason,
                "candidate_commit": candidate.candidate_commit,
            }
            for tid, candidate in sorted(self.state.candidates.items())
            if candidate.state == "waiting"
        ]
        return {
            "queue_path": str(self.queue_path),
            "target_ref": self.target_ref,
            "target_head": self.state.target_head,
            "round": self.state.round,
            "candidates": {
                tid: {
                    "task_id": tid,
                    "contract": candidate.contract.contract,
                    "goal": candidate.contract.goal,
                    "candidate_commit": candidate.candidate_commit,
                    "state": candidate.state,
                    "waiting_for": list(candidate.waiting_for),
                    "blocking_reason": candidate.blocking_reason,
                    "out_of_scope_files": list(candidate.out_of_scope_files),
                    "verified_target_head": candidate.verified_target_head,
                    "verified_combo_commit": candidate.verified_combo_commit,
                    "verified_round": candidate.verified_round,
                    "stale_reason": candidate.stale_reason,
                    "last_observation": candidate.last_observation,
                    "failure": (
                        candidate.failure.model_dump(mode="json")
                        if candidate.failure is not None
                        else None
                    ),
                }
                for tid, candidate in sorted(self.state.candidates.items())
            },
            "waiting": waiting,
            "rounds_table": render_rounds_table(self.state.rounds),
            "rounds": [item.model_dump(mode="json") for item in self.state.rounds],
            "deliveries": list(self.state.deliveries),
            "pending_delivery": self.state.pending_delivery,
            "updated_at": self.state.updated_at,
        }
