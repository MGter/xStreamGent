"""隔离写入与过期依赖检查（设计 0024 §4.3）。

候选提交时比较三份信息：

- **起点**：``base_commit`` 与契约版本；检查起点提交是否存在、是否为候选祖先，以及是否与
  当前目标基线一致；
- **关键读取依赖指纹**：对契约 ``critical_inputs`` 列出的文件/目录计算内容指纹（第一版只
  跟踪显式声明项），变化时指出具体变化文件并标记受影响任务需重跑受影响检查；
- **实际写入范围**：用 git diff 核对候选相对起点的实际改动（含新增、删除与未跟踪文件），
  超出 ``write_scope`` 的文件单独列出。

读集可能漏掉动态依赖：即使指纹未变，仍须对最终组合执行集成验证（报告里始终保留该提醒）。
"""

from __future__ import annotations

import fnmatch
import hashlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from xsgent.agent.git_state import GitStateError, Repo, open_repo
from xsgent.agent.toolchain.task_contract import TaskContract

WORKTREE_REF = "WORKTREE"
_MISSING_DIGEST = "<missing>"
_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".xsgent",
        "dist",
        "build",
        "target",
    }
)

ERR_BASE_INVALID = "CANDIDATE_BASE_INVALID"
ERR_CANDIDATE_INVALID = "CANDIDATE_REF_INVALID"
ERR_NOT_GIT = "CANDIDATE_NOT_GIT_REPO"


class IsolationError(Exception):
    """候选隔离检查错误：带稳定错误码与恢复建议。"""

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


def _normalize_rel(raw: str) -> str:
    """规范化工作区内相对路径为 POSIX 形式。"""
    text = raw.strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text:
        return "."
    path = PurePosixPath(text)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError(f"路径必须是工作区内相对路径：{raw!r}")
    return path.as_posix()


def _sha256_file(path: Path) -> str:
    """流式计算文件内容 SHA-256。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class CriticalFingerprint:
    """关键读取依赖的内容指纹快照。

    - ``entries``：每个显式声明的输入路径 → 内容摘要（文件摘要、目录聚合摘要或 ``<missing>``）；
    - ``files``：所有被跟踪的具体文件（相对工作区路径）→ 内容摘要，用于指出具体变化文件；
    - ``missing_inputs``：声明了但当前不存在的输入路径。
    """

    entries: dict[str, str] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)
    missing_inputs: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """导出原子持久化用字典。"""
        return {
            "entries": dict(sorted(self.entries.items())),
            "files": dict(sorted(self.files.items())),
            "missing_inputs": sorted(self.missing_inputs),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CriticalFingerprint:
        """从持久化字典恢复指纹。"""
        raw_entries = data.get("entries")
        raw_files = data.get("files")
        raw_missing = data.get("missing_inputs")
        entries = (
            {str(k): str(v) for k, v in raw_entries.items()}
            if isinstance(raw_entries, Mapping)
            else {}
        )
        files = (
            {str(k): str(v) for k, v in raw_files.items()} if isinstance(raw_files, Mapping) else {}
        )
        missing = sorted(str(item) for item in raw_missing) if isinstance(raw_missing, list) else []
        return cls(entries=entries, files=files, missing_inputs=missing)


def ensure_fingerprint(
    value: CriticalFingerprint | Mapping[str, Any] | None,
) -> CriticalFingerprint:
    """把持久化字典/对象统一成 :class:`CriticalFingerprint`。"""
    if value is None:
        return CriticalFingerprint()
    if isinstance(value, CriticalFingerprint):
        return value
    return CriticalFingerprint.from_dict(value)


def compute_critical_fingerprint(
    root: Path,
    critical_inputs: Sequence[str],
) -> CriticalFingerprint:
    """对声明的关键读取依赖（文件或目录）计算内容指纹。"""
    root_resolved = root.resolve()
    entries: dict[str, str] = {}
    files: dict[str, str] = {}
    missing: list[str] = []
    for raw in critical_inputs:
        rel = _normalize_rel(raw)
        target = root_resolved if rel == "." else (root_resolved / rel)
        try:
            rel_check = target.resolve().relative_to(root_resolved).as_posix()
        except (OSError, ValueError) as exc:
            raise ValueError(f"关键读取依赖越出工作区：{raw!r}") from exc
        if target.is_file():
            digest = _sha256_file(target)
            entries[rel] = digest
            files[rel_check] = digest
            continue
        if target.is_dir():
            dir_files: dict[str, str] = {}
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
                for filename in sorted(filenames):
                    path = Path(dirpath) / filename
                    try:
                        file_rel = path.resolve().relative_to(root_resolved).as_posix()
                        dir_files[file_rel] = _sha256_file(path)
                    except (OSError, ValueError):
                        continue
            lines = [f"{name}\0{digest}\n" for name, digest in sorted(dir_files.items())]
            aggregate = hashlib.sha256("".join(lines).encode("utf-8")).hexdigest()
            entries[rel] = f"dir:{aggregate}"
            files.update(dir_files)
            continue
        entries[rel] = _MISSING_DIGEST
        missing.append(rel)
    return CriticalFingerprint(
        entries=dict(sorted(entries.items())),
        files=dict(sorted(files.items())),
        missing_inputs=sorted(missing),
    )


def fingerprint_contracts(
    root: Path,
    contracts: Sequence[TaskContract],
) -> CriticalFingerprint:
    """按多个任务契约声明的全部关键读取依赖计算联合指纹。"""
    inputs: list[str] = []
    seen: set[str] = set()
    for contract in contracts:
        for item in contract.critical_inputs:
            if item not in seen:
                seen.add(item)
                inputs.append(item)
    return compute_critical_fingerprint(root, inputs)


@dataclass
class FingerprintDiff:
    """两份关键读取依赖指纹的差异。"""

    changed_files: list[str] = field(default_factory=list)
    added_files: list[str] = field(default_factory=list)
    removed_files: list[str] = field(default_factory=list)
    changed_inputs: list[str] = field(default_factory=list)

    @property
    def unchanged(self) -> bool:
        """没有任何跟踪文件或输入变化。"""
        return not (self.changed_files or self.changed_inputs)


def diff_critical_fingerprints(
    previous: CriticalFingerprint,
    current: CriticalFingerprint,
) -> FingerprintDiff:
    """对比两份指纹，列出具体变化文件、新增与删除文件以及变化的输入路径。"""
    all_files = sorted(set(previous.files) | set(current.files))
    changed: list[str] = []
    added: list[str] = []
    removed: list[str] = []
    for name in all_files:
        before = previous.files.get(name)
        after = current.files.get(name)
        if before == after:
            continue
        changed.append(name)
        if before is None:
            added.append(name)
        elif after is None:
            removed.append(name)
    all_inputs = sorted(set(previous.entries) | set(current.entries))
    changed_inputs = [
        name for name in all_inputs if previous.entries.get(name) != current.entries.get(name)
    ]
    return FingerprintDiff(
        changed_files=changed,
        added_files=added,
        removed_files=removed,
        changed_inputs=changed_inputs,
    )


def _input_covers(task_input: str, changed_path: str) -> bool:
    """判断变化路径是否落在某个声明的关键读取依赖（文件或目录）下。"""
    if task_input == ".":
        return True
    return changed_path == task_input or changed_path.startswith(task_input.rstrip("/") + "/")


@dataclass
class DependencyImpact:
    """关键读取依赖变化对下游任务的影响。"""

    changed_files: list[str] = field(default_factory=list)
    changed_inputs: list[str] = field(default_factory=list)
    affected_tasks: dict[str, list[str]] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    downstream_hints: list[str] = field(default_factory=list)

    @property
    def unchanged(self) -> bool:
        """是否没有发现变化。"""
        return not (self.changed_files or self.changed_inputs)

    @property
    def requires_rerun(self) -> list[str]:
        """需要重跑受影响检查的任务 id 列表。"""
        return sorted(self.affected_tasks)

    def to_dict(self) -> dict[str, Any]:
        """导出结构化摘要。"""
        return {
            "unchanged": self.unchanged,
            "changed_files": list(self.changed_files),
            "changed_inputs": list(self.changed_inputs),
            "affected_tasks": {k: list(v) for k, v in self.affected_tasks.items()},
            "requires_rerun": self.requires_rerun,
            "notes": list(self.notes),
            "downstream_hints": list(self.downstream_hints),
        }


_DYNAMIC_DEPENDENCY_NOTE = (
    "关键读取依赖第一版只跟踪契约显式声明项，可能漏掉动态依赖；"
    "即使指纹未变，也必须对最终组合执行集成验证"
)


def analyze_dependency_changes(
    root: Path,
    contracts: Sequence[TaskContract],
    previous: CriticalFingerprint | Mapping[str, Any],
    *,
    critical_inputs: Sequence[str] | None = None,
) -> DependencyImpact:
    """比较候选期间关键读取依赖是否变化，并指出受影响任务与具体变化文件。

    未显式给出 ``critical_inputs`` 时沿用 ``previous.entries`` 的跟踪集合，避免把新增声明
    误判为文件变化。
    """
    previous_fp = ensure_fingerprint(previous)
    if critical_inputs is not None:
        tracked = list(critical_inputs)
    elif previous_fp.entries:
        tracked = list(previous_fp.entries)
    else:
        tracked = []
        seen: set[str] = set()
        for contract in contracts:
            for item in contract.critical_inputs:
                if item not in seen:
                    seen.add(item)
                    tracked.append(item)
    current = compute_critical_fingerprint(root, tracked)
    diff = diff_critical_fingerprints(previous_fp, current)
    affected: dict[str, list[str]] = {}
    for contract in contracts:
        relevant: set[str] = set()
        for changed in diff.changed_files:
            if any(_input_covers(item, changed) for item in contract.critical_inputs):
                relevant.add(changed)
        for changed_input in diff.changed_inputs:
            for item in contract.critical_inputs:
                norm_item = _normalize_rel(item)
                if changed_input == norm_item:
                    # 目录/文件输入本身状态变化，但没有具体文件变化时也需标出该输入
                    if not any(_input_covers(norm_item, path) for path in relevant):
                        relevant.add(changed_input)
                elif _input_covers(norm_item, changed_input):
                    relevant.add(changed_input)
        if relevant:
            affected[contract.task_id] = sorted(relevant)
    notes: list[str] = []
    hints: list[str] = []
    if not diff.unchanged:
        notes.append(
            "关键读取依赖已变化："
            + "、".join(diff.changed_files or diff.changed_inputs)
            + "；受影响任务需重跑受影响检查"
        )
        for task_id in sorted(affected):
            files = "、".join(affected[task_id])
            hints.append(
                f"任务 {task_id} 的关键读取依赖发生变化（{files}），请重跑受影响检查并重新提交候选"
            )
    notes.append(_DYNAMIC_DEPENDENCY_NOTE)
    return DependencyImpact(
        changed_files=list(diff.changed_files),
        changed_inputs=list(diff.changed_inputs),
        affected_tasks={k: affected[k] for k in sorted(affected)},
        notes=notes,
        downstream_hints=hints,
    )


def path_in_scope(path: str, write_scope: Sequence[str]) -> bool:
    """判断路径是否落在授权写入范围内；空范围视为未授权任何写入。"""
    if not write_scope:
        return False
    try:
        norm = _normalize_rel(path)
    except ValueError:
        return False
    for raw in write_scope:
        try:
            scope = _normalize_rel(raw)
        except ValueError:
            continue
        if scope == ".":
            return True
        if norm == scope or norm.startswith(scope.rstrip("/") + "/"):
            return True
        if any(ch in scope for ch in "*?[") and fnmatch.fnmatchcase(norm, scope):
            return True
    return False


def _repo(root: Path) -> Repo:
    """打开真实 git 仓库；不是仓库时抛出结构化错误。"""
    repo = open_repo(root, allow_shadow=False)
    if repo is None:
        raise IsolationError(
            ERR_NOT_GIT,
            f"目录不是 git 仓库：{root}",
            next_action="在 git 仓库中执行候选隔离检查",
        )
    return repo


def _resolve_commit(repo: Repo, ref: str, *, code: str, label: str) -> str:
    """解析 git 提交引用为完整哈希，失败时抛结构化错误。"""
    try:
        resolved = repo.run("rev-parse", "--verify", f"{ref}^{{commit}}").strip()
    except GitStateError as exc:
        raise IsolationError(
            code,
            f"无法解析{label}：{ref}",
            next_action="检查提交或引用是否存在后重试",
            data={"ref": ref},
        ) from exc
    return resolved


@dataclass
class ActualChanges:
    """候选相对起点的实际改动文件（含新增、删除与未跟踪）。"""

    changed_files: list[str] = field(default_factory=list)
    untracked_files: list[str] = field(default_factory=list)


def inspect_actual_changes(
    root: Path,
    base_commit: str,
    candidate_ref: str = "HEAD",
) -> ActualChanges:
    """用 git diff 获取候选实际改动；``candidate_ref=WORKTREE`` 时包含未跟踪新文件。"""
    repo = _repo(root)
    resolved_base = _resolve_commit(repo, base_commit, code=ERR_BASE_INVALID, label="起点提交")
    working_tree = candidate_ref == WORKTREE_REF
    if working_tree:
        try:
            diff_out = repo.run("diff", "--name-only", "--no-renames", resolved_base, "--")
            untracked_out = repo.run("ls-files", "--others", "--exclude-standard")
        except GitStateError as exc:
            raise IsolationError(
                ERR_CANDIDATE_INVALID,
                f"读取工作区改动失败：{exc}",
                next_action="确认 git 仓库状态后重试",
            ) from exc
        files = {line.strip().replace("\\", "/") for line in diff_out.splitlines() if line.strip()}
        untracked = sorted(
            line.strip().replace("\\", "/") for line in untracked_out.splitlines() if line.strip()
        )
        files.update(untracked)
        return ActualChanges(changed_files=sorted(files), untracked_files=untracked)
    resolved_candidate = _resolve_commit(
        repo, candidate_ref, code=ERR_CANDIDATE_INVALID, label="候选提交"
    )
    try:
        diff_out = repo.run(
            "diff", "--name-only", "--no-renames", resolved_base, resolved_candidate, "--"
        )
    except GitStateError as exc:
        raise IsolationError(
            ERR_CANDIDATE_INVALID,
            f"读取候选改动失败：{exc}",
            next_action="确认候选提交与起点在同一仓库历史中",
        ) from exc
    files = sorted(
        {line.strip().replace("\\", "/") for line in diff_out.splitlines() if line.strip()}
    )
    return ActualChanges(changed_files=files)


@dataclass
class WriteScopeCheck:
    """实际写入范围核对结果。"""

    base_commit: str
    candidate_ref: str
    write_scope: list[str]
    changed_files: list[str] = field(default_factory=list)
    in_scope_files: list[str] = field(default_factory=list)
    out_of_scope_files: list[str] = field(default_factory=list)
    untracked_files: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """没有超出授权范围的改动。"""
        return not self.out_of_scope_files

    def to_dict(self) -> dict[str, Any]:
        """导出结构化摘要。"""
        return {
            "ok": self.ok,
            "base_commit": self.base_commit,
            "candidate_ref": self.candidate_ref,
            "write_scope": list(self.write_scope),
            "changed_files": list(self.changed_files),
            "in_scope_files": list(self.in_scope_files),
            "out_of_scope_files": list(self.out_of_scope_files),
            "untracked_files": list(self.untracked_files),
        }


def check_write_scope(
    root: Path,
    base_commit: str,
    candidate_ref: str,
    write_scope: Sequence[str],
) -> WriteScopeCheck:
    """核对候选实际改动（含新增文件）是否都落在授权写入范围内。"""
    changes = inspect_actual_changes(root, base_commit, candidate_ref)
    scopes = list(write_scope)
    in_scope = [path for path in changes.changed_files if path_in_scope(path, scopes)]
    out_of_scope = [path for path in changes.changed_files if not path_in_scope(path, scopes)]
    return WriteScopeCheck(
        base_commit=base_commit,
        candidate_ref=candidate_ref,
        write_scope=scopes,
        changed_files=changes.changed_files,
        in_scope_files=in_scope,
        out_of_scope_files=out_of_scope,
        untracked_files=changes.untracked_files,
    )


@dataclass
class StartCheck:
    """候选起点核对结果：base_commit 是否为候选祖先、是否与目标基线一致。"""

    declared_base: str
    resolved_base: str | None = None
    candidate_ref: str = "HEAD"
    resolved_candidate: str | None = None
    merge_base: str | None = None
    base_is_ancestor: bool = False
    expected_base: str | None = None
    resolved_expected_base: str | None = None
    matches_expected: bool | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def stale(self) -> bool:
        """起点不是候选祖先，或与期望目标基线不一致。"""
        if not self.base_is_ancestor:
            return True
        return self.matches_expected is False

    def to_dict(self) -> dict[str, Any]:
        """导出结构化摘要。"""
        return {
            "stale": self.stale,
            "declared_base": self.declared_base,
            "resolved_base": self.resolved_base,
            "candidate_ref": self.candidate_ref,
            "resolved_candidate": self.resolved_candidate,
            "merge_base": self.merge_base,
            "base_is_ancestor": self.base_is_ancestor,
            "expected_base": self.expected_base,
            "resolved_expected_base": self.resolved_expected_base,
            "matches_expected": self.matches_expected,
            "notes": list(self.notes),
        }


def check_candidate_start(
    root: Path,
    declared_base: str,
    candidate_ref: str = "HEAD",
    *,
    expected_base: str | None = None,
) -> StartCheck:
    """核对候选起点：base_commit 的解析结果、祖先关系与目标基线一致性。"""
    repo = _repo(root)
    resolved_base = _resolve_commit(repo, declared_base, code=ERR_BASE_INVALID, label="起点提交")
    ref_for_candidate = "HEAD" if candidate_ref == WORKTREE_REF else candidate_ref
    resolved_candidate = _resolve_commit(
        repo, ref_for_candidate, code=ERR_CANDIDATE_INVALID, label="候选提交"
    )
    try:
        merge_base = repo.run("merge-base", resolved_base, resolved_candidate).strip()
    except GitStateError:
        merge_base = ""
    is_ancestor = merge_base == resolved_base
    notes: list[str] = []
    if not is_ancestor:
        notes.append(
            f"起点 {resolved_base[:12]} 不是候选 {resolved_candidate[:12]} 的祖先；"
            "候选可能基于其他提交，需重新建立候选"
        )
    resolved_expected: str | None = None
    matches_expected: bool | None = None
    if expected_base is not None:
        resolved_expected = _resolve_commit(
            repo, expected_base, code=ERR_BASE_INVALID, label="期望目标基线"
        )
        matches_expected = resolved_base == resolved_expected
        if not matches_expected:
            notes.append(
                f"契约起点 {resolved_base[:12]} 与目标基线 {resolved_expected[:12]} 不一致，"
                "候选已过期"
            )
    return StartCheck(
        declared_base=declared_base,
        resolved_base=resolved_base,
        candidate_ref=candidate_ref,
        resolved_candidate=resolved_candidate,
        merge_base=merge_base or None,
        base_is_ancestor=is_ancestor,
        expected_base=expected_base,
        resolved_expected_base=resolved_expected,
        matches_expected=matches_expected,
        notes=notes,
    )


@dataclass
class CandidateSubmissionReport:
    """一次候选提交的三份对照检查报告。"""

    task_id: str
    contract_version: str
    base_commit: str
    candidate_ref: str
    candidate_commit: str
    start: StartCheck
    write_scope: WriteScopeCheck
    critical_fingerprint: CriticalFingerprint
    dependency_impact: DependencyImpact
    integration_verification_required: bool = True
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """起点有效、未超出写入范围，且没有需要重跑的下游影响。"""
        return not self.start.stale and self.write_scope.ok and self.dependency_impact.unchanged

    @property
    def affected_tasks(self) -> dict[str, list[str]]:
        """受关键读取依赖变化影响的任务。"""
        return dict(self.dependency_impact.affected_tasks)

    @property
    def requires_rerun(self) -> list[str]:
        """需要重跑受影响检查的任务 id 列表。"""
        return self.dependency_impact.requires_rerun

    def to_dict(self) -> dict[str, Any]:
        """导出结构化报告，供工具输出与持久化。"""
        return {
            "ok": self.ok,
            "task_id": self.task_id,
            "contract": self.contract_version,
            "base_commit": self.base_commit,
            "candidate_ref": self.candidate_ref,
            "candidate_commit": self.candidate_commit,
            "start": self.start.to_dict(),
            "write_scope": self.write_scope.to_dict(),
            "out_of_scope_files": list(self.write_scope.out_of_scope_files),
            "critical_fingerprint": self.critical_fingerprint.to_dict(),
            "dependency_impact": self.dependency_impact.to_dict(),
            "affected_tasks": {k: list(v) for k, v in self.affected_tasks.items()},
            "requires_rerun": list(self.requires_rerun),
            "integration_verification_required": self.integration_verification_required,
            "notes": list(self.notes),
        }


def check_candidate_submission(
    root: Path,
    contract: TaskContract,
    candidate_ref: str = "HEAD",
    *,
    expected_base: str | None = None,
    previous_fingerprint: CriticalFingerprint | Mapping[str, Any] | None = None,
    related_contracts: Sequence[TaskContract] = (),
) -> CandidateSubmissionReport:
    """候选提交检查：起点 + 关键读取依赖指纹 + 实际写入范围。

    ``previous_fingerprint`` 是候选开始时的指纹快照；给出时对比当前工作区内容，找出具体
    变化文件并标记受影响任务需重跑检查。未给出时仅输出当前指纹供后续比较，并保留
    “读集可能漏掉动态依赖”的提醒。
    """
    contracts: list[TaskContract] = [contract]
    seen_ids = {contract.task_id}
    for other in related_contracts:
        if other.task_id not in seen_ids:
            seen_ids.add(other.task_id)
            contracts.append(other)

    start = check_candidate_start(
        root, contract.base_commit, candidate_ref, expected_base=expected_base
    )
    scope_check = check_write_scope(root, contract.base_commit, candidate_ref, contract.write_scope)
    current_fp = fingerprint_contracts(root, contracts)

    notes: list[str] = []
    if previous_fingerprint is None:
        impact = DependencyImpact(
            changed_files=[],
            changed_inputs=[],
            affected_tasks={},
            notes=[_DYNAMIC_DEPENDENCY_NOTE],
            downstream_hints=[],
        )
        notes.append(
            "未提供候选起点的关键读取依赖指纹，无法判断候选期间依赖是否变化；已输出当前指纹"
        )
    else:
        impact = analyze_dependency_changes(root, contracts, previous_fingerprint)
    notes.extend(start.notes)
    if scope_check.out_of_scope_files:
        notes.append(
            "实际改动超出 write_scope 授权范围（需单独处理/授权）："
            + "、".join(scope_check.out_of_scope_files)
        )
    notes.extend(note for note in impact.notes if note not in notes)
    notes.append("即使关键读取依赖指纹未变，也必须对最终组合执行集成验证")

    return CandidateSubmissionReport(
        task_id=contract.task_id,
        contract_version=contract.contract,
        base_commit=contract.base_commit,
        candidate_ref=candidate_ref,
        candidate_commit=start.resolved_candidate or candidate_ref,
        start=start,
        write_scope=scope_check,
        critical_fingerprint=current_fp,
        dependency_impact=impact,
        integration_verification_required=True,
        notes=notes,
    )
