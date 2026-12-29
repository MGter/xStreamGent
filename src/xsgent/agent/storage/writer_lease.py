"""跨进程写者租约、fencing 代际、崩溃恢复与交付前四重一致性门禁（0042 R1–R3）。

设计约束：
- 所有租约读写在 ``hold_io_lock`` 短锁内完成，避免在持锁期间执行模型调用或长 Git 命令。
- 心跳（``heartbeat_at``）仅用于诊断展示，绝不以 TTL/心跳过期自动回收写者所有权。
- 无法验证退出状态的远端/脱离进程一律 fail-closed 保持 ``pending_settlement``。
- 交付前必须通过四重一致性复核（候选/任务集/验收摘要、目标 HEAD/工作区、无不明写者、
  先持久化 delivering intent 再改写 Git），崩溃恢复严格依据实际 Git HEAD 事实结算。
"""

from __future__ import annotations

import json
import os
import socket
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.storage.locks import hold_io_lock

LEASE_SCHEMA_VERSION = 1
DEFAULT_HEARTBEAT_STALE_SECONDS = 30.0

LeasePhase = Literal[
    "prepared",
    "running",
    "draining",
    "settled",
    "verified",
    "delivered",
    "pending_settlement",
    "recovery_required",
]

_ACTIVE_PHASES: frozenset[str] = frozenset({"prepared", "running", "draining"})
_BLOCKING_PHASES: frozenset[str] = frozenset(
    {"prepared", "running", "draining", "pending_settlement", "recovery_required"}
)
_TERMINAL_PHASES: frozenset[str] = frozenset({"settled", "verified", "delivered"})


class WriterLeaseError(RuntimeError):
    """写者租约与恢复流程的基础异常。"""


class WorktreeBusyError(WriterLeaseError):
    """目标 worktree 已被其他活跃或待结算写者占用。"""

    def __init__(
        self,
        message: str,
        *,
        worktree_id: str,
        owner_instance_id: str,
        run_id: str,
        durable_operation_id: str,
        fencing_generation: int,
        phase: str,
    ) -> None:
        super().__init__(message)
        self.worktree_id = worktree_id
        self.owner_instance_id = owner_instance_id
        self.run_id = run_id
        self.durable_operation_id = durable_operation_id
        self.fencing_generation = fencing_generation
        self.phase = phase


class WriterFenceError(WriterLeaseError):
    """旧代际写者（stale generation）尝试回写状态，fail-closed 拒绝。"""

    def __init__(
        self,
        message: str,
        *,
        worktree_id: str,
        expected_generation: int,
        actual_generation: int,
    ) -> None:
        super().__init__(message)
        self.worktree_id = worktree_id
        self.expected_generation = expected_generation
        self.actual_generation = actual_generation


class SettlementReconcileError(WriterLeaseError):
    """人工核验或恢复前置条件不满足，拒绝推进状态。"""


class DeliveryConsistencyError(WriterLeaseError):
    """交付前四重一致性复核失败，阻断交付。"""

    def __init__(self, message: str, *, reasons: Sequence[str]) -> None:
        super().__init__(message)
        self.reasons = tuple(reasons)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _safe_scope_name(scope_id: str) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in ("-", "_", ".")) else "_" for ch in scope_id)
    cleaned = cleaned.strip("._")
    if not cleaned or ".." in scope_id or "/" in scope_id or "\\" in scope_id:
        raise WriterLeaseError(f"非法租约作用域标识：{scope_id!r}")
    return cleaned


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".lease-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        if os.name == "posix":
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class WriterLeaseRecord:
    """持久化写者租约记录（R1/R2）。"""

    repo_id: str
    worktree_id: str
    session_id: str
    branch_id: str
    run_id: str
    owner_instance_id: str
    durable_operation_id: str
    fencing_generation: int
    phase: LeasePhase
    base_commit: str
    owner_host: str = ""
    owner_pid: int | None = None
    known_child_pids: tuple[int, ...] = ()
    acquired_at: str = ""
    heartbeat_at: str = ""
    updated_at: str = ""
    recovery_reason: str = ""
    verified_rev: str | None = None
    schema_version: int = LEASE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_id": self.repo_id,
            "worktree_id": self.worktree_id,
            "session_id": self.session_id,
            "branch_id": self.branch_id,
            "run_id": self.run_id,
            "owner_instance_id": self.owner_instance_id,
            "owner_host": self.owner_host,
            "owner_pid": self.owner_pid,
            "durable_operation_id": self.durable_operation_id,
            "fencing_generation": self.fencing_generation,
            "phase": self.phase,
            "base_commit": self.base_commit,
            "known_child_pids": list(self.known_child_pids),
            "acquired_at": self.acquired_at,
            "heartbeat_at": self.heartbeat_at,
            "updated_at": self.updated_at,
            "recovery_reason": self.recovery_reason,
            "verified_rev": self.verified_rev,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WriterLeaseRecord:
        version = data.get("schema_version")
        if version != LEASE_SCHEMA_VERSION:
            raise WriterLeaseError(f"不支持的租约 schema 版本：{version!r}")
        phase = str(data.get("phase", ""))
        if phase not in (
            "prepared",
            "running",
            "draining",
            "settled",
            "verified",
            "delivered",
            "pending_settlement",
            "recovery_required",
        ):
            raise WriterLeaseError(f"非法租约阶段：{phase!r}")
        raw_children = data.get("known_child_pids") or []
        child_pids = tuple(int(pid) for pid in raw_children if isinstance(pid, int))
        raw_pid = data.get("owner_pid")
        owner_pid = int(raw_pid) if isinstance(raw_pid, int) else None
        verified_rev = data.get("verified_rev")
        return cls(
            repo_id=str(data["repo_id"]),
            worktree_id=str(data["worktree_id"]),
            session_id=str(data["session_id"]),
            branch_id=str(data["branch_id"]),
            run_id=str(data["run_id"]),
            owner_instance_id=str(data["owner_instance_id"]),
            owner_host=str(data.get("owner_host") or ""),
            owner_pid=owner_pid,
            durable_operation_id=str(data["durable_operation_id"]),
            fencing_generation=int(data["fencing_generation"]),
            phase=phase,  # type: ignore[arg-type]
            base_commit=str(data.get("base_commit") or ""),
            known_child_pids=child_pids,
            acquired_at=str(data.get("acquired_at") or ""),
            heartbeat_at=str(data.get("heartbeat_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            recovery_reason=str(data.get("recovery_reason") or ""),
            verified_rev=str(verified_rev) if isinstance(verified_rev, str) else None,
            schema_version=LEASE_SCHEMA_VERSION,
        )


def is_heartbeat_stale(
    record: WriterLeaseRecord,
    *,
    now: datetime | None = None,
    threshold_seconds: float = DEFAULT_HEARTBEAT_STALE_SECONDS,
) -> bool:
    """仅用于诊断展示心跳是否超时；严禁据此自动回收写者所有权。"""
    hb = _parse_iso(record.heartbeat_at)
    if hb is None:
        return True
    ref = now or datetime.now(UTC)
    return (ref - hb).total_seconds() > threshold_seconds


class WriterLeaseManager:
    """跨进程 worktree 写者所有权与 fencing 管理器（R1/R2）。"""

    def __init__(self, metadata_root: Path, *, host_id: str | None = None) -> None:
        self._root = metadata_root.resolve()
        self._leases_dir = self._root / ".leases"
        self._lock_path = self._leases_dir / ".leases.lock"
        self._host_id = host_id or socket.gethostname()

    @property
    def leases_dir(self) -> Path:
        return self._leases_dir

    def _lease_path(self, worktree_id: str) -> Path:
        safe = _safe_scope_name(worktree_id)
        if self._leases_dir.is_symlink() or self._lock_path.is_symlink():
            raise WriterLeaseError("租约目录或锁不得为符号链接")
        raw = self._leases_dir / f"{safe}.json"
        candidate = raw.resolve()
        leases_resolved = self._leases_dir.resolve()
        if raw.is_symlink() or candidate.parent != leases_resolved:
            raise WriterLeaseError(f"租约路径越界：{worktree_id!r}")
        return candidate

    def _read_unlocked(self, path: Path) -> WriterLeaseRecord | None:
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WriterLeaseError(f"租约元数据损坏（{path.name}）：{exc}") from exc
        if not isinstance(raw, Mapping):
            raise WriterLeaseError(f"租约元数据格式非法（{path.name}）")
        try:
            record = WriterLeaseRecord.from_dict(raw)
            if record.fencing_generation < 1 or _safe_scope_name(record.worktree_id) != path.stem:
                raise ValueError("租约身份或代际不符")
            return record
        except (ValueError, TypeError, KeyError) as exc:
            raise WriterLeaseError(f"租约元数据字段损坏（{path.name}）") from exc

    def get(self, worktree_id: str) -> WriterLeaseRecord | None:
        path = self._lease_path(worktree_id)
        with hold_io_lock(self._lock_path, exclusive=False, blocking=True) as locked:
            if not locked:
                raise WriterLeaseError("无法获取租约目录锁")
            return self._read_unlocked(path)

    def acquire(
        self,
        *,
        repo_id: str,
        worktree_id: str,
        session_id: str,
        branch_id: str,
        run_id: str,
        owner_instance_id: str,
        durable_operation_id: str,
        base_commit: str,
        owner_pid: int | None = None,
    ) -> WriterLeaseRecord:
        """在启动任何写操作前持久登记 prepared 意图并取得单调递增的 fencing generation。"""
        path = self._lease_path(worktree_id)
        with hold_io_lock(self._lock_path, exclusive=True, blocking=True) as locked:
            if not locked:
                raise WriterLeaseError("无法获取租约目录独占锁")
            existing = self._read_unlocked(path)
            prev_gen = 0
            if existing is not None:
                prev_gen = existing.fencing_generation
                if existing.phase in _BLOCKING_PHASES:
                    raise WorktreeBusyError(
                        f"worktree {worktree_id!r} 已被写者 {existing.owner_instance_id} "
                        f"（run={existing.run_id}, phase={existing.phase}）占用，请先核查或恢复。",
                        worktree_id=worktree_id,
                        owner_instance_id=existing.owner_instance_id,
                        run_id=existing.run_id,
                        durable_operation_id=existing.durable_operation_id,
                        fencing_generation=existing.fencing_generation,
                        phase=existing.phase,
                    )
            now_iso = _utc_now_iso()
            record = WriterLeaseRecord(
                repo_id=repo_id,
                worktree_id=worktree_id,
                session_id=session_id,
                branch_id=branch_id,
                run_id=run_id,
                owner_instance_id=owner_instance_id,
                owner_host=self._host_id,
                owner_pid=os.getpid() if owner_pid is None else owner_pid,
                durable_operation_id=durable_operation_id,
                fencing_generation=prev_gen + 1,
                phase="prepared",
                base_commit=base_commit,
                known_child_pids=(),
                acquired_at=now_iso,
                heartbeat_at=now_iso,
                updated_at=now_iso,
                recovery_reason="",
                verified_rev=None,
            )
            _atomic_write_json(path, record.to_dict())
            return record

    def transition_phase(
        self,
        worktree_id: str,
        *,
        fencing_generation: int,
        new_phase: LeasePhase,
        known_child_pids: Sequence[int] | None = None,
        recovery_reason: str | None = None,
        verified_rev: str | None = None,
    ) -> WriterLeaseRecord:
        """带 fencing 代际校验的状态迁移；旧代际回调一律 fail-closed 拒绝。"""
        path = self._lease_path(worktree_id)
        with hold_io_lock(self._lock_path, exclusive=True, blocking=True) as locked:
            if not locked:
                raise WriterLeaseError("无法获取租约目录独占锁")
            current = self._read_unlocked(path)
            if current is None:
                raise WriterFenceError(
                    f"worktree {worktree_id!r} 不存在有效租约",
                    worktree_id=worktree_id,
                    expected_generation=fencing_generation,
                    actual_generation=0,
                )
            if current.fencing_generation != fencing_generation:
                raise WriterFenceError(
                    f"stale writer rejected for {worktree_id!r}: "
                    f"got gen={fencing_generation}, current gen={current.fencing_generation}",
                    worktree_id=worktree_id,
                    expected_generation=fencing_generation,
                    actual_generation=current.fencing_generation,
                )
            if (
                current.phase in ("pending_settlement", "recovery_required")
                and new_phase not in ("pending_settlement", "recovery_required")
            ):
                raise SettlementReconcileError(
                    f"worktree {worktree_id!r} 处于 {current.phase}，禁止直接跃迁为 {new_phase}"
                )
            now_iso = _utc_now_iso()
            updated = WriterLeaseRecord(
                repo_id=current.repo_id,
                worktree_id=current.worktree_id,
                session_id=current.session_id,
                branch_id=current.branch_id,
                run_id=current.run_id,
                owner_instance_id=current.owner_instance_id,
                owner_host=current.owner_host,
                owner_pid=current.owner_pid,
                durable_operation_id=current.durable_operation_id,
                fencing_generation=current.fencing_generation,
                phase=new_phase,
                base_commit=current.base_commit,
                known_child_pids=(
                    tuple(int(p) for p in known_child_pids)
                    if known_child_pids is not None
                    else current.known_child_pids
                ),
                acquired_at=current.acquired_at,
                heartbeat_at=now_iso,
                updated_at=now_iso,
                recovery_reason=(
                    recovery_reason if recovery_reason is not None else current.recovery_reason
                ),
                verified_rev=verified_rev if verified_rev is not None else current.verified_rev,
            )
            _atomic_write_json(path, updated.to_dict())
            return updated

    def heartbeat(self, worktree_id: str, *, fencing_generation: int) -> WriterLeaseRecord:
        """刷新诊断心跳；仅匹配当前 fencing generation 时更新。"""
        path = self._lease_path(worktree_id)
        with hold_io_lock(self._lock_path, exclusive=True, blocking=True) as locked:
            if not locked:
                raise WriterLeaseError("无法获取租约目录锁")
            current = self._read_unlocked(path)
            if current is None or current.fencing_generation != fencing_generation:
                raise WriterFenceError(
                    f"心跳代际不匹配：{worktree_id!r}",
                    worktree_id=worktree_id,
                    expected_generation=fencing_generation,
                    actual_generation=current.fencing_generation if current else 0,
                )
            now_iso = _utc_now_iso()
            updated = WriterLeaseRecord(
                **{
                    **current.to_dict(),
                    "known_child_pids": current.known_child_pids,
                    "heartbeat_at": now_iso,
                    "updated_at": now_iso,
                }
            )
            _atomic_write_json(path, updated.to_dict())
            return updated

    def recover_orphaned_leases(
        self,
        *,
        active_instance_ids: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        """启动/重开时扫描孤儿租约：全部转为 pending_settlement，绝不自动清空。"""
        active_set = set(active_instance_ids)
        recovered: list[dict[str, Any]] = []
        if not self._leases_dir.exists():
            return recovered
        with hold_io_lock(self._lock_path, exclusive=True, blocking=True) as locked:
            if not locked:
                raise WriterLeaseError("无法获取租约目录锁")
            for path in sorted(self._leases_dir.glob("*.json")):
                try:
                    record = self._read_unlocked(path)
                except WriterLeaseError as exc:
                    recovered.append(
                        {
                            "file": path.name,
                            "status": "recovery_required",
                            "reason": f"corrupt_lease_metadata: {exc}",
                        }
                    )
                    continue
                if record is None or record.phase not in _ACTIVE_PHASES:
                    continue
                if record.owner_instance_id in active_set:
                    continue
                reason = (
                    "remote_writer_unverifiable"
                    if record.owner_host and record.owner_host != self._host_id
                    else "orphaned_lease_after_crash"
                )
                now_iso = _utc_now_iso()
                updated = WriterLeaseRecord(
                    repo_id=record.repo_id,
                    worktree_id=record.worktree_id,
                    session_id=record.session_id,
                    branch_id=record.branch_id,
                    run_id=record.run_id,
                    owner_instance_id=record.owner_instance_id,
                    owner_host=record.owner_host,
                    owner_pid=record.owner_pid,
                    durable_operation_id=record.durable_operation_id,
                    fencing_generation=record.fencing_generation,
                    phase="pending_settlement",
                    base_commit=record.base_commit,
                    known_child_pids=record.known_child_pids,
                    acquired_at=record.acquired_at,
                    heartbeat_at=record.heartbeat_at,
                    updated_at=now_iso,
                    recovery_reason=reason,
                    verified_rev=None,
                )
                _atomic_write_json(path, updated.to_dict())
                recovered.append(
                    {
                        "worktree_id": updated.worktree_id,
                        "run_id": updated.run_id,
                        "fencing_generation": updated.fencing_generation,
                        "status": "pending_settlement",
                        "reason": reason,
                    }
                )
        return recovered

    def reconcile_pending_settlement(
        self,
        worktree_id: str,
        *,
        expected_head: str,
        expected_workspace_digest: str,
        current_head: str,
        current_workspace_digest: str,
        writer_exit_verified: bool,
        action: Literal["reverify", "discard"] = "reverify",
    ) -> WriterLeaseRecord:
        """受控人工核验入口（R2）：确认无人再写且版本一致后才解除 pending_settlement。"""
        if not writer_exit_verified:
            raise SettlementReconcileError(
                f"无法证明 worktree {worktree_id!r} 的写者进程树已退出，拒绝解除 pending_settlement"
            )
        if current_head != expected_head:
            raise SettlementReconcileError(
                f"worktree {worktree_id!r} HEAD 已变化（期望 {expected_head}，实际 {current_head}）"
            )
        if current_workspace_digest != expected_workspace_digest:
            raise SettlementReconcileError(
                f"worktree {worktree_id!r} 工作树摘要已变化，拒绝覆盖未核对改动"
            )
        path = self._lease_path(worktree_id)
        with hold_io_lock(self._lock_path, exclusive=True, blocking=True) as locked:
            if not locked:
                raise WriterLeaseError("无法获取租约目录锁")
            current = self._read_unlocked(path)
            if current is None:
                raise SettlementReconcileError(f"未找到 worktree {worktree_id!r} 的租约记录")
            if current.phase not in ("pending_settlement", "recovery_required"):
                raise SettlementReconcileError(
                    f"worktree {worktree_id!r} 当前阶段为 {current.phase}，无需恢复结算"
                )
            if current.owner_host and current.owner_host != self._host_id:
                raise SettlementReconcileError(
                    f"远端写者主机 {current.owner_host!r} 无法在本机证明结算"
                )
            now_iso = _utc_now_iso()
            updated = WriterLeaseRecord(
                repo_id=current.repo_id,
                worktree_id=current.worktree_id,
                session_id=current.session_id,
                branch_id=current.branch_id,
                run_id=current.run_id,
                owner_instance_id=current.owner_instance_id,
                owner_host=current.owner_host,
                owner_pid=current.owner_pid,
                durable_operation_id=current.durable_operation_id,
                fencing_generation=current.fencing_generation + 1,
                phase="settled",
                base_commit=current_head,
                known_child_pids=(),
                acquired_at=current.acquired_at,
                heartbeat_at=now_iso,
                updated_at=now_iso,
                recovery_reason=(
                    "reconciled_reverify_required" if action == "reverify" else "reconciled_discard"
                ),
                verified_rev=None,  # 强制旧验收结论失效
            )
            _atomic_write_json(path, updated.to_dict())
            return updated


class SettlementLedger:
    """分支/子会话结算与 handoff 幂等去重账本（R2）。"""

    def __init__(self, ledger_path: Path) -> None:
        self._path = ledger_path.resolve()
        self._lock_path = self._path.with_suffix(".lock")

    def record_once(
        self,
        *,
        run_id: str,
        handoff_id: str,
        outcome: str,
        commit: str = "",
    ) -> tuple[bool, dict[str, Any]]:
        """按 ``(run_id, handoff_id)`` 幂等记账；重复回调直接返回既有结论且不复活状态。"""
        key = f"{run_id}:{handoff_id}"
        with hold_io_lock(self._lock_path, exclusive=True, blocking=True) as locked:
            if not locked:
                raise WriterLeaseError("无法获取租约目录锁")
            entries: dict[str, dict[str, Any]] = {}
            if self._path.exists():
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    entries = {
                        str(k): dict(v) for k, v in raw.items() if isinstance(v, Mapping)
                    }
            if key in entries:
                return False, dict(entries[key])
            entry = {
                "run_id": run_id,
                "handoff_id": handoff_id,
                "outcome": outcome,
                "commit": commit,
                "settled_at": _utc_now_iso(),
            }
            entries[key] = entry
            _atomic_write_json(self._path, entries)
            return True, dict(entry)


@dataclass(frozen=True)
class DeliverySnapshot:
    """交付前四重前置复核快照（R3）。"""

    delivery_id: str
    target_ref: str
    expected_target_head: str
    current_target_head: str
    target_dirty: bool
    chosen_task_ids: tuple[str, ...]
    verified_task_ids: tuple[str, ...]
    candidate_commits: Mapping[str, str]
    verified_candidate_commits: Mapping[str, str]
    verify_digest: str
    current_verify_digest: str
    expected_worktree_generations: Mapping[str, int] = field(default_factory=dict)
    current_worktree_generations: Mapping[str, int] = field(default_factory=dict)
    active_writer_worktrees: tuple[str, ...] = ()
    pending_settlement_worktrees: tuple[str, ...] = ()
    combo_commit: str = ""


@dataclass(frozen=True)
class DeliveryIntent:
    """在改写目标 Git ref 前持久化的交付意图（R3）。"""

    delivery_id: str
    target_ref: str
    expected_target_head: str
    combo_commit: str
    chosen_task_ids: tuple[str, ...]
    verify_digest: str
    created_at: str = field(default_factory=_utc_now_iso)


def verify_delivery_consistency(snapshot: DeliverySnapshot) -> DeliveryIntent:
    """执行交付前四重一致性复核（R3）：任一前提漂移均 fail-closed 阻断交付。"""
    reasons: list[str] = []

    # ① 候选 commit、精确选中任务集与验收摘要一致
    if set(snapshot.chosen_task_ids) != set(snapshot.verified_task_ids):
        reasons.append("chosen_task_set_mismatch")
    if dict(snapshot.candidate_commits) != dict(snapshot.verified_candidate_commits):
        reasons.append("candidate_commits_drifted")
    if not snapshot.verify_digest or snapshot.verify_digest != snapshot.current_verify_digest:
        reasons.append("verify_digest_stale")

    # ② 目标 HEAD 与工作区状态一致
    if snapshot.current_target_head != snapshot.expected_target_head:
        reasons.append("target_head_drifted")
    if snapshot.target_dirty:
        reasons.append("target_workspace_dirty")

    # ③ 目标与候选均无活跃写者、无 pending_settlement，且 worktree fencing generation 未漂移
    if snapshot.active_writer_worktrees:
        reasons.append(f"active_writers_present:{','.join(snapshot.active_writer_worktrees)}")
    if snapshot.pending_settlement_worktrees:
        reasons.append(
            f"pending_settlement_present:{','.join(snapshot.pending_settlement_worktrees)}"
        )
    for wt_id, exp_gen in snapshot.expected_worktree_generations.items():
        if snapshot.current_worktree_generations.get(wt_id) != exp_gen:
            reasons.append(f"worktree_generation_drifted:{wt_id}")

    if reasons:
        raise DeliveryConsistencyError(
            f"交付前置一致性复核失败（{', '.join(reasons)}），已阻断交付，请重验后重试。",
            reasons=reasons,
        )

    # ④ 返回可持久化的 delivering intent（调用方需先落盘再改写目标 ref）
    return DeliveryIntent(
        delivery_id=snapshot.delivery_id,
        target_ref=snapshot.target_ref,
        expected_target_head=snapshot.expected_target_head,
        combo_commit=snapshot.combo_commit,
        chosen_task_ids=tuple(snapshot.chosen_task_ids),
        verify_digest=snapshot.verify_digest,
    )


def reconcile_delivery_intent(
    intent: DeliveryIntent,
    *,
    actual_target_head: str,
    foreign_writers_present: bool = False,
) -> dict[str, Any]:
    """根据实际 Git HEAD 事实结算中断的交付意图（R3）：绝不把未知伪装为 delivered。"""
    if (
        not foreign_writers_present
        and intent.combo_commit and actual_target_head == intent.combo_commit
    ):
        return {
            "delivery_id": intent.delivery_id,
            "status": "delivered",
            "actual_head": actual_target_head,
            "chosen_task_ids": list(intent.chosen_task_ids),
        }
    if actual_target_head == intent.expected_target_head and not foreign_writers_present:
        return {
            "delivery_id": intent.delivery_id,
            "status": "reverify_needed",
            "actual_head": actual_target_head,
            "reason": "target_head_unchanged_after_crash",
        }
    return {
        "delivery_id": intent.delivery_id,
        "status": "recovery_required",
        "actual_head": actual_target_head,
        "reason": (
            "foreign_writers_present"
            if foreign_writers_present
            else "unexpected_target_head_after_crash"
        ),
    }
