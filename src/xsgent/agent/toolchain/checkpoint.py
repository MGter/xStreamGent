"""检查点与恢复（设计 0024 §6）。

检查点设在三个位置：契约确认、独立验证通过、集成失败。保存：

- 候选提交（candidate_commit / HEAD）；
- 尚未提交的必要变更（工作区 diff/patch、未跟踪文件清单；没有时明确声明无）；
- 验证环境标识（复用阶段 1 的 snapshot / 配置指纹 / 工作区身份与工具版本）；
- 已完成检查列表、失败样例（最小失败用例 / 真实输出引用）、剩余预算与待决问题。

恢复时先核对**代码**（当前 HEAD 与工作区是否一致）、**配置**（配置指纹）与**依赖**
（关键读取依赖指纹）是否变化，给出 ``recoverable`` / ``needs_rebuild`` 的明确结论；无论结论
如何，检查点里仍有效的工程证据（失败样例、已完成检查、证据引用、待决问题、剩余预算）都会
原样保留在恢复报告中，不会因为上下文压缩而丢失。
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from xsgent.agent.git_state import GitStateError, Repo, ensure_excluded, open_repo
from xsgent.agent.toolchain.baseline import (
    CONTRACT_VERSION,
    compute_snapshot,
    config_fingerprint,
    workspace_identity,
)
from xsgent.agent.toolchain.isolation import (
    CriticalFingerprint,
    compute_critical_fingerprint,
    diff_critical_fingerprints,
)
from xsgent.agent.toolchain.lease import TaskLeaseManager
from xsgent.agent.worktrees import atomic_write_json

CHECKPOINT_SCHEMA = "toolchain-checkpoint-1"
CHECKPOINT_SCHEMA_VERSION = 1
CHECKPOINTS_RELATIVE_DIR = Path(".xsgent") / "checkpoints"
MAX_PATCH_CHARS = 500_000

CheckpointPosition = Literal[
    "contract_confirmed",
    "independent_verification_passed",
    "integration_failed",
]
POSITIONS: tuple[CheckpointPosition, ...] = (
    "contract_confirmed",
    "independent_verification_passed",
    "integration_failed",
)
RestoreStatus = Literal["recoverable", "needs_rebuild"]
Clock = Callable[[], datetime]

ERR_CHECKPOINT_POSITION = "CHECKPOINT_POSITION_INVALID"
ERR_CHECKPOINT_NOT_FOUND = "CHECKPOINT_NOT_FOUND"
ERR_CHECKPOINT_LOAD_FAILED = "CHECKPOINT_LOAD_FAILED"
ERR_CHECKPOINT_NOT_GIT = "CHECKPOINT_NOT_GIT_REPO"
ERR_CHECKPOINT_STALE = "CHECKPOINT_STALE"
ERR_CHECKPOINT_INVALID = "CHECKPOINT_INVALID"

_DYNAMIC_DEPENDENCY_NOTE = (
    "关键依赖指纹只覆盖显式声明的 critical_inputs；动态依赖可能未跟踪，"
    "恢复后仍须对最终组合执行集成验证"
)
_TRACKED_ID_RE = re.compile(r"^cp-(\d+)$")


class CheckpointError(Exception):
    """检查点错误：带稳定错误码、恢复建议与结构化数据。"""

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


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


class RemainingBudget(BaseModel):
    """剩余预算（可配置项：token / 轮数 / 时间上限与附加字段）。"""

    tokens: int | None = Field(default=None, ge=0)
    turns: int | None = Field(default=None, ge=0)
    time_seconds: float | None = Field(default=None, ge=0)
    extra: dict[str, float] = Field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """导出结构化摘要。"""
        return self.model_dump(mode="json")


class CompletedCheck(BaseModel):
    """已完成检查条目：名称、是否通过、证据引用与说明。"""

    name: str
    passed: bool | None = None
    evidence_ref: str | None = None
    detail: str = ""

    @model_validator(mode="before")
    @classmethod
    def _coerce_str(cls, value: Any) -> Any:
        if isinstance(value, str):
            return {"name": value}
        return value


class CheckpointFailureSample(BaseModel):
    """检查点中保留的失败样例（最小失败用例 / 真实输出引用）。"""

    test: str | None = None
    file: str | None = None
    line: int | None = None
    outcome: str | None = None
    message: str = ""
    command: str | None = None
    evidence_ref: str | None = None
    raw_output: str = ""
    input: str | None = None
    expected: str | None = None
    actual: str | None = None


class LeaseStamp(BaseModel):
    """写入检查点时使用的租约凭据快照。"""

    task_id: str
    lease_id: str
    holder: str
    epoch: int


class Checkpoint(BaseModel):
    """一个可恢复的工程检查点。"""

    schema_name: str = CHECKPOINT_SCHEMA
    schema_version: int = CHECKPOINT_SCHEMA_VERSION
    checkpoint_id: str
    position: CheckpointPosition
    created_at: str
    task_id: str | None = None
    contract: dict[str, Any] | None = None
    candidate_commit: str
    uncommitted_patch: str = ""
    has_uncommitted_changes: bool = False
    untracked_files: list[str] = Field(default_factory=list)
    untracked_digest: str = ""
    verification_environment: dict[str, Any] = Field(default_factory=dict)
    critical_inputs: list[str] = Field(default_factory=list)
    critical_fingerprint: dict[str, Any] = Field(default_factory=dict)
    completed_checks: list[CompletedCheck] = Field(default_factory=list)
    failure_samples: list[CheckpointFailureSample] = Field(default_factory=list)
    remaining_budget: RemainingBudget = Field(default_factory=RemainingBudget)
    open_questions: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    lease: LeaseStamp | None = None
    notes: list[str] = Field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        """精简摘要（列出检查点时使用）。"""
        return {
            "checkpoint_id": self.checkpoint_id,
            "position": self.position,
            "created_at": self.created_at,
            "task_id": self.task_id,
            "candidate_commit": self.candidate_commit,
            "has_uncommitted_changes": self.has_uncommitted_changes,
            "completed_checks": [check.name for check in self.completed_checks],
            "failure_count": len(self.failure_samples),
            "open_questions": list(self.open_questions),
            "evidence_refs": list(self.evidence_refs),
        }

    def preserved_evidence(self) -> dict[str, Any]:
        """恢复时必须保留的工程证据，不因上下文压缩丢失。"""
        refs = list(self.evidence_refs)
        for sample in self.failure_samples:
            if sample.evidence_ref and sample.evidence_ref not in refs:
                refs.append(sample.evidence_ref)
        for check in self.completed_checks:
            if check.evidence_ref and check.evidence_ref not in refs:
                refs.append(check.evidence_ref)
        return {
            "completed_checks": [check.model_dump(mode="json") for check in self.completed_checks],
            "failure_samples": [sample.model_dump(mode="json") for sample in self.failure_samples],
            "evidence_refs": refs,
            "open_questions": list(self.open_questions),
            "remaining_budget": self.remaining_budget.to_dict(),
        }


def _normalize_patch(patch: str) -> str:
    return patch.replace("\r\n", "\n")


def _untracked_digest(root: Path, files: Sequence[str]) -> str:
    """未跟踪文件的内容摘要，用于判断工作区是否变化。"""
    root_resolved = root.resolve()
    digest = hashlib.sha256()
    for rel in sorted(set(files)):
        path = root_resolved / rel
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(hashlib.sha256(path.read_bytes()).hexdigest().encode("ascii"))
        except OSError:
            digest.update(b"<missing>")
        digest.update(b"\n")
    return digest.hexdigest()


def _capture_git_state(root: Path) -> tuple[str | None, str, list[str], Repo | None]:
    """读取当前 HEAD、工作区 diff 与未跟踪文件；非 git 目录返回空状态。"""
    repo = open_repo(root, allow_shadow=False)
    if repo is None:
        return None, "", [], None
    try:
        head = repo.run("rev-parse", "--verify", "HEAD").strip()
    except GitStateError:
        head = None
    try:
        patch = repo.run("diff", "HEAD", "--")
    except GitStateError:
        patch = ""
    try:
        untracked_out = repo.run("ls-files", "--others", "--exclude-standard")
    except GitStateError:
        untracked_out = ""
    untracked = sorted(
        {line.strip().replace("\\", "/") for line in untracked_out.splitlines() if line.strip()}
    )
    return head, _normalize_patch(patch), untracked, repo


class CheckpointStore:
    """检查点持久化：JSON 原子写，目录默认 ``.xsgent/checkpoints``。"""

    def __init__(self, root: Path, *, directory: Path | None = None) -> None:
        self.root = root.resolve()
        self.directory = directory or (self.root / CHECKPOINTS_RELATIVE_DIR)

    def path_for(self, checkpoint_id: str) -> Path:
        return self.directory / f"{checkpoint_id}.json"

    def _next_id(self) -> str:
        max_index = 0
        if self.directory.is_dir():
            for item in self.directory.glob("cp-*.json"):
                match = _TRACKED_ID_RE.match(item.stem)
                if match:
                    max_index = max(max_index, int(match.group(1)))
        return f"cp-{max_index + 1:04d}"

    def save(self, checkpoint: Checkpoint) -> Path:
        """原子写入检查点 JSON；同时确保 ``.xsgent/`` 被 git 排除。"""
        repo = open_repo(self.root, allow_shadow=False)
        if repo is not None:
            ensure_excluded(repo, "/.xsgent/")
        path = self.path_for(checkpoint.checkpoint_id)
        atomic_write_json(path, checkpoint.model_dump(mode="json"))
        return path

    def load(self, checkpoint_id: str) -> Checkpoint:
        path = self.path_for(checkpoint_id)
        if not path.is_file():
            raise CheckpointError(
                ERR_CHECKPOINT_NOT_FOUND,
                f"检查点不存在：{checkpoint_id}",
                next_action="用 checkpoint_list 查看可用检查点",
            )
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CheckpointError(
                ERR_CHECKPOINT_LOAD_FAILED,
                f"检查点文件损坏或无法读取：{path}",
                next_action="检查检查点文件或重新创建",
            ) from exc
        if not isinstance(raw, dict):
            raise CheckpointError(
                ERR_CHECKPOINT_LOAD_FAILED,
                f"检查点文件格式不合法：{path}",
                next_action="检查检查点文件或重新创建",
            )
        if (
            raw.get("schema_name") != CHECKPOINT_SCHEMA
            or raw.get("schema_version") != CHECKPOINT_SCHEMA_VERSION
        ):
            raise CheckpointError(
                ERR_CHECKPOINT_LOAD_FAILED,
                "检查点协议版本不兼容",
                next_action="升级或重新创建检查点",
            )
        try:
            return Checkpoint.model_validate(raw)
        except Exception as exc:
            raise CheckpointError(
                ERR_CHECKPOINT_LOAD_FAILED,
                f"检查点内容无法解析：{exc}",
                next_action="检查检查点文件或重新创建",
            ) from exc

    def list(self) -> list[Checkpoint]:
        """按编号排序列出所有可读取的检查点。"""
        if not self.directory.is_dir():
            return []
        items: list[Checkpoint] = []
        for path in sorted(self.directory.glob("cp-*.json")):
            try:
                items.append(self.load(path.stem))
            except CheckpointError:
                continue
        return items


class CheckpointManager:
    """检查点创建、恢复核对与持久化入口。"""

    def __init__(
        self,
        root: Path,
        *,
        store: CheckpointStore | None = None,
        clock: Clock | None = None,
        lease_manager: TaskLeaseManager | None = None,
    ) -> None:
        self.root = root.resolve()
        self.store = store or CheckpointStore(self.root)
        self.clock: Clock = clock or _utc_now
        self.lease_manager = lease_manager or TaskLeaseManager(self.root, clock=self.clock)

    def _environment(
        self,
        *,
        adapters: Sequence[str],
        tool_versions: Mapping[str, str] | None,
    ) -> dict[str, Any]:
        adapter_list = sorted(dict.fromkeys(str(item) for item in adapters))
        return {
            "contract": CONTRACT_VERSION,
            "workspace": workspace_identity(self.root),
            "snapshot": compute_snapshot(self.root),
            "config_fingerprint": config_fingerprint(self.root, adapter_list),
            "adapters": adapter_list,
            "tool_versions": dict(sorted(tool_versions.items())) if tool_versions else {},
        }

    def create(
        self,
        position: CheckpointPosition,
        *,
        task_id: str | None = None,
        contract: Mapping[str, Any] | None = None,
        candidate_commit: str | None = None,
        completed_checks: Sequence[CompletedCheck | str | Mapping[str, Any]] = (),
        failure_samples: Sequence[CheckpointFailureSample | Mapping[str, Any]] = (),
        remaining_budget: RemainingBudget | Mapping[str, Any] | None = None,
        open_questions: Sequence[str] = (),
        critical_inputs: Sequence[str] = (),
        adapters: Sequence[str] = (),
        tool_versions: Mapping[str, str] | None = None,
        evidence_refs: Sequence[str] = (),
        notes: Sequence[str] = (),
        lease: LeaseStamp | Mapping[str, Any] | None = None,
        checkpoint_id: str | None = None,
        now: datetime | None = None,
    ) -> Checkpoint:
        """在指定位置创建检查点并原子持久化。

        给出了租约凭据时先校验代次；失效实例（旧代次 / 已过期）的新写入会被拒收。
        """
        if position not in POSITIONS:
            raise CheckpointError(
                ERR_CHECKPOINT_POSITION,
                f"不支持的检查点位置：{position!r}",
                next_action=f"使用以下之一：{'、'.join(POSITIONS)}",
            )
        normalized_lease: LeaseStamp | None = None
        if lease is not None:
            stamp = lease if isinstance(lease, LeaseStamp) else LeaseStamp.model_validate(lease)
            self.lease_manager.validate(
                stamp.task_id, stamp.lease_id, stamp.holder, stamp.epoch, now=now
            )
            normalized_lease = stamp
        head, patch, untracked, repo = _capture_git_state(self.root)
        if candidate_commit:
            resolved = self._resolve_commit(repo, candidate_commit)
            candidate = resolved or candidate_commit
        else:
            candidate = head or "WORKTREE"
        has_uncommitted = bool(patch.strip()) or bool(untracked)
        env = self._environment(adapters=adapters, tool_versions=tool_versions)
        crit_inputs = list(dict.fromkeys(str(item) for item in critical_inputs))
        if crit_inputs:
            crit_fp = compute_critical_fingerprint(self.root, crit_inputs).to_dict()
        else:
            crit_fp = CriticalFingerprint().to_dict()
        sample_models: list[CheckpointFailureSample] = []
        for item in failure_samples:
            if isinstance(item, CheckpointFailureSample):
                sample_models.append(item)
            else:
                sample_models.append(CheckpointFailureSample.model_validate(item))
        refs = list(dict.fromkeys(str(item) for item in evidence_refs if str(item)))
        for sample in sample_models:
            if sample.evidence_ref and sample.evidence_ref not in refs:
                refs.append(sample.evidence_ref)
        check_models: list[CompletedCheck] = []
        for item in completed_checks:
            if isinstance(item, CompletedCheck):
                check_models.append(item)
            elif isinstance(item, str):
                check_models.append(CompletedCheck(name=item))
            else:
                check_models.append(CompletedCheck.model_validate(item))
        budget = (
            RemainingBudget()
            if remaining_budget is None
            else (
                remaining_budget
                if isinstance(remaining_budget, RemainingBudget)
                else RemainingBudget.model_validate(remaining_budget)
            )
        )
        note_list = list(notes)
        if has_uncommitted:
            note_list.append(
                "检查点包含尚未提交的工作区变更（见 uncommitted_patch / untracked_files）"
            )
        else:
            note_list.append("检查点时工作区干净：无尚未提交的必要变更")
        note_list.append(_DYNAMIC_DEPENDENCY_NOTE)
        created = (now or self.clock()).astimezone(UTC)
        checkpoint = Checkpoint(
            checkpoint_id=checkpoint_id or self.store._next_id(),
            position=position,
            created_at=_iso(created),
            task_id=task_id or (normalized_lease.task_id if normalized_lease else None),
            contract=dict(contract) if contract is not None else None,
            candidate_commit=candidate,
            uncommitted_patch=patch[:MAX_PATCH_CHARS],
            has_uncommitted_changes=has_uncommitted,
            untracked_files=untracked,
            untracked_digest=_untracked_digest(self.root, untracked),
            verification_environment=env,
            critical_inputs=crit_inputs,
            critical_fingerprint=crit_fp,
            completed_checks=check_models,
            failure_samples=sample_models,
            remaining_budget=budget,
            open_questions=[str(item) for item in open_questions],
            evidence_refs=refs,
            lease=normalized_lease,
            notes=note_list,
        )
        self.store.save(checkpoint)
        return checkpoint

    def _resolve_commit(self, repo: Repo | None, ref: str) -> str | None:
        if repo is None:
            return None
        try:
            return repo.run("rev-parse", "--verify", f"{ref}^{{commit}}").strip()
        except GitStateError:
            return None

    def list(self) -> list[dict[str, Any]]:
        """列出全部检查点摘要。"""
        return [item.summary() for item in self.store.list()]

    def restore(
        self,
        checkpoint_id: str,
        *,
        require_recoverable: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """恢复前核对代码、配置与依赖是否变化，给出可恢复 / 需重建结论并保留证据。"""
        del now
        checkpoint = self.store.load(checkpoint_id)
        head, patch, untracked, repo = _capture_git_state(self.root)
        reasons: list[str] = []

        # 1) 代码核对：HEAD / 工作区未提交变更 / 未跟踪文件
        code_changed = False
        if repo is not None:
            current_head = head or ""
            if current_head != checkpoint.candidate_commit:
                code_changed = True
                reasons.append(
                    f"代码已变化：当前 HEAD {current_head[:12] or '<none>'} 与检查点候选 "
                    f"{checkpoint.candidate_commit[:12]} 不一致"
                )
            if _normalize_patch(patch) != _normalize_patch(checkpoint.uncommitted_patch):
                code_changed = True
                reasons.append("代码已变化：当前工作区 diff 与检查点保存的未提交变更不一致")
            if sorted(untracked) != sorted(checkpoint.untracked_files):
                code_changed = True
                reasons.append("代码已变化：当前未跟踪文件与检查点记录不一致")
            elif _untracked_digest(self.root, untracked) != checkpoint.untracked_digest:
                code_changed = True
                reasons.append("代码已变化：未跟踪文件内容与检查点记录不一致")
        else:
            current_snapshot = compute_snapshot(self.root)
            if current_snapshot != checkpoint.verification_environment.get("snapshot"):
                code_changed = True
                reasons.append("代码已变化：当前内容快照与检查点不一致")

        # 2) 配置核对
        stored_env = checkpoint.verification_environment
        adapters = [str(item) for item in stored_env.get("adapters", []) or []]
        current_config = config_fingerprint(self.root, adapters)
        config_changed = current_config != stored_env.get("config_fingerprint")
        if config_changed:
            reasons.append("配置已变化：配置指纹与检查点时不一致")

        # 3) 关键依赖核对
        dependency_changed = False
        changed_dependency_files: list[str] = []
        if checkpoint.critical_inputs:
            previous = CriticalFingerprint.from_dict(checkpoint.critical_fingerprint)
            current = compute_critical_fingerprint(self.root, checkpoint.critical_inputs)
            diff = diff_critical_fingerprints(previous, current)
            if not diff.unchanged:
                dependency_changed = True
                changed_dependency_files = list(diff.changed_files or diff.changed_inputs)
                reasons.append(
                    "关键依赖已变化："
                    + "、".join(changed_dependency_files)
                    + "；需重新验证受影响检查"
                )

        needs_rebuild = code_changed or config_changed or dependency_changed
        status: RestoreStatus = "needs_rebuild" if needs_rebuild else "recoverable"
        if require_recoverable and status != "recoverable":
            raise CheckpointError(
                ERR_CHECKPOINT_STALE,
                "检查点与当前现场不一致，需重建：" + "；".join(reasons),
                next_action="基于当前代码/配置/依赖重新建立候选并验证，或从检查点恢复对应提交",
                data={
                    "checkpoint_id": checkpoint.checkpoint_id,
                    "status": status,
                    "reasons": reasons,
                },
            )
        evidence = checkpoint.preserved_evidence()
        return {
            "ok": True,
            "checkpoint_id": checkpoint.checkpoint_id,
            "position": checkpoint.position,
            "status": status,
            "recoverable": status == "recoverable",
            "needs_rebuild": status != "recoverable",
            "reasons": reasons,
            "checks": {
                "code": {
                    "unchanged": not code_changed,
                    "checkpoint_candidate_commit": checkpoint.candidate_commit,
                    "current_head": (head or checkpoint.candidate_commit)
                    if repo is not None
                    else None,
                    "has_uncommitted_changes": checkpoint.has_uncommitted_changes,
                },
                "config": {
                    "unchanged": not config_changed,
                    "checkpoint_fingerprint": stored_env.get("config_fingerprint"),
                    "current_fingerprint": current_config,
                },
                "dependencies": {
                    "unchanged": not dependency_changed,
                    "tracked_inputs": list(checkpoint.critical_inputs),
                    "changed_files": changed_dependency_files,
                },
            },
            "checkpoint": checkpoint.model_dump(mode="json"),
            "evidence": evidence,
            "notes": [*checkpoint.notes, _DYNAMIC_DEPENDENCY_NOTE],
            "next_action": (
                "检查点仍可恢复：继续未完成的检查或提交"
                if status == "recoverable"
                else "检查点已不匹配当前现场：保留证据，基于当前现场重新建立候选并验证"
            ),
        }


def checkpoint_context_text(report: Mapping[str, Any]) -> str:
    """把恢复报告中的证据压成给模型的一段紧凑文本（不丢失败样例与引用）。"""
    evidence = report.get("evidence") or {}
    lines = [
        f"检查点 {report.get('checkpoint_id')}（{report.get('position')}）：{report.get('status')}",
    ]
    samples = evidence.get("failure_samples") or []
    for sample in samples:
        if isinstance(sample, Mapping):
            case = sample.get("test") or sample.get("file") or "未知用例"
            message = sample.get("message") or ""
            ref = sample.get("evidence_ref") or ""
            lines.append(f"- 失败样例：{case} {message} {ref}".rstrip())
    refs = evidence.get("evidence_refs") or []
    if refs:
        lines.append("证据引用：" + "、".join(str(item) for item in refs))
    questions = evidence.get("open_questions") or []
    if questions:
        lines.append("待决问题：" + "；".join(str(item) for item in questions))
    return "\n".join(lines)
