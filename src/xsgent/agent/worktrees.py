"""一等 Git Worktree 管理（设计 0012 Phase 1）。

把原本散落在 ``loop.py`` 与 ``swarm.py`` 里的隐式 worktree 提升为有持久化登记表、
完整状态机、冲突预检、合前自动 checkpoint 和对账清理能力的独立服务层：

- 工作树目录：``<repo_root>/.xsgent/worktrees/<id>/``
- 单树元文件：``<repo_root>/.xsgent/worktrees/<id>.json``（临时文件 ``os.replace`` 原子写）
- 复用 ``git_state.py`` 的 ``open_repo`` / ``snapshot`` / ``ensure_excluded`` /
  ``copy_worktree_includes`` / ``create_checkpoint`` / ``remove_worktree``。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import tempfile
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import CancelledError as FutureCancelledError
from concurrent.futures import Future
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from xsgent.agent.git_state import (
    WORKTREE_DIR,
    GitStateError,
    Repo,
    Worktree,
    copy_worktree_includes,
    create_checkpoint,
    ensure_excluded,
    list_git_worktrees,
    open_repo,
    safe_name,
    snapshot,
)
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.storage.locks import hold_io_lock
from xsgent.agent.storage.writer_lease import (
    WriterLeaseError,
    WriterLeaseManager,
    WriterLeaseRecord,
)
from xsgent.agent.telemetry import detect_masked_verify_failure
from xsgent.agent.toolchain.baseline import compute_snapshot
from xsgent.agent.toolchain.runner import ExecSpec, RawExecution, SandboxedRunner
from xsgent.agent.toolchain.worker import await_settled_worker, run_thread_settled
from xsgent.agent.tools import Tool, ToolContext, ToolError, ToolRegistry
from xsgent.agent.verification.models import VerificationStatus
from xsgent.agent.verification.protocol import new_report_id
from xsgent.agent.verification.runner import clamp_timeout, save_evidence

WorktreeState = Literal[
    "creating",
    "active",
    "committed",
    "merging",
    "merged",
    "verify_failed",
    "recovery_required",
    "pending_settlement",
    "conflict",
    "discarded",
    "broken",
]
BaseSource = Literal["snapshot", "HEAD"]

# 稳定错误码
ERR_NOT_FOUND = "WORKTREE_NOT_FOUND"
ERR_UNSUPPORTED_REMOTE = "WORKTREE_UNSUPPORTED_REMOTE"
ERR_NOT_GIT_REPO = "WORKTREE_NOT_GIT_REPO"
ERR_CONFLICT = "WORKTREE_CONFLICT"
ERR_HAS_CHANGES = "WORKTREE_HAS_CHANGES"
ERR_BAD_STATE = "WORKTREE_BAD_STATE"
ERR_AMBIGUOUS = "WORKTREE_AMBIGUOUS"
ERR_CHECKPOINT_FAILED = "WORKTREE_CHECKPOINT_FAILED"

_DEFAULT_MAX_DIFF_BYTES = 12_000
_CONFLICT_FILE_RE = re.compile(
    r"(?:patch failed:\s*(.+?):\d+|error:\s*(.+?)\s*[:：]|"
    r"Applied patch to '([^']+)' with conflicts|U\s+(.+))"
)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """用同目录临时文件 + ``os.replace`` 原子写入 JSON，规避并发撕裂。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


class WorktreeError(Exception):
    """带稳定错误码、原因和恢复建议的 worktree 异常。"""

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

    def to_envelope(self) -> dict[str, Any]:
        return {
            "ok": False,
            "data": self.data,
            "error": {"code": self.code, "message": self.message},
            "next_action": self.next_action,
        }

    def to_tool_message(self) -> str:
        msg = f"错误：{self.code}：{self.message}"
        if self.next_action:
            msg += f" 建议：{self.next_action}"
        return msg


@dataclass
class WorktreeRecord:
    id: str
    repo_root: str
    path: str
    branch: str
    base_commit: str
    base_source: BaseSource = "snapshot"
    head_commit: str | None = None
    owner: dict[str, str | None] = field(default_factory=dict)
    write_scopes: list[str] = field(default_factory=list)
    state: WorktreeState = "creating"
    changed_files: list[str] = field(default_factory=list)
    out_of_scope_files: list[str] = field(default_factory=list)
    diff_stat: str = ""
    lines_added: int = 0
    lines_deleted: int = 0
    applied_checkpoint: dict[str, Any] | None = None
    applied_main_head: str | None = None
    composition_check: dict[str, Any] | None = None
    verification_state: str | None = None
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    last_error: str | None = None

    def to_worktree(self) -> Worktree:
        return Worktree(
            path=Path(self.path),
            branch=self.branch,
            base=self.base_commit,
            repo_root=Path(self.repo_root),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorktreeRecord:
        return cls(
            id=str(data["id"]),
            repo_root=str(data["repo_root"]),
            path=str(data["path"]),
            branch=str(data["branch"]),
            base_commit=str(data["base_commit"]),
            base_source="HEAD" if data.get("base_source") == "HEAD" else "snapshot",
            head_commit=data.get("head_commit"),
            owner=dict(data.get("owner") or {}),
            write_scopes=list(data.get("write_scopes") or []),
            state=data.get("state", "broken"),
            changed_files=list(data.get("changed_files") or []),
            out_of_scope_files=list(data.get("out_of_scope_files") or []),
            diff_stat=str(data.get("diff_stat") or ""),
            lines_added=int(data.get("lines_added") or 0),
            lines_deleted=int(data.get("lines_deleted") or 0),
            applied_checkpoint=data.get("applied_checkpoint"),
            applied_main_head=data.get("applied_main_head") or None,
            composition_check=(
                dict(data["composition_check"])
                if isinstance(data.get("composition_check"), dict)
                else None
            ),
            created_at=str(data.get("created_at") or _now_iso()),
            updated_at=str(data.get("updated_at") or _now_iso()),
            last_error=data.get("last_error"),
        )


def _normalize_scope(scope: str) -> str:
    cleaned = scope.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.rstrip("/")


def _file_in_scopes(path: str, scopes: list[str]) -> bool:
    if not scopes:
        return True
    norm = path.strip().replace("\\", "/").lstrip("./")
    for raw in scopes:
        scope = _normalize_scope(raw)
        if not scope or scope == ".":
            return True
        if norm == scope or norm.startswith(scope + "/"):
            return True
    return False


def _compute_out_of_scope(changed_files: list[str], write_scopes: list[str]) -> list[str]:
    if not write_scopes:
        return []
    return [path for path in changed_files if not _file_in_scopes(path, write_scopes)]


def _parse_numstat(numstat: str) -> tuple[list[str], int, int]:
    files: list[str] = []
    added = 0
    deleted = 0
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        ins, dels, path = parts[0], parts[1], parts[-1]
        if path and path not in files:
            files.append(path)
        if ins.isdigit():
            added += int(ins)
        if dels.isdigit():
            deleted += int(dels)
    return files, added, deleted


def _extract_conflicts(output: str) -> list[str]:
    found: list[str] = []
    for line in output.splitlines():
        match = _CONFLICT_FILE_RE.search(line)
        if not match:
            continue
        path = next((g for g in match.groups() if g), "").strip()
        if path and path not in found:
            found.append(path)
    return found


def _parse_porcelain_files(porcelain: str) -> list[str]:
    files: list[str] = []
    for line in porcelain.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.rsplit(" -> ", 1)[-1].strip()
        path = path.strip('"')
        if path and path not in files:
            files.append(path)
    return files


def _truncate_diff(diff: str, max_bytes: int) -> tuple[str, bool]:
    encoded = diff.encode("utf-8", errors="replace")
    if max_bytes <= 0 or len(encoded) <= max_bytes:
        return diff, False
    cut = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return cut, True


# ---- 合入后组合验证（设计 0028 §8） --------------------------------------------------


@dataclass(frozen=True)
class CompositionCheckResult:
    """``worktree_apply`` 成功后的合入后组合验证结果（未配置命令时也返回提醒）。"""

    attempted: bool
    status: str | None
    command: tuple[str, ...] = ()
    report_id: str | None = None
    checkpoint: str | None = None
    reason: str | None = None
    exit_code: int | None = None
    duration_ms: int = 0
    evidence_ref: str | None = None
    worktrees: tuple[str, ...] = ()
    before_head: str | None = None
    after_head: str | None = None
    shared_layer_hits: tuple[str, ...] = ()
    dirty: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempted": self.attempted,
            "status": self.status,
            "command": list(self.command),
            "report_id": self.report_id,
            "checkpoint": self.checkpoint,
            "reason": self.reason,
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "evidence_ref": self.evidence_ref,
            "worktrees": list(self.worktrees),
            "before_head": self.before_head,
            "after_head": self.after_head,
            "shared_layer_hits": list(self.shared_layer_hits),
            "dirty": self.dirty,
        }


_COMPOSITION_SHELL_META = frozenset("|&;><$`\n")
DEFAULT_COMPOSITION_TIMEOUT_SECONDS = 300


def _composition_argv(command: str) -> list[str]:
    """把配置的验证命令转成 argv；无 shell 元字符时不经 shell（确定性）。"""
    text = command.strip()
    try:
        parts = shlex.split(text)
    except ValueError:
        parts = []
    if parts and not any(ch in _COMPOSITION_SHELL_META for ch in text):
        return parts
    if os.name == "nt":
        return [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", text]
    return ["bash", "-lc", text]


def _shared_layer_hits(repo_root: Path, changed: list[str]) -> list[str]:
    from xsgent.agent.verification.facts import load_module_map

    hits: list[str] = []
    for name, entry in sorted(load_module_map(repo_root).items()):
        if not entry.shared_core:
            continue
        prefix = entry.path.rstrip("/") + "/"
        if any(rel == entry.path or rel.startswith(prefix) for rel in changed):
            hits.append(name)
    return hits


def _composition_reminder(shared_hits: list[str], merged_count: int) -> str:
    if shared_hits:
        return (
            "未配置组合验证命令（worktree_post_apply_cmd），但本次合入触及共享核心层："
            f"{', '.join(shared_hits)}；建议执行 scripts/verify --all 或配置组合验证命令"
        )
    if merged_count > 1:
        return (
            "未配置组合验证命令（worktree_post_apply_cmd），且仓库存在多个已合入 worktree；"
            "建议执行 scripts/verify --all 做组合级检查"
        )
    return "未配置组合验证命令（worktree_post_apply_cmd），本次未自动执行合入后检查"


def _composition_ok(result: CompositionCheckResult) -> bool:
    if not result.attempted:
        return True
    return result.status == VerificationStatus.PASSED.value


def _can_cleanup_after_apply(result: CompositionCheckResult) -> bool:
    """只有验证明确通过，或未配置验证命令的轻量工作流，才允许 cleanup 删除分支与 worktree。"""
    if not result.attempted:
        return True
    return result.status == VerificationStatus.PASSED.value


def _verification_state_of(result: CompositionCheckResult) -> str:
    if not result.attempted:
        return "unverified"
    return str(result.status or "unknown")


def _file_fingerprint(path: Path) -> tuple[bool, str | None]:
    # 不跟随最终 symlink；包括模式位，且读失败不能作为未变化的证据。
    try:
        st = path.lstat()
        if path.is_symlink():
            return (True, f"{st.st_mode}:symlink:{os.readlink(path)}")
        if path.is_dir():
            return (True, f"{st.st_mode}:dir")
        if not path.is_file():
            return (True, None)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        return (True, f"{st.st_mode}:{digest}")
    except FileNotFoundError:
        return (False, None)
    except OSError:
        return (True, None)


def _snapshot_paths(root: Path, rel_paths: list[str]) -> dict[str, tuple[bool, str | None]]:
    return {rel: _file_fingerprint(root / rel) for rel in rel_paths if rel}


def _unsettled_apply_paths(repo: Repo, before: dict[str, tuple[bool, str | None]]) -> list[str]:
    """git apply 失败时只能检查现场，不能证明变化由本操作产生，禁止自动覆盖。"""
    return sorted(
        rel
        for rel, fp in before.items()
        if (fp[0] and fp[1] is None) or _file_fingerprint(repo.root / rel) != fp
    )


def _composition_next_action(result: CompositionCheckResult) -> str | None:
    if not result.attempted:
        reason = result.reason or ""
        return reason if "建议执行" in reason else None
    if result.status in (VerificationStatus.PASSED.value, VerificationStatus.SKIPPED.value):
        return None
    checkpoint = result.checkpoint or "（无 checkpoint）"
    return (
        f"组合验证未通过（status={result.status}）：保留 checkpoint {checkpoint}，"
        "不自动回滚；修复后重跑组合验证或按 checkpoint 恢复"
    )


class WorktreeStore:
    """仓库级一等 worktree 存储与生命周期管理服务。"""

    def __init__(self, root: Path, *, repo_root: Path | None = None) -> None:
        self.root = root.resolve()
        self._explicit_repo_root = repo_root.resolve() if repo_root is not None else None
        self._repo_root: Path | None = self._explicit_repo_root

    def _require_repo(self, *, remote: Any | None = None) -> Repo:
        if remote is not None:
            raise WorktreeError(
                ERR_UNSUPPORTED_REMOTE,
                "远程工作区暂不支持 worktree 隔离",
                next_action='改用 isolation="none" 串行修改',
            )
        base = self._explicit_repo_root or self.root
        repo = open_repo(base, allow_shadow=False)
        if repo is None:
            raise WorktreeError(
                ERR_NOT_GIT_REPO,
                f"目录不是 git 仓库：{base}",
                next_action="改用共享工作区或先初始化 git 仓库",
            )
        self._repo_root = repo.root
        return repo

    @staticmethod
    def _git_common_dir(repo: Repo) -> Path:
        raw = repo.run("rev-parse", "--git-common-dir", isolate=True).strip()
        if not raw:
            raise WorktreeError(ERR_BAD_STATE, "Git common-dir 未知，拒绝写入")
        git_dir = Path(raw)
        return (git_dir if git_dir.is_absolute() else repo.root / git_dir).resolve()

    @contextlib.contextmanager
    def _workspace_apply_lock(self, repo: Repo):
        lock_path = self._git_common_dir(repo) / "xsgent-workspace-apply.lock"
        with hold_io_lock(lock_path, exclusive=True, blocking=True) as locked:
            if not locked:
                raise WorktreeError(
                    ERR_BAD_STATE,
                    f"无法获取目标工作区排他锁：{lock_path}",
                    next_action="等待并发 apply 完成后重试",
                )
            yield

    # Lock order: merge queue -> Git common-dir lifecycle -> writer lease
    # metadata. The short metadata lock is never held across a model call.
    @staticmethod
    def _local_writer_host_identity() -> str | None:
        # A hostname is not proof that a PID belongs to this process namespace
        # (shared filesystems, containers, hostname reuse). Only support the
        # narrow Linux same-boot/same-PID-namespace recovery case.
        if sys.platform != "linux":
            return None
        try:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
            namespace = Path("/proc/self/ns/pid").stat().st_ino
            if boot and namespace:
                return f"linux-boot:{boot}:pidns:{namespace}"
        except OSError:
            pass
        return None

    def _writer_manager(self, repo: Repo) -> WriterLeaseManager:
        return WriterLeaseManager(
            self._git_common_dir(repo), host_id=self._local_writer_host_identity(),
        )

    def _writer_scope(self, wt_id: str) -> str:
        if not wt_id or wt_id in (".", "..") or "/" in wt_id or "\\" in wt_id:
            raise WorktreeError(ERR_BAD_STATE, "不合法的工作树 ID")
        # All processes use the canonical checkout location, not human labels,
        # so linked checkouts share the metadata root but not the lease.
        path = self.base_dir / wt_id
        resolved = path.resolve()
        if (
            self.base_dir.resolve() != self.base_dir
            or resolved.parent != self.base_dir
            or path.is_symlink()
        ):
            raise WorktreeError(ERR_BAD_STATE, "工作树路径越界")
        canonical = os.path.normcase(str(resolved))
        return hashlib.sha256(os.fsencode(canonical)).hexdigest()

    def _assert_record_path(self, record: WorktreeRecord) -> None:
        self._writer_scope(record.id)
        if Path(record.path).resolve() != self.base_dir / record.id:
            raise WorktreeError(ERR_BAD_STATE, "工作树路径与登记不符")

    def _writer_error(self, exc: Exception) -> WorktreeError:
        return WorktreeError(
            ERR_BAD_STATE,
            f"工作树写者租约未结算或无法核对：{exc}",
            next_action="核对原写者及工作树状态；不会自动回收租约",
        )

    def writer_lease(self, wt_id: str) -> WriterLeaseRecord | None:
        repo = self._require_repo()
        try:
            return self._writer_manager(repo).get(self._writer_scope(wt_id))
        except (WriterLeaseError, OSError, ValueError, KeyError) as exc:
            raise self._writer_error(exc) from exc

    @staticmethod
    def _lease_blocked(lease: WriterLeaseRecord | None) -> bool:
        return lease is not None and lease.phase not in ("settled", "verified", "delivered")

    def _assert_writer_idle(self, wt_id: str) -> None:
        lease = self.writer_lease(wt_id)
        if self._lease_blocked(lease):
            assert lease is not None
            raise WorktreeError(
                ERR_BAD_STATE,
                f"工作树存在未结算写者（run={lease.run_id}, phase={lease.phase}）",
                next_action="等待原写者结算或人工核对，不自动解除租约",
                data={"id": wt_id, "fencing_generation": lease.fencing_generation},
            )

    def candidate_writer_generation(self, wt_id: str, commit: str) -> int | None:
        """Recheck registered candidates; None is a legacy unregistered label.

        The caller holds the common-dir lifecycle lock at delivery; queue
        composition tests use immutable commits outside that short ownership cut.
        """
        self._assert_writer_idle(wt_id)
        lease = self.writer_lease(wt_id)
        record = self._load(wt_id)
        if record is None:
            if lease is not None or self.meta_path(wt_id).exists():
                raise WorktreeError(ERR_BAD_STATE, "候选工作树元数据缺失或损坏")
            return None
        path = Path(record.path)
        if path.resolve() != (self.base_dir / wt_id).resolve():
            raise WorktreeError(ERR_BAD_STATE, "候选工作树路径与登记不符")
        if record.state not in ("committed", "conflict", "merged"):
            raise WorktreeError(ERR_BAD_STATE, "候选工作树尚未可靠提交")
        if record.head_commit != commit or not path.is_dir():
            raise WorktreeError(ERR_BAD_STATE, "候选工作树版本已变化")
        wt_repo = Repo(path)
        head = wt_repo.run("rev-parse", "--verify", "HEAD", isolate=True).strip()
        status = wt_repo.run("status", "--porcelain", "-uall", isolate=True)
        branch_head = self._require_repo().run(
            "rev-parse", "--verify", f"refs/heads/{record.branch}", isolate=True
        ).strip()
        if head != commit or branch_head != commit or status.strip():
            raise WorktreeError(ERR_BAD_STATE, "候选 HEAD、索引或工作区已变化")
        return lease.fencing_generation if lease else 0

    def acquire_writer_run(
        self, wt_id: str, *, session_id: str, branch_id: str, run_id: str,
    ) -> tuple[WorktreeRecord, WriterLeaseRecord]:
        """Persist exclusive execution ownership before starting a branch task."""
        repo = self._require_repo()
        with self._workspace_apply_lock(repo):
            record = self.resolve(wt_id)
            if record.state not in ("active", "committed", "conflict", "merged"):
                raise WorktreeError(ERR_BAD_STATE, f"worktree {record.id} 状态 {record.state}")
            scope = self._writer_scope(record.id)
            path = Path(record.path)
            if path.resolve() != (self.base_dir / record.id).resolve() or not path.is_dir():
                raise WorktreeError(ERR_BAD_STATE, "工作树路径丢失或与登记不符")
            manager = self._writer_manager(repo)
            base = Repo(path).run("rev-parse", "--verify", "HEAD", isolate=True).strip()
            try:
                lease = manager.acquire(
                    repo_id=str(self._git_common_dir(repo)), worktree_id=scope,
                    session_id=session_id, branch_id=branch_id, run_id=run_id,
                    owner_instance_id=uuid.uuid4().hex, durable_operation_id=run_id,
                    base_commit=base,
                )
                record = self._reopen_locked(record.id, owner_generation=lease.fencing_generation)
                lease = manager.transition_phase(
                    scope, fencing_generation=lease.fencing_generation, new_phase="running",
                )
            except (WriterLeaseError, OSError, ValueError, KeyError) as exc:
                raise self._writer_error(exc) from exc
            return record, lease

    def settle_writer_run(
        self, wt_id: str, generation: int, *, message: str | None = None,
        auto_discard_empty: bool = True,
    ) -> WorktreeRecord:
        """Only the exact active writer may settle; protect Git effects until durable save."""
        repo = self._require_repo()
        with self._workspace_apply_lock(repo):
            record = self.resolve(wt_id)
            manager = self._writer_manager(repo)
            scope = self._writer_scope(record.id)
            current = self.writer_lease(record.id)
            if current is None or current.fencing_generation != generation or current.phase not in (
                "running", "draining",
            ):
                raise WorktreeError(ERR_BAD_STATE, "旧写者或待结算写者不得推进工作树")
            try:
                manager.transition_phase(
                    scope, fencing_generation=generation, new_phase="draining",
                )
                if message is not None:
                    record = self._finish_locked(
                        record.id, message, auto_discard_empty=auto_discard_empty,
                        owner_generation=generation,
                    )
                manager.transition_phase(
                    scope, fencing_generation=generation, new_phase="settled",
                )
            except BaseException:
                # If persistence fails, the prior active/draining lease still
                # blocks every other writer, including force cleanup.
                manager.transition_phase(
                    scope, fencing_generation=generation, new_phase="pending_settlement",
                    recovery_reason="writer_settlement_failed",
                )
                raise
            return record

    def settled_writer_record(self, wt_id: str, generation: int) -> WorktreeRecord:
        """Read back the branch's finished generation before deterministic review."""
        repo = self._require_repo()
        with self._workspace_apply_lock(repo):
            rec = self.resolve(wt_id)
            lease = self.writer_lease(rec.id)
            if (
                lease is None or lease.fencing_generation != generation
                or lease.phase != "settled"
            ):
                raise WorktreeError(ERR_BAD_STATE, "验收工作树写者状态或代际已变化")
            if rec.state != "discarded":
                if not rec.head_commit:
                    raise WorktreeError(ERR_BAD_STATE, "验收工作树尚未完成提交")
                self.candidate_writer_generation(rec.id, rec.head_commit)
            return rec

    def writer_recovery(
        self, wt_id: str, *, expected_generation: int | None = None,
        expected_head: str | None = None, expected_workspace_digest: str | None = None,
    ) -> dict[str, Any]:
        """Diagnose, or reconcile only a proven pre-launch local crash.

        No running/draining writer is certified by PID disappearance: descendants
        could still be writing. A prepared record is durable before launch;
        production never starts its worker before transitioning to running.
        """
        repo = self._require_repo()
        with self._workspace_apply_lock(repo):
            record = self.resolve(wt_id)
            self._assert_record_path(record)
            lease = self.writer_lease(record.id)
            if lease is None:
                raise WorktreeError(ERR_BAD_STATE, "不存在可核对的写者租约")
            reasons: list[str] = []
            if record.state not in (
                "active", "committed", "conflict", "merged", "pending_settlement",
                "recovery_required",
            ):
                reasons.append("worktree_state_unverifiable")
            if not (
                lease.phase == "prepared" or (
                    lease.phase == "pending_settlement"
                    and lease.recovery_reason == "prepared_writer_exit_proven"
                )
            ):
                reasons.append("writer_may_have_launched")
            local_identity = self._local_writer_host_identity()
            if local_identity is None or lease.owner_host != local_identity:
                reasons.append("owner_host_or_pid_namespace_unverifiable")
            elif lease.owner_pid is None or lease.owner_pid <= 0:
                reasons.append("owner_pid_missing")
            else:
                try:
                    os.kill(lease.owner_pid, 0)
                except ProcessLookupError:
                    pass  # same boot and namespace, original PID absent
                except OSError:
                    reasons.append("owner_exit_unverifiable")
                else:
                    reasons.append("owner_pid_still_present")
            if lease.known_child_pids:
                reasons.append("possible_child_writers")
            root = Path(record.path)
            if not root.is_dir():
                raise WorktreeError(ERR_BAD_STATE, "工作树目录不存在，保留现场")
            wt_repo = Repo(root)
            head = wt_repo.run("rev-parse", "--verify", "HEAD", isolate=True).strip()
            dirty = wt_repo.run("status", "--porcelain", "-uall", isolate=True).strip()
            digest = compute_snapshot(root)
            if head != lease.base_commit:
                reasons.append("checkout_head_changed")
            if dirty:
                reasons.append("checkout_not_clean")
            result = {
                "id": record.id, "writer_phase": lease.phase,
                "writer_generation": lease.fencing_generation, "head": head,
                "workspace_digest": digest, "recoverable": not reasons, "reasons": reasons,
                "reconciled": False,
                "next_action": (
                    "仅 prepared 且同一 Linux 启动及 PID 命名空间的退出证据充分可恢复，"
                    "其它写者须保留现场，不支持强制解锁"
                ),
            }
            expected = (expected_generation, expected_head, expected_workspace_digest)
            if all(item is None for item in expected):
                return result
            if any(item is None for item in expected) or reasons or expected != (
                lease.fencing_generation, head, digest,
            ):
                raise WorktreeError(
                    ERR_BAD_STATE, "恢复证据不足或诊断快照已变化，拒绝解除租约", data=result,
                )
            manager = self._writer_manager(repo)
            scope = self._writer_scope(record.id)
            # Mark the proven pre-launch fact durably, so a crash during this
            # metadata-only recovery may be safely rechecked. Never reset files.
            manager.transition_phase(
                scope, fencing_generation=lease.fencing_generation,
                new_phase="pending_settlement", recovery_reason="prepared_writer_exit_proven",
            )
            record.state = "active"
            record.verification_state = None
            record.composition_check = None
            record.last_error = "recovered_prelaunch_requires_finish_and_reverify"
            self._save(record)
            settled = manager.reconcile_pending_settlement(
                scope, expected_head=head,
                current_head=wt_repo.run("rev-parse", "--verify", "HEAD", isolate=True).strip(),
                expected_workspace_digest=digest, current_workspace_digest=compute_snapshot(root),
                writer_exit_verified=True, action="reverify",
            )
            return {
                **result, "writer_phase": settled.phase,
                "writer_generation": settled.fencing_generation, "reconciled": True,
                "next_action": "通过新分支复用工作树，重新结算和验收；旧验收结论不可复用",
            }

    def _find_repo_optional(self) -> Repo | None:
        base = self._explicit_repo_root or self.root
        repo = open_repo(base, allow_shadow=False)
        if repo is not None:
            self._repo_root = repo.root
        return repo

    @property
    def repo_root(self) -> Path:
        if self._repo_root is None:
            repo = self._find_repo_optional()
            self._repo_root = repo.root if repo is not None else self.root
        return self._repo_root

    @property
    def base_dir(self) -> Path:
        return self.repo_root / WORKTREE_DIR

    def meta_path(self, wt_id: str) -> Path:
        return self.base_dir / f"{wt_id}.json"

    def _save(self, record: WorktreeRecord) -> None:
        record.updated_at = _now_iso()
        atomic_write_json(self.meta_path(record.id), record.to_dict())

    def _load(self, wt_id: str) -> WorktreeRecord | None:
        path = self.meta_path(wt_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict) or "id" not in data:
            return None
        return WorktreeRecord.from_dict(data)

    def _all_records(self) -> list[WorktreeRecord]:
        if not self.base_dir.is_dir():
            return []
        records: list[WorktreeRecord] = []
        for meta in sorted(self.base_dir.glob("*.json")):
            try:
                data = json.loads(meta.read_text(encoding="utf-8"))
                if isinstance(data, dict) and "id" in data:
                    records.append(WorktreeRecord.from_dict(data))
            except (OSError, json.JSONDecodeError):
                continue
        return records

    def _unique_id(self, label: str) -> str:
        candidate = safe_name(label)
        if not self.meta_path(candidate).exists() and not (self.base_dir / candidate).exists():
            return candidate
        idx = 2
        while (
            self.meta_path(f"{candidate}-{idx}").exists()
            or (self.base_dir / f"{candidate}-{idx}").exists()
        ):
            idx += 1
        return f"{candidate}-{idx}"

    def _branch_exists(self, repo: Repo, branch: str) -> bool:
        out = repo.run("rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)
        return bool(out.strip())

    def _dirty_files(self, repo: Repo) -> list[str]:
        out = repo.run("status", "--porcelain", "-uall", check=False, isolate=True)
        return _parse_porcelain_files(out)

    def _refresh_active_stats(self, record: WorktreeRecord) -> tuple[list[str], str, int, int]:
        wt_path = Path(record.path)
        if not wt_path.is_dir():
            return record.changed_files, record.diff_stat, record.lines_added, record.lines_deleted
        wt_repo = Repo(wt_path)
        # 含已提交改动 + 工作区未提交改动（相对 base_commit）
        tracked_numstat = wt_repo.run("diff", "--numstat", record.base_commit, check=False)
        tracked_stat = wt_repo.run("diff", "--stat", record.base_commit, check=False).strip()
        files, added, deleted = _parse_numstat(tracked_numstat)
        untracked = wt_repo.run("ls-files", "--others", "--exclude-standard", check=False)
        for rel in untracked.splitlines():
            rel = rel.strip()
            if rel and rel not in files:
                files.append(rel)
        if untracked.strip() and not tracked_stat:
            tracked_stat = f"{len(files)} file(s) changed (untracked)"
        return files, tracked_stat, added, deleted

    def resolve(self, ref: str) -> WorktreeRecord:
        """支持按 worktree_id / task_id / child_id / label 自动解析为唯一记录。"""
        needle = ref.strip()
        if not needle:
            raise WorktreeError(
                ERR_NOT_FOUND,
                "未提供 worktree_id",
                next_action="用 worktree_list 确认有效 ID",
            )
        direct = (
            self._load(needle) if "/" not in needle and "\\" not in needle
            and needle not in (".", "..") else None
        )
        if direct is not None:
            return direct
        records = self._all_records()
        matches: list[WorktreeRecord] = []
        for rec in records:
            owner = rec.owner or {}
            if needle in (
                rec.id,
                rec.branch,
                owner.get("task_id"),
                owner.get("child_id"),
                owner.get("label"),
            ):
                matches.append(rec)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            candidates = [
                {
                    "id": m.id,
                    "state": m.state,
                    "task_id": m.owner.get("task_id"),
                    "label": m.owner.get("label"),
                }
                for m in matches
            ]
            raise WorktreeError(
                ERR_AMBIGUOUS,
                f"标识符 {needle} 匹配到 {len(matches)} 个 worktree",
                next_action="请改用具体的 worktree_id",
                data={"candidates": candidates},
            )
        # 兼容前缀短匹配（例如仅输入 task-3 而 ID 是 wt-task-3）
        prefixed = [rec for rec in records if rec.id == f"wt-{needle}"]
        if len(prefixed) == 1:
            return prefixed[0]
        raise WorktreeError(
            ERR_NOT_FOUND,
            f"找不到 worktree：{needle}",
            next_action="用 worktree_list 确认有效 ID",
        )

    def create(
        self,
        label: str,
        *,
        base_source: BaseSource = "snapshot",
        session_id: str | None = None,
        child_id: str | None = None,
        task_id: str | None = None,
        write_scopes: list[str] | None = None,
        remote: Any | None = None,
    ) -> WorktreeRecord:
        repo = self._require_repo(remote=remote)
        with self._workspace_apply_lock(repo):
            return self._create_locked(
                repo, label, base_source=base_source, session_id=session_id, child_id=child_id,
                task_id=task_id, write_scopes=write_scopes,
            )

    def _create_locked(
        self, repo: Repo, label: str, *, base_source: BaseSource,
        session_id: str | None, child_id: str | None, task_id: str | None,
        write_scopes: list[str] | None,
    ) -> WorktreeRecord:
        ensure_excluded(repo, "/.xsgent/")
        if base_source == "HEAD":
            base_commit = repo.run("rev-parse", "--verify", "HEAD").strip()
        else:
            base_commit = snapshot(repo, f"xsgent worktree base for {label}")
        wt_id = self._unique_id(label)
        self._assert_writer_idle(wt_id)
        wt_path = repo.root / WORKTREE_DIR / wt_id
        branch = f"xsgent/{wt_id}"
        scopes = [_normalize_scope(s) for s in (write_scopes or []) if _normalize_scope(s)]
        record = WorktreeRecord(
            id=wt_id,
            repo_root=str(repo.root),
            path=str(wt_path),
            branch=branch,
            base_commit=base_commit,
            base_source=base_source,
            owner={
                "session_id": session_id,
                "child_id": child_id,
                "task_id": task_id,
                "label": label,
            },
            write_scopes=scopes,
            state="creating",
        )
        self._save(record)
        try:
            wt_path.parent.mkdir(parents=True, exist_ok=True)
            repo.run("worktree", "add", "-q", "-b", branch, str(wt_path), base_commit)
            copy_worktree_includes(record.to_worktree())
        except (GitStateError, OSError) as exc:
            record.state = "broken"
            record.last_error = str(exc)
            self._save(record)
            # 回滚半成品目录与分支，不留垃圾
            repo.run("worktree", "remove", "--force", str(wt_path), check=False)
            repo.run("branch", "-D", branch, check=False)
            raise WorktreeError(
                ERR_BAD_STATE,
                f"创建 worktree 失败：{exc}",
                next_action='检查仓库状态后重试，或改用 isolation="none"',
                data={"id": wt_id},
            ) from exc
        record.state = "active"
        self._save(record)
        return record

    def bind_owner(
        self,
        wt_id: str,
        *,
        session_id: str | None = None,
        child_id: str | None = None,
        task_id: str | None = None,
        label: str | None = None,
    ) -> WorktreeRecord:
        record = self.resolve(wt_id)
        if session_id is not None:
            record.owner["session_id"] = session_id
        if child_id is not None:
            record.owner["child_id"] = child_id
        if task_id is not None:
            record.owner["task_id"] = task_id
        if label is not None:
            record.owner["label"] = label
        self._save(record)
        return record

    def mark_pending_settlement(
        self, wt_id: str, *, writer_generation: int | None = None,
    ) -> WorktreeRecord:
        """Persist a fail-closed marker when a branch writer has not settled."""
        repo = self._require_repo()
        with self._workspace_apply_lock(repo):
            record = self.resolve(wt_id)
            lease = self.writer_lease(record.id)
            if writer_generation is not None and (
                lease is None or lease.fencing_generation != writer_generation
            ):
                raise WorktreeError(ERR_BAD_STATE, "旧写者不得隔离新代际工作树")
            # An old continuation without its own generation cannot mutate
            # another active process's lease. Its durable marker already blocks.
            if lease is not None and writer_generation is not None:
                self._writer_manager(repo).transition_phase(
                    self._writer_scope(record.id), fencing_generation=writer_generation,
                    new_phase="pending_settlement", recovery_reason="branch_writers_unsettled",
                )
            elif self._lease_blocked(lease):
                raise WorktreeError(ERR_BAD_STATE, "存在其他未结算写者")
            record.state = "pending_settlement"
            record.last_error = "branch writers may still be active; manual reconciliation required"
            self._save(record)
            return record

    def pending_settlement_ids(self) -> set[str]:
        blocked = set()
        for record in self._all_records():
            try:
                if (
                    record.state in ("pending_settlement", "recovery_required", "merging")
                    or self._lease_blocked(self.writer_lease(record.id))
                ):
                    blocked.add(record.id)
            except WorktreeError:
                blocked.add(record.id)
        return blocked

    def reopen(self, wt_id: str) -> WorktreeRecord:
        """把 committed/conflict 的 worktree 重新置为 active，保留 base_commit 继续追改。"""
        with self._workspace_apply_lock(self._require_repo()):
            return self._reopen_locked(wt_id)

    def _reopen_locked(
        self, wt_id: str, *, owner_generation: int | None = None,
    ) -> WorktreeRecord:
        record = self.resolve(wt_id)
        self._assert_record_path(record)
        if owner_generation is None:
            self._assert_writer_idle(record.id)
        if record.state == "active":
            return record
        if record.state not in ("committed", "conflict", "merged"):
            raise WorktreeError(
                ERR_BAD_STATE,
                f"worktree {record.id} 当前状态 {record.state} 不支持继续修改",
                next_action="新建 worktree",
                data={"id": record.id, "state": record.state},
            )
        if not Path(record.path).is_dir():
            record.state = "broken"
            record.last_error = "工作树目录不存在"
            self._save(record)
            raise WorktreeError(
                ERR_BAD_STATE,
                f"worktree {record.id} 目录已丢失",
                next_action="运行 worktree prune 或新建 worktree",
                data={"id": record.id, "state": "broken"},
            )
        record.state = "active"
        record.last_error = None
        self._save(record)
        return record

    def finish(
        self, wt_id: str, message: str, *, auto_discard_empty: bool = True,
        expected_generation: int | None = None,
    ) -> WorktreeRecord:
        """提交 worktree 改动并算出统计/越界文件；无改动时按需自动回收为 discarded。"""
        with self._workspace_apply_lock(self._require_repo()):
            if expected_generation is not None:
                record = self.resolve(wt_id)
                lease = self.writer_lease(record.id)
                if lease is None or lease.fencing_generation != expected_generation:
                    raise WorktreeError(ERR_BAD_STATE, "旧写者不得提交新代际工作树")
            return self._finish_locked(wt_id, message, auto_discard_empty=auto_discard_empty)

    def _finish_locked(
        self, wt_id: str, message: str, *, auto_discard_empty: bool,
        owner_generation: int | None = None,
    ) -> WorktreeRecord:
        record = self.resolve(wt_id)
        self._assert_record_path(record)
        if owner_generation is None:
            self._assert_writer_idle(record.id)
        if record.state in ("pending_settlement", "recovery_required", "merging"):
            raise WorktreeError(
                ERR_BAD_STATE, "worktree 尚有待结算写者，禁止 finish",
                next_action="先人工核对后台写者及工作树事实，不自动清除标记",
            )
        wt_path = Path(record.path)
        if not wt_path.is_dir():
            record.state = "broken"
            record.last_error = "工作树目录不存在"
            self._save(record)
            raise WorktreeError(
                ERR_BAD_STATE,
                f"worktree {record.id} 目录不存在",
                next_action="运行 worktree prune 清理记录",
                data={"id": record.id},
            )
        wt_repo = Repo(wt_path)
        wt_repo.run("add", "-A")
        porcelain = wt_repo.run("status", "--porcelain", check=False).strip()
        if porcelain:
            wt_repo.run("commit", "-q", "-m", message)
        # 比较 base_commit..HEAD（支持多次 reopen/followup 追加提交）
        head = wt_repo.run("rev-parse", "--verify", "HEAD").strip()
        numstat = wt_repo.run("diff", "--numstat", record.base_commit, head, check=False)
        stat = wt_repo.run("diff", "--stat", record.base_commit, head, check=False).strip()
        changed, added, deleted = _parse_numstat(numstat)
        if not changed and auto_discard_empty:
            self._remove_git_objects(record, keep_branch=False)
            record.head_commit = head
            record.changed_files = []
            record.out_of_scope_files = []
            record.diff_stat = ""
            record.lines_added = 0
            record.lines_deleted = 0
            record.state = "discarded"
            record.last_error = "no_changes"
            self._save(record)
            return record
        record.head_commit = head
        record.changed_files = changed
        record.out_of_scope_files = _compute_out_of_scope(changed, record.write_scopes)
        record.diff_stat = stat
        record.lines_added = added
        record.lines_deleted = deleted
        record.state = "committed" if changed else "active"
        record.last_error = None if changed else "no_changes"
        self._save(record)
        return record

    def _compute_overlaps(
        self,
        record: WorktreeRecord,
        repo: Repo | None,
        all_records: list[WorktreeRecord],
        *,
        dirty_files: set[str] | None = None,
    ) -> tuple[list[str], dict[str, list[str]]]:
        changed_set = set(record.changed_files)
        dirty_overlaps: list[str] = []
        if repo is not None and changed_set:
            dirty_set = dirty_files if dirty_files is not None else set(self._dirty_files(repo))
            dirty_overlaps = sorted(changed_set & dirty_set)
        sibling_overlaps: dict[str, list[str]] = {}
        if changed_set:
            for other in all_records:
                if other.id == record.id or other.state not in ("committed", "conflict", "active"):
                    continue
                other_files = set(other.changed_files)
                overlap = sorted(changed_set & other_files)
                if overlap:
                    sibling_overlaps[other.id] = overlap
        return dirty_overlaps, sibling_overlaps

    def _check_apply(self, record: WorktreeRecord, repo: Repo) -> tuple[bool, str, list[str], str]:
        """生成 base..branch patch 并严格校验是否可无冲突应用到当前主工作区。"""
        diff = repo.run("diff", "--binary", record.base_commit, record.branch, check=False)
        if not diff.strip():
            return True, diff, [], ""
        from xsgent.agent.git_state import run_internal_git

        # 先跑不依赖 index 的严格 --check，彻底规避 racy git stat cache 误报与 3-way 冲突标记泄漏
        proc = run_internal_git(
            repo.root,
            "apply",
            "--check",
            "--whitespace=nowarn",
            purpose="internal_query",
            env={"LC_ALL": "C"},
            input_text=diff,
            timeout=60,
            git_dir=repo.git_dir,
            work_tree=repo.root if repo.git_dir is not None else None,
            disable_filters=True,
        )
        if proc.returncode == 0:
            return True, diff, [], ""
        combined = f"{proc.stdout}\n{proc.stderr}".strip()
        conflicts = _extract_conflicts(combined)
        return False, diff, conflicts, combined[:1500]

    def status(self, ref: str, *, check_applicable: bool = True) -> dict[str, Any]:
        record = self.resolve(ref)
        repo = self._find_repo_optional()
        if record.state in ("active", "pending_settlement"):
            files, stat, added, deleted = self._refresh_active_stats(record)
            record.changed_files = files
            record.out_of_scope_files = _compute_out_of_scope(files, record.write_scopes)
            record.diff_stat = stat
            record.lines_added = added
            record.lines_deleted = deleted
        all_records = self._all_records()
        dirty_overlaps, sibling_overlaps = self._compute_overlaps(record, repo, all_records)
        writer_phase = None
        writer_generation = None
        writer_run_id = None
        writer_blocked = False
        if repo is not None:
            try:
                lease = self.writer_lease(record.id)
                if lease is not None:
                    writer_phase = lease.phase
                    writer_generation = lease.fencing_generation
                    writer_run_id = lease.run_id
                writer_blocked = self._lease_blocked(lease)
            except WorktreeError:
                writer_blocked = True
                writer_phase = "recovery_required"
        applicable: bool | None = (
            False if record.state in ("pending_settlement", "recovery_required", "merging")
            or writer_blocked else None
        )
        conflicts: list[str] = []
        if (
            check_applicable and not writer_blocked and repo is not None
            and record.state in ("committed", "conflict")
        ):
            if self._branch_exists(repo, record.branch):
                applicable, _, conflicts, _ = self._check_apply(record, repo)
            else:
                applicable = False
        next_action = self._suggest_next_action(
            record, dirty_overlaps, sibling_overlaps, applicable
        )
        return {
            **record.to_dict(),
            "writer_phase": writer_phase,
            "writer_generation": writer_generation,
            "writer_run_id": writer_run_id,
            "writer_blocked": writer_blocked,
            "dirty_overlaps": dirty_overlaps,
            "sibling_overlaps": sibling_overlaps,
            "applicable": applicable,
            "conflicts": conflicts,
            "next_action": next_action,
        }

    @staticmethod
    def _suggest_next_action(
        record: WorktreeRecord,
        dirty_overlaps: list[str],
        sibling_overlaps: dict[str, list[str]],
        applicable: bool | None,
    ) -> str | None:
        if record.state == "pending_settlement":
            return "待结算：先人工确认后台写者和工作区状态，禁止继续修改、合并或删除"
        if record.state == "active":
            return "等待任务完成或先 finish 后再审阅/合并"
        if record.state == "committed":
            if applicable is False:
                return (
                    f'与主工作区存在冲突，先运行 worktree_diff(worktree_id="{record.id}") '
                    "或通知作者修改"
                )
            if dirty_overlaps or sibling_overlaps:
                return (
                    "存在重叠文件，建议先 "
                    f'worktree_apply(worktree_id="{record.id}", check_only=true)'
                )
            return f'可执行 worktree_apply(worktree_id="{record.id}") 合入主工作区'
        if record.state == "conflict":
            return "用 branch_send 通知作者基于最新主工作区修改重试，或查看 worktree_diff"
        if record.state == "broken":
            return "运行 xsgent worktree prune 清理失联记录"
        return None

    def list_records(self) -> list[WorktreeRecord]:
        """公开只读方法：返回全部元记录（供 L3 聚合层使用）。"""
        return self._all_records()

    def list(self, *, include_all: bool = False) -> list[dict[str, Any]]:
        all_records = self._all_records()
        records = (
            all_records
            if include_all
            else [r for r in all_records if r.state not in ("discarded", "merged")]
        )
        repo = self._find_repo_optional()
        dirty_set = set(self._dirty_files(repo)) if repo is not None else set()
        rows: list[dict[str, Any]] = []
        for rec in records:
            if rec.state in ("active", "pending_settlement"):
                files, stat, added, deleted = self._refresh_active_stats(rec)
                rec.changed_files = files
                rec.out_of_scope_files = _compute_out_of_scope(files, rec.write_scopes)
                rec.diff_stat = stat
                rec.lines_added = added
                rec.lines_deleted = deleted
            dirty_ov, sib_ov = self._compute_overlaps(rec, repo, all_records, dirty_files=dirty_set)
            rows.append(
                {
                    "id": rec.id,
                    "state": rec.state,
                    "branch": rec.branch,
                    "path": rec.path,
                    "owner": rec.owner,
                    "task_id": rec.owner.get("task_id"),
                    "base_commit": rec.base_commit,
                    "head_commit": rec.head_commit,
                    "base_source": rec.base_source,
                    "write_scopes": rec.write_scopes,
                    "applied_main_head": rec.applied_main_head,
                    "created_at": rec.created_at,
                    "changed_count": len(rec.changed_files),
                    "out_of_scope_count": len(rec.out_of_scope_files),
                    "diff_stat": rec.diff_stat,
                    "lines_added": rec.lines_added,
                    "lines_deleted": rec.lines_deleted,
                    "overlaps": bool(dirty_ov or sib_ov),
                    "dirty_overlaps": dirty_ov,
                    "sibling_overlaps": list(sib_ov.keys()),
                    "updated_at": rec.updated_at,
                }
            )
        return rows

    def diff(
        self,
        ref: str,
        *,
        stat_only: bool = False,
        max_bytes: int = _DEFAULT_MAX_DIFF_BYTES,
    ) -> dict[str, Any]:
        record = self.resolve(ref)
        repo = self._require_repo()
        wt_path = Path(record.path)
        if record.state in ("active", "pending_settlement") and wt_path.is_dir():
            wt_repo = Repo(wt_path)
            stat = wt_repo.run("diff", "--stat", record.base_commit, check=False).strip()
            raw_diff = "" if stat_only else wt_repo.run("diff", record.base_commit, check=False)
            untracked = wt_repo.run(
                "ls-files", "--others", "--exclude-standard", check=False
            ).strip()
            if untracked and not stat_only:
                raw_diff = (raw_diff + "\n" if raw_diff else "") + "\n".join(
                    f"+++ untracked: {p}" for p in untracked.splitlines() if p.strip()
                )
        else:
            if not self._branch_exists(repo, record.branch):
                raise WorktreeError(
                    ERR_BAD_STATE,
                    f"分支 {record.branch} 不存在，无法生成 diff",
                    next_action="运行 worktree prune 清理失联记录",
                    data={"id": record.id, "branch": record.branch},
                )
            stat = repo.run(
                "diff", "--stat", record.base_commit, record.branch, check=False
            ).strip()
            raw_diff = (
                ""
                if stat_only
                else repo.run("diff", record.base_commit, record.branch, check=False)
            )
        body, truncated = _truncate_diff(raw_diff, max_bytes)
        return {
            "id": record.id,
            "state": record.state,
            "branch": record.branch,
            "base_commit": record.base_commit,
            "changed_files": record.changed_files,
            "out_of_scope_files": record.out_of_scope_files,
            "stat": stat or record.diff_stat,
            "diff": body,
            "truncated": truncated,
            "next_action": (
                f"输出已截断，可增大 max_bytes 或运行 "
                f"git diff {record.base_commit[:12]} {record.branch}"
                if truncated
                else None
            ),
        }

    def apply(
        self,
        ref: str,
        *,
        check_only: bool = False,
        cleanup: bool = False,
        session_id: str = "worktree-apply",
        verify_command: str | None = None,
        verify_timeout_seconds: int | None = None,
        verify_executor: Callable[[list[str], Path, float], RawExecution] | None = None,
        allow_no_checkpoint: bool = False,
        _cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        repo = self._require_repo()
        with self._workspace_apply_lock(repo):
            record = self.resolve(ref)
            self._assert_record_path(record)
            self._assert_writer_idle(record.id)
            if record.state not in ("committed", "conflict"):
                raise WorktreeError(
                    ERR_BAD_STATE,
                    f"worktree {record.id} 当前状态是 {record.state}，不能直接应用",
                    next_action="等待任务完成或先 finish 后再 apply",
                    data={"id": record.id, "state": record.state},
                )
            if self.writer_lease(record.id) is not None and record.head_commit is not None:
                self.candidate_writer_generation(record.id, record.head_commit)
            if not self._branch_exists(repo, record.branch):
                record.state = "broken"
                record.last_error = f"分支 {record.branch} 不存在"
                self._save(record)
                raise WorktreeError(
                    ERR_BAD_STATE,
                    f"分支 {record.branch} 不存在",
                    next_action="运行 worktree prune 清理记录",
                    data={"id": record.id, "branch": record.branch},
                )
            applicable, diff, conflicts, stderr = self._check_apply(record, repo)
            stat = repo.run(
                "diff", "--stat", record.base_commit, record.branch, check=False
            ).strip()
            preview_diff, truncated = _truncate_diff(diff, _DEFAULT_MAX_DIFF_BYTES)
            if check_only:
                return {
                    "id": record.id,
                    "branch": record.branch,
                    "applicable": applicable,
                    "stat": stat,
                    "changed_files": record.changed_files,
                    "out_of_scope_files": record.out_of_scope_files,
                    "conflicts": conflicts,
                    "diff_preview": preview_diff,
                    "truncated": truncated,
                    "next_action": (
                        f'可安全执行 worktree_apply(worktree_id="{record.id}")'
                        if applicable
                        else "先处理冲突文件后再应用"
                    ),
                }
            if _cancel_event is not None and _cancel_event.is_set():
                raise WorktreeError(
                    ERR_BAD_STATE,
                    "apply 在写入开始前已被取消，主工作区未修改",
                    data={"id": record.id, "cancelled": True},
                )
            main_head = (
                repo.run("rev-parse", "--verify", "-q", "HEAD", check=False, isolate=True).strip()
                or None
            )
            if not diff.strip():
                record.applied_main_head = main_head
                composition = self._run_composition_check(
                    record,
                    repo,
                    verify_command=verify_command,
                    timeout_seconds=verify_timeout_seconds,
                    checkpoint_info=record.applied_checkpoint,
                    before_head=main_head,
                    verify_executor=verify_executor,
                )
                record.composition_check = composition.to_dict()
                record.verification_state = _verification_state_of(composition)
                comp_ok = _composition_ok(composition)
                record.state = "merged" if comp_ok else "verify_failed"
                cleaned = False
                if (
                    cleanup
                    and _can_cleanup_after_apply(composition)
                    and not (_cancel_event is not None and _cancel_event.is_set())
                ):
                    self._remove_git_objects(record, keep_branch=False)
                    cleaned = True
                self._save(record)
                next_action = _composition_next_action(composition)
                return {
                    "id": record.id,
                    "branch": record.branch,
                    "applied": True,
                    "ok": comp_ok,
                    "verification_state": record.verification_state,
                    "stat": "",
                    "changed_files": [],
                    "applied_checkpoint": record.applied_checkpoint,
                    "applied_main_head": record.applied_main_head,
                    "cleaned": cleaned,
                    "composition_check": record.composition_check,
                    "next_action": next_action,
                }
            if not applicable:
                record.state = "conflict"
                record.last_error = stderr or "git apply --check 失败"
                self._save(record)
                raise WorktreeError(
                    ERR_CONFLICT,
                    "与主工作区存在冲突，未修改主工作区",
                    next_action="用 branch_send 通知作者基于最新改动重试，或检查 worktree_diff",
                    data={"id": record.id, "conflicts": conflicts, "detail": stderr},
                )
            # 真正应用前自动拍唯一 operation_id checkpoint，默认 fail-closed
            prev_state = record.state
            operation_id = uuid.uuid4().hex[:12]
            record.state = "merging"
            self._save(record)
            checkpoint_info: dict[str, Any] | None = None
            try:
                cp = create_checkpoint(
                    repo.root, f"{session_id}-{operation_id}", 0, f"pre-apply {record.id}"
                )
                if cp is not None:
                    checkpoint_info = {
                        "ref": cp.ref,
                        "commit": cp.commit,
                        "label": cp.label,
                        "operation_id": operation_id,
                    }
            except GitStateError as exc:
                if not allow_no_checkpoint:
                    record.state = prev_state
                    record.last_error = f"创建 checkpoint 失败：{exc}"
                    self._save(record)
                    raise WorktreeError(
                        ERR_CHECKPOINT_FAILED,
                        f"合入前创建 checkpoint 失败，已中止写入主工作区：{exc}",
                        next_action="检查仓库状态或磁盘空间后重试，不会在无 checkpoint 保护下写入",
                        data={"id": record.id, "operation_id": operation_id, "applied": False},
                    ) from exc
                checkpoint_info = None
            if checkpoint_info is None and not allow_no_checkpoint:
                record.state = prev_state
                record.last_error = "未能创建合入前 checkpoint"
                self._save(record)
                raise WorktreeError(
                    ERR_CHECKPOINT_FAILED,
                    "合入前未能创建 checkpoint，已中止写入主工作区",
                    next_action="确认工作区处于有效 git 仓库后重试",
                    data={"id": record.id, "operation_id": operation_id, "applied": False},
                )

            # 真实补丁范围（包括 rename 的源与目标），而不是可能过期的登记列表。
            changed_paths = [
                path
                for path in repo.run(
                    "diff",
                    "--name-only",
                    "--no-renames",
                    "-z",
                    record.base_commit,
                    record.branch,
                    "--",
                    isolate=True,
                ).split("\0")
                if path
            ]
            before_fingerprints = _snapshot_paths(repo.root, changed_paths)
            before_index = repo.run("ls-files", "--stage", "-z", isolate=True)
            # 在写入前持久化恢复凭据；突然退出时保留 checkpoint 与 merging 状态。
            record.applied_checkpoint = checkpoint_info
            record.applied_main_head = main_head
            self._save(record)
            if _cancel_event is not None and _cancel_event.is_set():
                record.state = prev_state
                self._save(record)
                raise WorktreeError(
                    ERR_BAD_STATE,
                    "apply 在写入前已取消",
                    data={"id": record.id, "cancelled": True},
                )
            try:
                repo.run(
                    "apply",
                    "--whitespace=nowarn",
                    env={"LC_ALL": "C"},
                    input_text=diff,
                )
            except GitStateError as exc:
                residual_paths = _unsettled_apply_paths(repo, before_fingerprints)
                try:
                    index_unchanged = (
                        repo.run("ls-files", "--stage", "-z", isolate=True) == before_index
                    )
                except GitStateError:
                    index_unchanged = False
                rollback_ok = not residual_paths and index_unchanged
                record.state = "conflict" if rollback_ok else "recovery_required"
                record.last_error = str(exc)
                record.applied_checkpoint = checkpoint_info
                self._save(record)
                raise WorktreeError(
                    ERR_CONFLICT,
                    f"应用 patch 失败：{exc}",
                    next_action=(
                        "检查冲突文件后重试"
                        if rollback_ok
                        else "工作区或暂存区存在不确定变化，已保留现场，请按 checkpoint 人工核对"
                    ),
                    data={
                        "id": record.id,
                        "conflicts": _extract_conflicts(str(exc)),
                        "checkpoint": checkpoint_info,
                        "rollback_ok": rollback_ok,
                        "residual_paths": residual_paths,
                        "index_unchanged": index_unchanged,
                        "recovery_required": not rollback_ok,
                    },
                ) from exc

            record.applied_checkpoint = checkpoint_info
            record.applied_main_head = main_head
            record.last_error = None
            composition = self._run_composition_check(
                record,
                repo,
                verify_command=verify_command,
                timeout_seconds=verify_timeout_seconds,
                checkpoint_info=checkpoint_info,
                before_head=main_head,
                verify_executor=verify_executor,
            )
            record.composition_check = composition.to_dict()
            record.verification_state = _verification_state_of(composition)
            comp_ok = _composition_ok(composition)
            record.state = "merged" if comp_ok else "verify_failed"
            cleaned = False
            if (
                cleanup
                and _can_cleanup_after_apply(composition)
                and not (_cancel_event is not None and _cancel_event.is_set())
            ):
                self._remove_git_objects(record, keep_branch=False)
                cleaned = True
            self._save(record)
            next_action = _composition_next_action(composition)
            if next_action is None and not cleaned:
                next_action = (
                    f'确认无误后可 worktree_rm(worktree_id="{record.id}", force=true) 清理'
                )
            return {
                "id": record.id,
                "branch": record.branch,
                "applied": True,
                "ok": comp_ok,
                "verification_state": record.verification_state,
                "stat": stat,
                "changed_files": record.changed_files,
                "applied_checkpoint": checkpoint_info,
                "applied_main_head": record.applied_main_head,
                "cleaned": cleaned,
                "composition_check": record.composition_check,
                "next_action": next_action,
            }

    def _run_composition_check(
        self,
        record: WorktreeRecord,
        repo: Repo,
        *,
        verify_command: str | None,
        timeout_seconds: int | None,
        checkpoint_info: dict[str, Any] | None,
        before_head: str | None,
        verify_executor: Callable[[list[str], Path, float], RawExecution] | None = None,
    ) -> CompositionCheckResult:
        """合入后组合验证：统一经 SandboxedRunner 执行，未配置命令时返回提醒。"""
        checkpoint_ref = str(checkpoint_info.get("ref")) if checkpoint_info else None
        shared_hits = _shared_layer_hits(repo.root, list(record.changed_files))
        merged_count = sum(1 for rec in self._all_records() if rec.state == "merged")
        after_head = (
            repo.run("rev-parse", "--verify", "-q", "HEAD", check=False, isolate=True).strip()
            or None
        )
        dirty_out = repo.run("status", "--porcelain", check=False, isolate=True)
        dirty = bool((dirty_out or "").strip())
        command = (verify_command or "").strip()
        if not command:
            return CompositionCheckResult(
                attempted=False,
                status=None,
                checkpoint=checkpoint_ref,
                reason=_composition_reminder(shared_hits, merged_count),
                worktrees=(record.id,),
                before_head=before_head,
                after_head=after_head,
                shared_layer_hits=tuple(shared_hits),
                dirty=dirty,
            )
        argv = _composition_argv(command)
        timeout = clamp_timeout(
            timeout_seconds if timeout_seconds is not None else DEFAULT_COMPOSITION_TIMEOUT_SECONDS
        )
        before_snapshot = compute_snapshot(repo.root)
        if verify_executor is not None:
            completed: RawExecution = verify_executor(argv, repo.root, float(timeout))
        else:
            # 无可信调用者注入的逐调用策略，不能自行创造默认执行权限。
            completed = RawExecution(
                argv=list(argv),
                cwd=str(repo.root),
                denied=True,
                error="未提供受控组合验证执行器，检查未执行。",
            )
        after_snapshot = compute_snapshot(repo.root)
        snapshot_changed = before_snapshot != after_snapshot
        parts = [p for p in (completed.stdout, completed.stderr, completed.error) if p]
        output = "\n".join(parts)
        evidence_ref: str | None = None
        if output:
            with contextlib.suppress(OSError):
                evidence_ref = save_evidence(output)
        masked = detect_masked_verify_failure(command, output)
        if completed.cancelled:
            status = VerificationStatus.CANCELLED
        elif completed.denied:
            status = VerificationStatus.DENIED
        elif completed.missing:
            status = VerificationStatus.TOOL_MISSING
        elif completed.timed_out:
            status = VerificationStatus.TIMED_OUT
        elif snapshot_changed:
            status = VerificationStatus.UNKNOWN
        elif completed.exit_code == 0 and masked is None and not completed.error:
            status = VerificationStatus.PASSED
        else:
            status = VerificationStatus.FAILED
        if status is VerificationStatus.UNKNOWN and snapshot_changed:
            reason: str | None = "验证期间工作区输入发生变化，结论未知，不生成通过证据"
        elif masked:
            reason = f"掩码失败：{masked}"
        elif status is VerificationStatus.PASSED:
            reason = None
        elif completed.error:
            reason = completed.error
        else:
            reason = (
                f"退出码 {completed.exit_code}" if completed.exit_code is not None else "执行失败"
            )
        return CompositionCheckResult(
            attempted=True,
            status=status.value,
            command=tuple(argv),
            report_id=new_report_id(),
            checkpoint=checkpoint_ref,
            reason=reason,
            exit_code=completed.exit_code,
            duration_ms=completed.duration_ms,
            evidence_ref=evidence_ref,
            worktrees=(record.id,),
            before_head=before_head,
            after_head=after_head,
            shared_layer_hits=tuple(shared_hits),
            dirty=dirty,
        )

    def _remove_git_objects(self, record: WorktreeRecord, *, keep_branch: bool) -> None:
        self._assert_record_path(record)
        repo = self._find_repo_optional()
        if repo is None:
            return
        wt_path = Path(record.path)
        if wt_path.exists():
            repo.run("worktree", "remove", "--force", str(wt_path), check=False)
        if wt_path.exists():
            shutil.rmtree(wt_path, ignore_errors=True)
        repo.run("worktree", "prune", check=False)
        if not keep_branch and self._branch_exists(repo, record.branch):
            repo.run("branch", "-D", record.branch, check=False)

    def rm(self, ref: str, *, force: bool = False, keep_branch: bool = False) -> dict[str, Any]:
        with self._workspace_apply_lock(self._require_repo()):
            return self._rm_locked(ref, force=force, keep_branch=keep_branch)

    def _rm_locked(self, ref: str, *, force: bool, keep_branch: bool) -> dict[str, Any]:
        record = self.resolve(ref)
        self._assert_record_path(record)
        self._assert_writer_idle(record.id)
        if record.state in ("pending_settlement", "recovery_required", "merging"):
            raise WorktreeError(
                ERR_BAD_STATE, "存在待结算写者，禁止删除 worktree（包括 force）",
                next_action="人工核对现场后执行恢复",
            )
        if record.state in ("committed", "conflict") and not force:
            raise WorktreeError(
                ERR_HAS_CHANGES,
                f"worktree {record.id} 处于 {record.state} 状态且含有未合并改动，拒绝直接删除",
                next_action="先执行 worktree_diff 或 worktree_apply；确认丢弃再传 force=true",
                data={
                    "id": record.id,
                    "state": record.state,
                    "changed_files": record.changed_files,
                },
            )
        self._remove_git_objects(record, keep_branch=keep_branch)
        record.state = "discarded"
        record.last_error = "removed"
        self._save(record)
        return {
            "id": record.id,
            "removed": True,
            "keep_branch": keep_branch,
            "branch": record.branch,
        }

    def prune(self, *, dry_run: bool = False) -> dict[str, Any]:
        """对账 ``git worktree list --porcelain`` 与 ``.xsgent/worktrees/*.json``。"""
        repo = self._require_repo()
        with self._workspace_apply_lock(repo):
            return self._prune_locked(repo, dry_run=dry_run)

    def _prune_locked(self, repo: Repo, *, dry_run: bool) -> dict[str, Any]:
        entries = list_git_worktrees(repo)
        registered_paths: set[str] = set()
        for entry in entries:
            raw_path = entry.get("worktree")
            if raw_path:
                registered_paths.add(str(Path(raw_path).resolve()))
        records = self._all_records()
        actions: list[dict[str, Any]] = []
        known_dirs: set[str] = set()
        for rec in records:
            wt_path = Path(rec.path).resolve()
            known_dirs.add(str(wt_path))
            if rec.state in ("pending_settlement", "recovery_required", "merging"):
                continue
            try:
                self._assert_record_path(rec)
                self._assert_writer_idle(rec.id)
            except WorktreeError:
                continue
            dir_exists = wt_path.is_dir()
            branch_exists = self._branch_exists(repo, rec.branch)
            in_git = str(wt_path) in registered_paths
            reason: str | None = None
            if rec.state in ("discarded", "merged"):
                if dir_exists or branch_exists or in_git:
                    reason = f"clean_{rec.state}_residue"
                else:
                    reason = f"remove_{rec.state}_meta"
            elif rec.state == "broken":
                reason = "remove_broken"
            elif not dir_exists and not branch_exists:
                reason = "missing_dir_and_branch"
            elif not dir_exists or not in_git:
                reason = "broken_mark"
            if reason is None:
                continue
            actions.append({"id": rec.id, "state": rec.state, "reason": reason})
            if not dry_run:
                if reason == "broken_mark":
                    rec.state = "broken"
                    rec.last_error = "工作树目录或 git 登记失联"
                    self._save(rec)
                else:
                    self._remove_git_objects(rec, keep_branch=False)
                    with contextlib.suppress(OSError):
                        self.meta_path(rec.id).unlink(missing_ok=True)
        # 扫描 .xsgent/worktrees/ 下无元文件的孤儿目录
        if self.base_dir.is_dir():
            for child in sorted(self.base_dir.iterdir()):
                if not child.is_dir():
                    continue
                resolved = str(child.resolve())
                if resolved in known_dirs or self.meta_path(child.name).exists():
                    continue
                try:
                    self._assert_writer_idle(child.name)
                except WorktreeError:
                    continue
                actions.append({"id": child.name, "state": "orphan", "reason": "orphan_dir"})
                if not dry_run:
                    repo.run("worktree", "remove", "--force", str(child), check=False)
                    if child.exists():
                        shutil.rmtree(child, ignore_errors=True)
        if not dry_run:
            repo.run("worktree", "prune", check=False)
        return {"dry_run": dry_run, "actions": actions, "count": len(actions)}


# ---- 模型工具（正交小工具，参数扁平） ------------------------------------------------


class WorktreeListArgs(BaseModel):
    all: bool = Field(default=False, description="true 时包含已 merged/discarded 的历史记录")


class WorktreeIdArgs(BaseModel):
    worktree_id: str = Field(description="worktree ID、task_id、label 或 child_id（自动解析）")


class WorktreeDiffArgs(BaseModel):
    worktree_id: str = Field(description="worktree ID、task_id、label 或 child_id")
    stat_only: bool = Field(default=False, description="true 时仅返回文件变更统计")
    max_bytes: int = Field(default=_DEFAULT_MAX_DIFF_BYTES, ge=256, le=200_000)


class WorktreeApplyArgs(BaseModel):
    worktree_id: str = Field(description="worktree ID、task_id、label 或 child_id")
    check_only: bool = Field(
        default=False, description="true 时仅做冲突预检并预览 diff，不修改主工作区"
    )
    cleanup: bool = Field(default=False, description="true 时合并成功后自动清理目录与分支")
    verify_command: str | None = Field(
        default=None,
        description=(
            "可选：合入成功后执行的组合验证命令（未给出时使用配置 worktree_post_apply_cmd）"
        ),
    )


class WorktreeRmArgs(BaseModel):
    worktree_id: str = Field(description="worktree ID、task_id、label 或 child_id")
    force: bool = Field(default=False, description="true 时允许删除仍有未合并改动的 worktree")
    keep_branch: bool = Field(default=False, description="true 时保留 git 分支")


def _format_worktree_list(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "没有 worktree 记录。"
    lines: list[str] = []
    for r in rows:
        task = f" task={r['task_id']}" if r.get("task_id") else ""
        ov = " [OVERLAP]" if r.get("overlaps") else ""
        oos = f" [越界:{r['out_of_scope_count']}]" if r.get("out_of_scope_count") else ""
        lines.append(
            f"- {r['id']} [{r['state']}] {r['branch']}{task} "
            f"files={r['changed_count']} +{r['lines_added']}/-{r['lines_deleted']}{oos}{ov}"
        )
    return "\n".join(lines)


async def apply_worktree_with_policy(
    store: WorktreeStore,
    worktree_id: str,
    context: ToolContext,
    *,
    check_only: bool = False,
    cleanup: bool = False,
    session_id: str = "worktree-apply",
    verify_command: str | None = None,
) -> dict[str, Any]:
    """同一逐调用权限策略覆盖 registry / Agent 合入后的组合验证。"""
    if context.effective_policy.mode is SandboxMode.READ_ONLY and not check_only:
        raise ToolError("只读模式不能应用 worktree 改动，可先使用 check_only=true")
    loop = asyncio.get_running_loop()
    lock = threading.Lock()
    cancelled = False
    cancel_event = threading.Event()
    pending: Future[RawExecution] | None = None

    def run_verified(argv: list[str], root: Path, timeout_seconds: float) -> RawExecution:
        nonlocal pending
        if root.resolve() != context.root.resolve():
            return RawExecution(
                argv=argv,
                cwd=str(root),
                denied=True,
                error="验证工作区与授权范围不一致。",
            )
        spec = ExecSpec(
            name="worktree_verify",
            source="worktree_apply",
            argv=argv,
            timeout_seconds=timeout_seconds,
        )
        with lock:
            if cancelled:
                return RawExecution(argv=argv, cwd=str(root), cancelled=True, error="检查已取消。")
            pending = asyncio.run_coroutine_threadsafe(SandboxedRunner().run(spec, context), loop)
            current = pending
        try:
            return current.result()
        except FutureCancelledError:
            return RawExecution(argv=argv, cwd=str(root), cancelled=True, error="检查已取消。")
        except Exception as exc:
            return RawExecution(argv=argv, cwd=str(root), error=f"组合验证执行失败：{exc}")
        finally:
            with lock:
                pending = None

    worker = asyncio.create_task(
        asyncio.to_thread(
            store.apply,
            worktree_id,
            check_only=check_only,
            cleanup=cleanup,
            session_id=session_id,
            verify_command=verify_command,
            verify_executor=run_verified,
            _cancel_event=cancel_event,
        )
    )
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        cancel_event.set()
        with lock:
            cancelled = True
            if pending is not None:
                pending.cancel()
        # 后台 Git 不会被取消，重复取消也须等状态结算、锁释放。
        with contextlib.suppress(Exception):
            await await_settled_worker(worker)
        raise


def register_worktree_tools(registry: ToolRegistry, *, include_mutating: bool = True) -> None:
    """向工具注册表注册一等 worktree 正交小工具。"""
    store = WorktreeStore(registry.root)

    async def worktree_list(args: WorktreeListArgs, context: ToolContext) -> str:
        del context
        rows = await asyncio.to_thread(store.list, include_all=args.all)
        return _format_worktree_list(rows)

    async def worktree_status(args: WorktreeIdArgs, context: ToolContext) -> str:
        del context
        try:
            data = await asyncio.to_thread(store.status, args.worktree_id)
        except WorktreeError as exc:
            raise ToolError(exc.to_tool_message()) from exc
        return json.dumps(data, ensure_ascii=False, indent=2)

    async def worktree_diff(args: WorktreeDiffArgs, context: ToolContext) -> str:
        del context
        try:
            data = await asyncio.to_thread(
                store.diff,
                args.worktree_id,
                stat_only=args.stat_only,
                max_bytes=args.max_bytes,
            )
        except WorktreeError as exc:
            raise ToolError(exc.to_tool_message()) from exc
        parts = [f"worktree {data['id']} ({data['state']}) {data['branch']}"]
        if data["stat"]:
            parts.append(data["stat"])
        if data["out_of_scope_files"]:
            parts.append(f"⚠ 越界文件：{', '.join(data['out_of_scope_files'])}")
        if data["diff"]:
            parts.append(data["diff"])
        if data["truncated"]:
            parts.append(f"[已截断] {data['next_action']}")
        return "\n\n".join(parts)

    async def worktree_apply(args: WorktreeApplyArgs, context: ToolContext) -> str:
        try:
            data = await apply_worktree_with_policy(
                store,
                args.worktree_id,
                context,
                check_only=args.check_only,
                cleanup=args.cleanup,
                verify_command=args.verify_command,
            )
        except WorktreeError as exc:
            raise ToolError(exc.to_tool_message()) from exc
        return json.dumps(data, ensure_ascii=False, indent=2)

    async def worktree_rm(args: WorktreeRmArgs, context: ToolContext) -> str:
        if context.effective_policy.mode is SandboxMode.READ_ONLY:
            raise ToolError("只读模式不能删除 worktree")
        try:
            data = await run_thread_settled(
                store.rm,
                args.worktree_id,
                force=args.force,
                keep_branch=args.keep_branch,
            )
        except WorktreeError as exc:
            raise ToolError(exc.to_tool_message()) from exc
        return json.dumps(data, ensure_ascii=False, indent=2)

    registry.register(
        Tool(
            "worktree_list",
            "列出 xsgent 管理的 git worktree（含状态、任务绑定、改动文件数、重叠标记）。只读。",
            WorktreeListArgs,
            worktree_list,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            "worktree_status",
            "查看单个 worktree 详情：改动文件、越界文件、与主工作区/兄弟树的重叠及可合并性。只读。",
            WorktreeIdArgs,
            worktree_status,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            "worktree_diff",
            "查看 worktree 相对 base_commit 的统计和受限截断 diff。只读。",
            WorktreeDiffArgs,
            worktree_diff,
            read_only=True,
        )
    )
    if include_mutating:
        registry.register(
            Tool(
                "worktree_apply",
                "预检并把已提交的 worktree 改动应用回主工作区"
                "（自动拍 checkpoint；check_only=true 仅预检）。",
                WorktreeApplyArgs,
                worktree_apply,
            )
        )
        registry.register(
            Tool(
                "worktree_rm",
                "删除指定的 worktree（有未合并改动默认拒绝，防止误删）。",
                WorktreeRmArgs,
                worktree_rm,
            )
        )


def worktree_tool_schemas(*, include_mutating: bool = True) -> list[dict[str, Any]]:
    """返回 worktree_* 工具的 schema（用于测试或按需拼装）。"""
    defs: list[tuple[str, str, type[BaseModel]]] = [
        (
            "worktree_list",
            "列出 xsgent 管理的 git worktree（含状态、任务绑定、改动文件数、重叠标记）。只读。",
            WorktreeListArgs,
        ),
        (
            "worktree_status",
            "查看单个 worktree 详情：改动文件、越界文件、与主工作区/兄弟树的重叠及可合并性。只读。",
            WorktreeIdArgs,
        ),
        (
            "worktree_diff",
            "查看 worktree 相对 base_commit 的统计和受限截断 diff。只读。",
            WorktreeDiffArgs,
        ),
    ]
    if include_mutating:
        defs.extend(
            [
                (
                    "worktree_apply",
                    "预检并把已提交的 worktree 改动应用回主工作区"
                    "（自动拍 checkpoint；check_only=true 仅预检）。",
                    WorktreeApplyArgs,
                ),
                (
                    "worktree_rm",
                    "删除指定的 worktree（有未合并改动默认拒绝，防止误删）。",
                    WorktreeRmArgs,
                ),
            ]
        )
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": desc,
                "parameters": model.model_json_schema(),
            },
        }
        for name, desc, model in defs
    ]


format_worktree_list = _format_worktree_list
