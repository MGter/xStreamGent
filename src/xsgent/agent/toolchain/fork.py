"""从同一检查点分叉比较探索路径（设计 0024 §6 末段）。

支持从同一检查点分叉出多条探索路径，每条记录候选提交/工作区与结果，并用**同一套验收条件**
比较：验收条目与附加标准在会话创建时固定并计算 ``acceptance_fingerprint``，每条路径收到的
验收请求完全一致；若验收器返回的结果声明了不同的验收标准指纹，则直接判为不合法，避免
“给不同路径选不同验收标准”的作弊。验收器可注入 fake，也可复用阶段 1 的 ``run_verify``。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from xsgent.agent.git_state import GitStateError, ensure_excluded, open_repo
from xsgent.agent.toolchain.checkpoint import Checkpoint, CheckpointManager
from xsgent.agent.toolchain.contract import (
    Coverage,
    DiagnosticIssue,
    ExecutionState,
    TestFailureIssue,
    Verdict,
)
from xsgent.agent.toolchain.facade import VerifyRequest, run_verify
from xsgent.agent.worktrees import atomic_write_json

FORK_SCHEMA_VERSION = 1
FORK_RELATIVE_PATH = Path(".xsgent") / "checkpoint-forks.json"
ERR_FORK_LOAD_FAILED = "FORK_LOAD_FAILED"
ERR_FORK_NOT_FOUND = "FORK_NOT_FOUND"
ERR_FORK_ACCEPTANCE_MISMATCH = "FORK_ACCEPTANCE_MISMATCH_INVALID"
ERR_FORK_ACCEPTANCE_EMPTY = "FORK_ACCEPTANCE_EMPTY"

Clock = Callable[[], datetime]
PathState = Literal["pending", "passed", "failed", "error"]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


class ForkError(Exception):
    """分叉路径比较错误。"""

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
        return {
            "ok": False,
            "error": {"code": self.code, "message": self.message},
            "next_action": self.next_action,
            "data": self.data,
        }


def acceptance_fingerprint(
    acceptance: Sequence[str],
    criteria: Mapping[str, Any] | None = None,
) -> str:
    """固定验收条件的稳定指纹：验收条目有序去重 + 附加标准。"""
    payload = {
        "acceptance": list(dict.fromkeys(str(item) for item in acceptance)),
        "criteria": dict(sorted((str(k), v) for k, v in (criteria or {}).items())),
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ForkPath(BaseModel):
    """一条探索路径及其候选/结果。"""

    path_id: str
    label: str
    candidate_commit: str | None = None
    workspace: str | None = None
    description: str = ""
    state: PathState = "pending"
    passed: bool | None = None
    summary: str = ""
    result: dict[str, Any] = Field(default_factory=dict)
    updated_at: str = ""


class ForkSession(BaseModel):
    """同一检查点的分叉比较会话。"""

    schema_version: int = FORK_SCHEMA_VERSION
    checkpoint_id: str
    acceptance: list[str] = Field(default_factory=list)
    criteria: dict[str, Any] = Field(default_factory=dict)
    acceptance_fingerprint: str = ""
    paths: list[ForkPath] = Field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    compared_at: str | None = None


class ForkBook(BaseModel):
    schema_version: int = FORK_SCHEMA_VERSION
    sessions: dict[str, ForkSession] = Field(default_factory=dict)


class ForkOutcome(BaseModel):
    """一条路径的验收结果（对齐阶段 1 的契约维度）。"""

    passed: bool
    summary: str = ""
    item_results: dict[str, bool] = Field(default_factory=dict)
    failures: list[dict[str, Any]] = Field(default_factory=list)
    verdict: str | None = None
    execution: str | None = None
    coverage: str | None = None
    checks: list[dict[str, Any]] = Field(default_factory=list)
    evidence_ref: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class ForkAcceptanceRequest:
    """交给验收器的一条路径请求；同一会话内验收条件完全一致。"""

    checkpoint_id: str
    checkpoint: Checkpoint
    path: ForkPath
    acceptance_items: list[str]
    criteria: dict[str, Any]
    acceptance_fingerprint: str
    root: Path


class ForkRunner(Protocol):
    """可注入的分叉路径验收器。"""

    async def __call__(self, request: ForkAcceptanceRequest) -> ForkOutcome: ...


class ForkComparison(BaseModel):
    """一次分叉比较报告。"""

    ok: bool = True
    checkpoint_id: str
    acceptance: list[str]
    criteria: dict[str, Any]
    acceptance_fingerprint: str
    same_criteria: bool = True
    paths: list[ForkPath]
    passed_paths: list[str] = Field(default_factory=list)
    failed_paths: list[str] = Field(default_factory=list)
    selected_path_id: str | None = None
    message: str = ""


class ForkManager:
    """检查点分叉会话的创建、路径登记与同标准比较。"""

    def __init__(
        self,
        root: Path,
        *,
        clock: Clock | None = None,
        path: Path | None = None,
        checkpoint_manager: CheckpointManager | None = None,
    ) -> None:
        self.root = root.resolve()
        self.clock: Clock = clock or _utc_now
        self.path = path or (self.root / FORK_RELATIVE_PATH)
        self.checkpoint_manager = checkpoint_manager or CheckpointManager(
            self.root, clock=self.clock
        )

    def _now(self, now: datetime | None = None) -> datetime:
        return (now or self.clock()).astimezone(UTC)

    def _load(self) -> ForkBook:
        if not self.path.is_file():
            return ForkBook()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ForkError(
                ERR_FORK_LOAD_FAILED,
                f"分叉记录损坏或无法读取：{self.path}",
                next_action="检查 .xsgent/checkpoint-forks.json",
            ) from exc
        if not isinstance(raw, dict) or raw.get("schema_version") != FORK_SCHEMA_VERSION:
            raise ForkError(
                ERR_FORK_LOAD_FAILED,
                "分叉记录格式或版本不兼容",
                next_action="检查 .xsgent/checkpoint-forks.json",
            )
        try:
            return ForkBook.model_validate(raw)
        except Exception as exc:
            raise ForkError(
                ERR_FORK_LOAD_FAILED,
                f"分叉记录无法解析：{exc}",
                next_action="检查 .xsgent/checkpoint-forks.json",
            ) from exc

    def _save(self, book: ForkBook) -> None:
        repo = open_repo(self.root, allow_shadow=False)
        if repo is not None:
            ensure_excluded(repo, "/.xsgent/")
        atomic_write_json(self.path, book.model_dump(mode="json"))

    def _resolve_commit(self, ref: str | None) -> str | None:
        if not ref:
            return None
        repo = open_repo(self.root, allow_shadow=False)
        if repo is None:
            return ref
        try:
            return repo.run("rev-parse", "--verify", f"{ref}^{{commit}}").strip()
        except GitStateError:
            return ref

    def _normalize_path(
        self,
        spec: str | Mapping[str, Any] | ForkPath,
        index: int,
    ) -> dict[str, Any]:
        if isinstance(spec, ForkPath):
            return spec.model_dump()
        if isinstance(spec, str):
            return {"path_id": f"path-{index}", "label": spec}
        label = str(spec.get("label") or spec.get("path_id") or f"path-{index}")
        path_id = str(spec.get("path_id") or f"path-{index}")
        candidate = spec.get("candidate_commit") or spec.get("candidate_ref")
        workspace = spec.get("workspace")
        return {
            "path_id": path_id,
            "label": label,
            "candidate_commit": self._resolve_commit(str(candidate)) if candidate else None,
            "workspace": str(workspace) if workspace else None,
            "description": str(spec.get("description") or ""),
        }

    def fork(
        self,
        checkpoint_id: str,
        *,
        acceptance: Sequence[str] | None = None,
        criteria: Mapping[str, Any] | None = None,
        paths: Sequence[str | Mapping[str, Any] | ForkPath] = (),
        now: datetime | None = None,
    ) -> ForkSession:
        """从检查点分叉一条或多条路径；已存在会话时强制沿用同一套验收条件。"""
        checkpoint = self.checkpoint_manager.store.load(checkpoint_id)
        book = self._load()
        existing = book.sessions.get(checkpoint_id)
        stamp = _iso(self._now(now))
        if existing is None:
            items = list(acceptance or [])
            if not items:
                contract = checkpoint.contract or {}
                raw_acceptance = contract.get("acceptance") if isinstance(contract, dict) else None
                items = [str(item) for item in raw_acceptance or []]
            if not items:
                items = ["checkpoint-acceptance"]
            norm_criteria = dict(criteria or {})
            fingerprint = acceptance_fingerprint(items, norm_criteria)
            session = ForkSession(
                checkpoint_id=checkpoint_id,
                acceptance=list(dict.fromkeys(str(item) for item in items)),
                criteria=norm_criteria,
                acceptance_fingerprint=fingerprint,
                created_at=stamp,
                updated_at=stamp,
            )
        else:
            session = existing
            if acceptance is not None or criteria is not None:
                candidate_items = (
                    list(dict.fromkeys(str(item) for item in acceptance))
                    if acceptance is not None
                    else list(session.acceptance)
                )
                candidate_criteria = (
                    dict(criteria) if criteria is not None else dict(session.criteria)
                )
                candidate_fp = acceptance_fingerprint(candidate_items, candidate_criteria)
                if candidate_fp != session.acceptance_fingerprint:
                    raise ForkError(
                        ERR_FORK_ACCEPTANCE_MISMATCH,
                        "同一检查点的分支必须使用同一套验收条件："
                        f"会话标准 {session.acceptance_fingerprint[:12]} 与请求标准 "
                        f"{candidate_fp[:12]} 不一致",
                        next_action="沿用原验收条件，或新建检查点重新分叉",
                        data={
                            "session_acceptance": list(session.acceptance),
                            "requested_acceptance": candidate_items,
                        },
                    )
        used_ids = {path.path_id for path in session.paths}
        base_index = len(session.paths)
        for offset, spec in enumerate(paths):
            data = self._normalize_path(spec, base_index + offset + 1)
            if data["path_id"] in used_ids:
                continue
            used_ids.add(data["path_id"])
            session.paths.append(
                ForkPath(
                    path_id=str(data["path_id"]),
                    label=str(data["label"]),
                    candidate_commit=(
                        str(data["candidate_commit"]) if data.get("candidate_commit") else None
                    ),
                    workspace=str(data["workspace"]) if data.get("workspace") else None,
                    description=str(data.get("description") or ""),
                    updated_at=stamp,
                )
            )
        session.updated_at = stamp
        book.sessions[checkpoint_id] = session
        self._save(book)
        return session

    def report(self, checkpoint_id: str) -> ForkSession:
        """读取分叉会话。"""
        book = self._load()
        session = book.sessions.get(checkpoint_id)
        if session is None:
            raise ForkError(
                ERR_FORK_NOT_FOUND,
                f"检查点 {checkpoint_id} 尚未分叉",
                next_action="先调用 fork 创建路径",
            )
        return session

    async def compare(
        self,
        checkpoint_id: str,
        runner: Callable[[ForkAcceptanceRequest], ForkOutcome | Any],
        *,
        now: datetime | None = None,
    ) -> ForkComparison:
        """用同一套验收条件比较全部路径，并选出通过路径（不修改验收标准）。"""
        import inspect

        checkpoint = self.checkpoint_manager.store.load(checkpoint_id)
        book = self._load()
        session = book.sessions.get(checkpoint_id)
        if session is None:
            raise ForkError(
                ERR_FORK_NOT_FOUND,
                f"检查点 {checkpoint_id} 尚未分叉",
                next_action="先调用 fork 创建路径",
            )
        stamp = _iso(self._now(now))
        same_criteria = True
        for fork_path in session.paths:
            request = ForkAcceptanceRequest(
                checkpoint_id=checkpoint_id,
                checkpoint=checkpoint,
                path=fork_path,
                acceptance_items=list(session.acceptance),
                criteria=dict(session.criteria),
                acceptance_fingerprint=session.acceptance_fingerprint,
                root=self.root,
            )
            try:
                raw = runner(request)
                outcome_raw = await raw if inspect.isawaitable(raw) else raw
                outcome = self._coerce_outcome(outcome_raw)
                declared = outcome.details.get("acceptance_fingerprint")
                if declared is not None and declared != session.acceptance_fingerprint:
                    raise ForkError(
                        ERR_FORK_ACCEPTANCE_MISMATCH,
                        f"路径 {fork_path.path_id} 的验收结果使用了不同验收标准",
                    )
                fork_path.state = "passed" if outcome.passed else "failed"
                fork_path.passed = outcome.passed
                fork_path.summary = outcome.summary
                fork_path.result = outcome.model_dump(mode="json")
            except ForkError as exc:
                same_criteria = False
                fork_path.state = "error"
                fork_path.passed = False
                fork_path.summary = f"{exc.code}：{exc.message}"
                fork_path.result = {"error": exc.to_dict()}
            except Exception as exc:
                fork_path.state = "error"
                fork_path.passed = False
                fork_path.summary = f"验收执行异常：{exc}"
                fork_path.result = {"error": str(exc)}
            fork_path.updated_at = stamp
        passed = [item.path_id for item in session.paths if item.passed is True]
        failed = [item.path_id for item in session.paths if item.passed is not True]
        selected = passed[0] if passed else None
        session.updated_at = stamp
        session.compared_at = stamp
        book.sessions[checkpoint_id] = session
        self._save(book)
        message = (
            f"按同一套验收条件（{session.acceptance_fingerprint[:12]}）"
            f"比较 {len(session.paths)} 条路径：通过 {len(passed)} 条，"
            f"失败/异常 {len(failed)} 条"
        )
        return ForkComparison(
            checkpoint_id=checkpoint_id,
            acceptance=list(session.acceptance),
            criteria=dict(session.criteria),
            acceptance_fingerprint=session.acceptance_fingerprint,
            same_criteria=same_criteria,
            paths=[item.model_copy(deep=True) for item in session.paths],
            passed_paths=passed,
            failed_paths=failed,
            selected_path_id=selected,
            message=message,
        )

    def _coerce_outcome(self, raw: Any) -> ForkOutcome:
        if isinstance(raw, ForkOutcome):
            return raw
        if isinstance(raw, Mapping):
            return ForkOutcome.model_validate(raw)
        if hasattr(raw, "model_dump"):
            data = raw.model_dump(mode="json")
            if isinstance(data, Mapping):
                return ForkOutcome.model_validate(data)
        raise TypeError(f"无法识别的验收结果类型：{type(raw)!r}")


class ToolchainForkAcceptanceRunner:
    """默认分叉验收器：在路径工作区上复用阶段 1 的 ``run_verify``。"""

    def __init__(self, *, context: Any | None = None, targets: list[str] | None = None) -> None:
        self.context = context
        self.targets = targets

    async def __call__(self, request: ForkAcceptanceRequest) -> ForkOutcome:
        from xsgent.agent.tools import ToolContext

        base_root = (
            Path(request.path.workspace).resolve()
            if request.path.workspace
            else Path(request.root).resolve()
        )
        base = self.context
        if isinstance(base, ToolContext):
            # 沿用调用方的沙箱模式（只读仍只读）并把工作区根切到被验收路径，
            # 避免漏带 policy 时按 confine 退化为可写策略而绕过只读限制。
            policy = replace(base.effective_policy, workspace_root=base_root)
            context = ToolContext(
                root=base_root,
                confine=base.confine,
                policy=policy,
                provider=base.provider,
                spill_dir=base.spill_dir,
            )
        else:
            context = ToolContext(root=base_root, spill_dir=None)
        result = await run_verify(
            VerifyRequest(targets=self.targets, detail="summary"),
            context,
        )
        failures: list[dict[str, Any]] = []
        for issue in result.issues:
            if isinstance(issue, TestFailureIssue):
                failures.append(
                    {
                        "test": issue.test,
                        "file": issue.file,
                        "line": issue.line,
                        "outcome": issue.outcome,
                        "message": issue.message,
                    }
                )
            elif isinstance(issue, DiagnosticIssue):
                failures.append(
                    {
                        "file": issue.file,
                        "line": issue.line,
                        "outcome": "diagnostic",
                        "message": issue.message,
                    }
                )
        passed = (
            result.execution is ExecutionState.COMPLETED
            and result.coverage is Coverage.COMPLETE
            and result.verdict is Verdict.CLEAN
            and not result.inconsistent
        )
        return ForkOutcome(
            passed=passed,
            summary=(
                f"execution={result.execution.value} coverage={result.coverage.value} "
                f"verdict={result.verdict.value}"
            ),
            failures=failures,
            verdict=result.verdict.value,
            execution=result.execution.value,
            coverage=result.coverage.value,
            checks=[check.model_dump(mode="json") for check in result.checks],
            evidence_ref=result.evidence_ref,
            details={
                "snapshot": result.snapshot,
                "acceptance_fingerprint": request.acceptance_fingerprint,
            },
        )
