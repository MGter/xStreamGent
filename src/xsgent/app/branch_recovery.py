"""设计 0030 §4 P0-1：分支恢复预检与接管事务（L3，供 CLI/TUI/Web 共用）。

A2 先提供只读预检：核对清单、工作区身份、权限与可写范围、写者存活与租约状态，
不修改任何文件或租约。A3 在同一模块中增加原子取得新 epoch 的接管事务。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from xsgent.agent.branch.handoff import (
    HANDOFF_SCHEMA_V,
    HandoffError,
    HandoffManifest,
    HandoffStore,
    verify_manifest,
)
from xsgent.agent.branch.run_trace import new_run_id
from xsgent.agent.toolchain.lease import LeaseError, TaskLeaseManager

CLAIMS_RELATIVE_PATH = Path(".xsgent") / "recovery-claims.json"
LOCK_RELATIVE_PATH = Path(".xsgent") / "recovery.lock"
CLAIMS_SCHEMA_VERSION = 1


def _check_scope(root: Path, paths: list[str]) -> tuple[bool, list[str]]:
    """核对清单中的改动路径都在工作区内，且工作区可写。"""
    problems: list[str] = []
    resolved_root = root.resolve()
    for raw in paths:
        if not raw or Path(raw).is_absolute():
            problems.append(f"scope_outside:{raw}")
            continue
        candidate = (resolved_root / raw).resolve()
        if resolved_root not in candidate.parents and candidate != resolved_root:
            problems.append(f"scope_outside:{raw}")
    if not resolved_root.is_dir():
        problems.append("worktree_missing")
    elif not os.access(resolved_root, os.W_OK):
        problems.append("worktree_not_writable")
    return not problems, problems


def _lease_state(
    task_id: str | None, lease_manager: TaskLeaseManager | None, root: Path
) -> dict[str, Any]:
    if not task_id:
        return {"checked": False, "held": False, "epoch": None, "detail": "缺少 task_id"}
    manager = lease_manager or TaskLeaseManager(root)
    try:
        payload = manager.status(task_id)
    except LeaseError as exc:
        return {"checked": False, "held": True, "epoch": None, "detail": exc.message}
    lease = (payload.get("leases") or {}).get(task_id)
    if not lease:
        return {"checked": True, "held": False, "epoch": 0, "detail": "无租约"}
    status = str(lease.get("status") or "")
    held = status == "active" and lease.get("released_at") is None
    return {
        "checked": True,
        "held": held,
        "epoch": int(lease.get("epoch") or 0),
        "status": status,
        "holder": lease.get("holder"),
        "detail": "当前仍有存活租约" if held else f"租约为 {status or '未知'}",
    }


def precheck_recovery(
    root: Path,
    manifest: HandoffManifest | dict[str, Any],
    *,
    lease_manager: TaskLeaseManager | None = None,
    writer_alive: bool = False,
    remote: bool = False,
) -> dict[str, Any]:
    """只读预检：不写清单、不改租约、不动工作树，返回明确 recoverable 结论与原因。"""
    root = root.resolve()
    reasons: list[str] = []
    if isinstance(manifest, dict):
        try:
            manifest = HandoffManifest.from_dict(manifest)
        except (TypeError, ValueError) as exc:
            return {
                "ok": False,
                "recoverable": False,
                "state": "invalid",
                "reasons": [f"manifest_invalid:{exc}"],
                "checks": {},
                "manifest": dict(manifest),
            }
    if manifest.schema_v != HANDOFF_SCHEMA_V:
        reasons.append("schema_unsupported")
    if not manifest.handoff_id or not manifest.run_id:
        reasons.append("manifest_incomplete")
    worktree_check = verify_manifest(manifest, root)
    if worktree_check["state"] != "valid":
        reasons.extend(worktree_check["reasons"] or ["worktree_stale"])
    scope_ok, scope_problems = _check_scope(root, manifest.changed_paths)
    reasons.extend(scope_problems)
    lease = _lease_state(manifest.task_id, lease_manager, root)
    if lease.get("held"):
        reasons.append("lease_held")
    elif (
        lease.get("epoch") is not None
        and manifest.lease_epoch
        and int(lease["epoch"]) < int(manifest.lease_epoch)
    ):
        reasons.append("lease_epoch_behind")
    if writer_alive:
        reasons.append("writer_alive")
    if manifest.pending_settlement:
        reasons.append("pending_settlement")
    if remote:
        reasons.append("remote_unsupported")
    return {
        "ok": not reasons,
        "recoverable": not reasons,
        "state": "recoverable" if not reasons else "blocked",
        "reasons": reasons,
        "checks": {
            "worktree": worktree_check,
            "scope": {
                "ok": scope_ok,
                "problems": scope_problems,
                "paths": len(manifest.changed_paths),
            },
            "lease": lease,
            "writer_alive": writer_alive,
        },
        "manifest": manifest.to_dict(),
    }


def load_latest_manifest(root: Path, handoff_id: str | None = None) -> HandoffManifest | None:
    """读取最近一份交接清单（不修改任何内容）；没有时返回 None。"""
    store = HandoffStore(root)
    if handoff_id:
        try:
            return store.load(handoff_id)
        except HandoffError:
            return None
    if not store.directory.is_dir():
        return None
    candidates: list[tuple[int, str]] = []
    for item in store.directory.iterdir():
        if item.is_dir():
            revs = store.revisions(item.name)
            if revs:
                candidates.append((revs[-1], item.name))
    if not candidates:
        return None
    candidates.sort(key=lambda pair: (pair[0], pair[1]))
    try:
        return store.load(candidates[-1][1])
    except HandoffError:
        return None


# ---- 接管事务（设计 0030 §4 P0-1 A3）：单写者、去重与锁内重查 -------------------------


@contextlib.contextmanager
def _recovery_lock(root: Path):
    """跨进程互斥锁：同一工作树的接管/领取串行化。"""
    path = root / LOCK_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = path.open("a+", encoding="utf-8")
    try:
        try:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        except (ImportError, OSError):
            pass
        yield
    finally:
        with contextlib.suppress(Exception):
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def _load_claims(root: Path) -> dict[str, Any]:
    path = root / CLAIMS_RELATIVE_PATH
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict) or not isinstance(raw.get("claims"), dict):
        return {}
    return dict(raw["claims"])


def _save_claims(root: Path, claims: dict[str, Any]) -> None:
    path = root / CLAIMS_RELATIVE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema_version": CLAIMS_SCHEMA_VERSION, "claims": claims}
    fd, tmp_name = tempfile.mkstemp(prefix=".recovery-claims.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _critical_mismatches(root: Path, critical_inputs: dict[str, str] | None) -> list[str]:
    if not critical_inputs:
        return []
    problems: list[str] = []
    for rel, expected in sorted(dict(critical_inputs).items()):
        path = (root / rel).resolve()
        if root.resolve() not in path.parents:
            problems.append(f"critical_outside:{rel}")
            continue
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            problems.append(f"critical_missing:{rel}")
            continue
        if digest != expected:
            problems.append(f"critical_changed:{rel}")
    return problems


def claim_recovery(
    root: Path,
    manifest_or_ref: HandoffManifest | dict[str, Any] | str,
    *,
    holder: str,
    writer_alive: bool = False,
    lease_manager: TaskLeaseManager | None = None,
    clock: Any = None,
    ttl_seconds: float = 300.0,
    explicit_budget_ms: int | None = None,
    critical_inputs: dict[str, str] | None = None,
    remote: bool = False,
) -> dict[str, Any]:
    """接管事务：先只读预检，再在锁内取得新 epoch 并重查，失败即释放新租约。

    重复点击（同一持有者对同一 ``handoff_id + revision``）返回同一结果并标
    ``deduplicated``；其他持有者返回 ``already_claimed``。恢复与合入分开授权，
    本函数不合并任何 worktree 改动。
    """
    root = root.resolve()
    holder = holder.strip()
    if not holder:
        return {"ok": False, "state": "invalid", "reasons": ["holder_missing"]}
    if isinstance(manifest_or_ref, HandoffManifest):
        manifest = manifest_or_ref
    elif isinstance(manifest_or_ref, dict):
        try:
            manifest = HandoffManifest.from_dict(manifest_or_ref)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "state": "invalid", "reasons": [f"manifest_invalid:{exc}"]}
    else:
        try:
            manifest = HandoffStore(root).load(manifest_or_ref)
        except HandoffError as exc:
            return {"ok": False, "state": "invalid", "reasons": [exc.code]}
    if remote:
        return {
            "ok": False,
            "state": "unsupported",
            "reasons": ["remote_unsupported"],
            "handoff_id": manifest.handoff_id,
            "revision": manifest.revision,
        }
    if not manifest.worktree_id:
        return {
            "ok": False,
            "state": "unsupported",
            "reasons": ["isolated_worktree_required"],
            "handoff_id": manifest.handoff_id,
            "revision": manifest.revision,
        }
    if not manifest.task_id:
        return {
            "ok": False,
            "state": "invalid",
            "reasons": ["task_id_missing"],
            "handoff_id": manifest.handoff_id,
            "revision": manifest.revision,
        }
    task_id = manifest.task_id
    with _recovery_lock(root):
        claims = _load_claims(root)
        key = f"{manifest.handoff_id}:rev-{manifest.revision}"
        existing = claims.get(key)
        if isinstance(existing, dict):
            if existing.get("holder") == holder:
                stored = dict(existing.get("result") or {})
                stored["deduplicated"] = True
                return stored
            return {
                "ok": False,
                "state": "already_claimed",
                "reasons": ["already_claimed"],
                "claimed_by": existing.get("holder"),
                "handoff_id": manifest.handoff_id,
                "revision": manifest.revision,
            }
        pre = precheck_recovery(
            root,
            manifest,
            lease_manager=lease_manager,
            writer_alive=writer_alive,
            remote=remote,
        )
        if not pre["recoverable"]:
            return {
                "ok": False,
                "state": pre["state"],
                "reasons": list(pre["reasons"]),
                "checks": pre["checks"],
                "handoff_id": manifest.handoff_id,
                "revision": manifest.revision,
            }
        manager = lease_manager or TaskLeaseManager(root, clock=clock)
        try:
            lease = manager.acquire(task_id, holder, ttl_seconds=ttl_seconds)
        except LeaseError as exc:
            return {
                "ok": False,
                "state": "lease_denied",
                "reasons": [exc.code],
                "error": exc.to_dict(),
                "handoff_id": manifest.handoff_id,
                "revision": manifest.revision,
            }
        release_needed = True
        try:
            # 锁内重查：清单 revision、HEAD/脏态、关键输入、外部副作用与写者
            reasons: list[str] = []
            revisions = HandoffStore(root).revisions(manifest.handoff_id)
            if revisions and max(revisions) != manifest.revision:
                reasons.append("revision_changed")
            check = verify_manifest(manifest, root)
            if check["state"] != "valid":
                reasons.extend(check["reasons"] or ["worktree_stale"])
            if manifest.inflight_effects:
                reasons.append("inflight_effects")
            if manifest.pending_settlement:
                reasons.append("pending_settlement")
            if writer_alive:
                reasons.append("writer_alive")
            reasons.extend(_critical_mismatches(root, critical_inputs))
            if reasons:
                manager.release(task_id, lease.lease_id, holder, lease.epoch)
                release_needed = False
                return {
                    "ok": False,
                    "state": "blocked",
                    "reasons": reasons,
                    "handoff_id": manifest.handoff_id,
                    "revision": manifest.revision,
                }
            new_run = new_run_id()
            budget_ms = (
                max(0, int(explicit_budget_ms))
                if explicit_budget_ms is not None
                else max(0, int(manifest.remaining_ms))
            )
            result: dict[str, Any] = {
                "ok": True,
                "state": "claimed",
                "handoff_id": manifest.handoff_id,
                "revision": manifest.revision,
                "task_id": task_id,
                "worktree_id": manifest.worktree_id,
                "old_run_id": manifest.run_id,
                "new_run_id": new_run,
                "parent_run_id": manifest.run_id,
                "holder": holder,
                "lease_id": lease.lease_id,
                "lease_epoch": lease.epoch,
                "dispatched_items": list(manifest.pending_acceptance),
                "inherited_elapsed_ms": int(manifest.elapsed_ms),
                "inherited_remaining_ms": int(manifest.remaining_ms),
                "explicit_budget_ms": explicit_budget_ms,
                "budget_ms": budget_ms,
                "apply_authorized": False,
                "deduplicated": False,
                "reasons": [],
            }
            claims[key] = {
                "holder": holder,
                "handoff_id": manifest.handoff_id,
                "revision": manifest.revision,
                "result": result,
            }
            _save_claims(root, claims)
            release_needed = False
            return result
        finally:
            if release_needed:
                with contextlib.suppress(Exception):
                    manager.release(task_id, lease.lease_id, holder, lease.epoch)
