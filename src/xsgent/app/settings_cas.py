"""跨标签页、跨客户端、跨进程设置 CAS 协调器（0042 W3）。

通过 ``hold_io_lock`` + 本地密钥 HMAC 内容指纹 + 单调世代号 + ``operation_id`` 幂等表，
在不引入数据库的前提下为共享设置持久域提供乐观并发控制（CAS）：
- 任意客户端/进程先读取一致快照与不透明 ``settingsRevision``；
- 提交时携带 ``expectedRevision`` 与可选 ``operationId``；
- 发生并发修改或外部手工编辑时立即抛出 ``SettingsConflictError``（零磁盘写入）；
- 重复提交同一已落盘 ``operationId`` 时直接确认已提交，绝不重复落盘。
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from xsgent.agent.storage.locks import hold_io_lock
from xsgent.config import config_path

_CAS_STATE_FILENAME = ".settings_cas_state.json"
_CAS_LOCK_FILENAME = ".settings_cas.lock"
_CAS_BACKUP_FILENAME = ".settings_cas_backup.json"
_MAX_RECORDED_OPERATIONS = 128

# 纳入共享持久域指纹的相对文件名（按字典序稳定哈希）
_OVERLAPPING_SETTINGS_FILES: tuple[str, ...] = (
    "SOUL.md",
    "USER.md",
    "config.toml",
    "skills.json",
    "experts.json",
    "hooks.json",
    "identity.json",
    "tui-keys.json",
    "tui-settings.json",
    "providers.json",
    "web-network.json",
    "speech-sources.json",
    "web-search.json",
)


class SettingsRecoveryRequired(ValueError):
    code = "SETTINGS_RECOVERY_REQUIRED"


class SettingsOperationMismatch(ValueError):
    code = "SETTINGS_OPERATION_MISMATCH"


class SettingsConflictError(ValueError):
    """设置 CAS 版本冲突（对应 Web RPC 错误码 ``SETTINGS_CONFLICT``）。"""

    code = "SETTINGS_CONFLICT"

    def __init__(
        self,
        message: str,
        *,
        expected_revision: str,
        current_revision: str,
    ) -> None:
        super().__init__(message)
        self.expected_revision = expected_revision
        self.current_revision = current_revision


@dataclass(frozen=True)
class SettingsCasOutcome:
    """一次 CAS 协调结果。"""

    revision: str
    deduplicated: bool = False


def _resolve_config_dir(config_dir: Path | None = None) -> Path:
    if config_dir is not None:
        return config_dir.resolve()
    return config_path().parent.resolve()


def _atomic_write_private_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".cas-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        if os.name == "posix":
            fd_dir = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd_dir)
            finally:
                os.close(fd_dir)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _load_or_init_state_unlocked(state_path: Path, *, allow_create: bool) -> dict[str, Any]:
    if state_path.exists():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("hmac_secret"), str):
                gen = int(raw.get("generation", 0))
                ops = raw.get("recent_operations")
                return {
                    "generation": max(0, gen),
                    "hmac_secret": raw["hmac_secret"],
                    "recent_operations": dict(ops) if isinstance(ops, dict) else {},
                    "pending": raw.get("pending"),
                }
        except (OSError, ValueError, TypeError):
            pass
        raise SettingsRecoveryRequired("设置事务状态损坏，需人工核查，禁止继续写入")
    if (state_path.parent / _CAS_BACKUP_FILENAME).exists():
        raise SettingsRecoveryRequired("存在恢复备份但事务状态缺失，请人工核查")
    state = {
        "generation": 0,
        "hmac_secret": secrets.token_hex(32),
        "recent_operations": {},
    }
    if allow_create:
        _atomic_write_private_json(state_path, state)
    return state


def _compute_revision_unlocked(root: Path, state: dict[str, Any]) -> str:
    mac = hmac.new(state["hmac_secret"].encode("ascii"), digestmod=hashlib.sha256)
    generation = int(state.get("generation", 0))
    mac.update(f"gen:{generation}\n".encode())
    for rel in _OVERLAPPING_SETTINGS_FILES:
        file_path = root / rel
        if file_path.is_file():
            try:
                content = file_path.read_bytes()
            except OSError as exc:
                raise SettingsRecoveryRequired("设置文件不可读，禁止继续写入") from exc
            else:
                mac.update(f"file:{rel}:{len(content)}\n".encode())
                mac.update(content)
                mac.update(b"\n")
        else:
            mac.update(f"absent:{rel}\n".encode())
    digest = mac.hexdigest()[:24]
    return f"rev1:{generation}:{digest}"


def _write_recovery_backup(
    root: Path, state: dict[str, Any], revision: str
) -> dict[str, str | None]:
    files: dict[str, str | None] = {}
    for name in _OVERLAPPING_SETTINGS_FILES:
        path = root / name
        files[name] = (
            base64.b64encode(path.read_bytes()).decode("ascii") if path.is_file() else None
        )
    if _compute_revision_unlocked(root, state) != revision:
        raise SettingsRecoveryRequired("设置文件备份期间被外部修改，未启动事务")
    # Local operator-only, mode 0600. Never passed over RPC or logged.
    _atomic_write_private_json(
        root / _CAS_BACKUP_FILENAME, {"revision": revision, "files_base64": files}
    )
    return files


def _sync_changed_files(root: Path, previous: dict[str, str | None]) -> None:
    """Ensure changed file contents and directory entries precede durable commit."""
    for name, old in previous.items():
        path = root / name
        if not path.is_file():
            continue
        if base64.b64encode(path.read_bytes()).decode("ascii") == old:
            continue
        flags = os.O_RDWR if os.name == "nt" else os.O_RDONLY
        fd = os.open(path, flags | getattr(os, "O_BINARY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    if os.name == "posix":
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _remove_recovery_backup(root: Path) -> None:
    # If cleanup fails after a committed transaction, do not falsely report failed write.
    with contextlib.suppress(OSError):
        (root / _CAS_BACKUP_FILENAME).unlink(missing_ok=True)


def settings_recovery_status(config_dir: Path | None = None) -> dict[str, Any]:
    """Local read-only diagnostic; returns filenames only, never backup contents.

    If a partial transaction is present, stop all writers and compare the 0600
    .settings_cas_backup.json file with the live files. Restore the old content
    manually after checking external changes and preserving the live files; a
    subsequent locked read clears the marker only when the keyed old fingerprint
    matches exactly. Never delete the coordinator state file to bypass recovery.
    There is no automatic rollback when the intervening writer is unknown.
    """
    root = _resolve_config_dir(config_dir)
    with hold_io_lock(root / _CAS_LOCK_FILENAME, exclusive=True, blocking=True) as locked:
        if not locked:
            raise ValueError("无法获取设置协调锁")
        state = _load_or_init_state_unlocked(root / _CAS_STATE_FILENAME, allow_create=False)
        pending = state.get("pending")
        if pending is None:
            return {"pending": False}
        changed: list[str] = []
        valid_backup = False
        try:
            backup = json.loads((root / _CAS_BACKUP_FILENAME).read_text(encoding="utf-8"))
            files = backup["files_base64"]
            if backup["revision"] == pending["before"]:
                valid_backup = all(name in files for name in _OVERLAPPING_SETTINGS_FILES)
                for name in _OVERLAPPING_SETTINGS_FILES:
                    path = root / name
                    live = (
                        base64.b64encode(path.read_bytes()).decode("ascii")
                        if path.is_file()
                        else None
                    )
                    if live != files[name]:
                        changed.append(name)
        except (OSError, ValueError, KeyError, TypeError):
            valid_backup = False
        return {
            "pending": True,
            "backupAvailable": valid_backup,
            "changedFiles": changed if valid_backup else None,
        }


def _check_pending(root: Path, state: dict[str, Any]) -> None:
    pending = state.get("pending")
    if pending is None:
        _remove_recovery_backup(root)
        return
    if isinstance(pending, dict) and pending.get("before") == _compute_revision_unlocked(
        root, state
    ):
        # No persisted change: safe to discard the interrupted intent.
        state.pop("pending", None)
        _atomic_write_private_json(root / _CAS_STATE_FILENAME, state)
        _remove_recovery_backup(root)
        return
    raise SettingsRecoveryRequired("设置事务未完整结算，请核查持久文件；禁止继续写入/返回旧快照")


def read_settings_snapshot[T](
    read_fn: Callable[[], T],
    config_dir: Path | None = None,
) -> tuple[T, str]:
    """Read persisted fields and their revision under one coordinator lock."""
    root = _resolve_config_dir(config_dir)
    with hold_io_lock(root / _CAS_LOCK_FILENAME, exclusive=True, blocking=True) as locked:
        if not locked:
            raise ValueError("无法获取设置协调锁")
        state = _load_or_init_state_unlocked(root / _CAS_STATE_FILENAME, allow_create=True)
        _check_pending(root, state)
        before = _compute_revision_unlocked(root, state)
        value = read_fn()
        after = _compute_revision_unlocked(root, state)
        if before != after:
            raise SettingsConflictError(
                "设置文件读取期间被外部修改，请重试",
                expected_revision=before,
                current_revision=after,
            )
        return value, after


def compute_settings_revision(config_dir: Path | None = None) -> str:
    return read_settings_snapshot(lambda: None, config_dir)[1]


def lookup_committed_operation(
    operation_id: str,
    *,
    config_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Read-only committed fact (never disclose keyed request digest)."""
    op_id = operation_id.strip()
    if not op_id:
        return None
    root = _resolve_config_dir(config_dir)
    with hold_io_lock(root / _CAS_LOCK_FILENAME, exclusive=True, blocking=True) as locked:
        if not locked:
            raise ValueError("无法获取设置协调锁")
        state = _load_or_init_state_unlocked(root / _CAS_STATE_FILENAME, allow_create=True)
        _check_pending(root, state)
        entry = state.get("recent_operations", {}).get(op_id)
        if isinstance(entry, dict):
            return {k: entry[k] for k in ("revision", "committed_at") if k in entry}
        return None


def run_settings_cas_transaction[T](
    write_fn: Callable[[], T],
    *,
    expected_revision: str | None = None,
    operation_id: str | None = None,
    config_dir: Path | None = None,
    request_payload: str | None = None,
    prepare_fn: Callable[[], Callable[[], T]] | None = None,
) -> tuple[T | None, SettingsCasOutcome]:
    """在排他锁内执行设置 CAS 校验、写盘回调与世代递增。

    - 若 ``operation_id`` 已落盘，直接返回去重结果（``deduplicated=True``）；
    - 若 ``expected_revision`` 与当前磁盘指纹不一致，抛 ``SettingsConflictError``（零写入）；
    - 写盘回调成功后递增 ``generation``、记录 ``operation_id`` 并返回新 ``revision``。
    """
    root = _resolve_config_dir(config_dir)
    lock_path = root / _CAS_LOCK_FILENAME
    state_path = root / _CAS_STATE_FILENAME
    op_id = (operation_id or "").strip() or None
    if op_id is not None and len(op_id) > 128:
        raise ValueError("operationId 过长")

    with hold_io_lock(lock_path, exclusive=True, blocking=True) as locked:
        if not locked:
            raise ValueError("无法获取设置协调锁")
        state = _load_or_init_state_unlocked(state_path, allow_create=True)
        _check_pending(root, state)
        digest = hmac.new(
            state["hmac_secret"].encode("ascii"),
            (request_payload or "").encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if op_id is not None:
            existing_op = state["recent_operations"].get(op_id)
            if isinstance(existing_op, dict) and isinstance(existing_op.get("revision"), str):
                if existing_op.get("request_digest") != digest:
                    raise SettingsOperationMismatch("operationId 已用于不同的请求")
                return None, SettingsCasOutcome(
                    revision=existing_op["revision"],
                    deduplicated=True,
                )

        current_revision = _compute_revision_unlocked(root, state)
        if expected_revision is not None and expected_revision != current_revision:
            raise SettingsConflictError(
                "设置已被其他客户端或进程更新，请重新加载最新设置后再保存。",
                expected_revision=expected_revision,
                current_revision=current_revision,
            )

        if prepare_fn is not None:
            write_fn = prepare_fn()
        if _compute_revision_unlocked(root, state) != current_revision:
            raise SettingsConflictError(
                "设置文件在校验期间被外部修改",
                expected_revision=current_revision,
                current_revision=_compute_revision_unlocked(root, state),
            )
        # Backup old files before intent; no raw bytes in the commit ledger.
        previous_files = _write_recovery_backup(root, state, current_revision)
        state["pending"] = {"before": current_revision, "operation_id": op_id}
        _atomic_write_private_json(state_path, state)
        try:
            result = write_fn()
            _sync_changed_files(root, previous_files)
        except BaseException:
            # A no-write failure is safe to clear. A partial write instead blocks readers/writers.
            if _compute_revision_unlocked(root, state) == current_revision:
                state.pop("pending", None)
                _atomic_write_private_json(state_path, state)
                _remove_recovery_backup(root)
            raise

        state["generation"] = int(state.get("generation", 0)) + 1
        new_revision = _compute_revision_unlocked(root, state)
        if op_id is not None:
            ops: dict[str, Any] = dict(state.get("recent_operations", {}))
            ops[op_id] = {
                "revision": new_revision,
                "committed_at": datetime.now(UTC).isoformat(),
                "request_digest": digest,
            }
            if len(ops) > _MAX_RECORDED_OPERATIONS:
                # 保留最新的记录
                for old_key in list(ops.keys())[:-_MAX_RECORDED_OPERATIONS]:
                    ops.pop(old_key, None)
            state["recent_operations"] = ops
        state.pop("pending", None)
        _atomic_write_private_json(state_path, state)
        _remove_recovery_backup(root)
        return result, SettingsCasOutcome(revision=new_revision, deduplicated=False)


def bump_settings_revision(config_dir: Path | None = None) -> str:
    """在排他锁内递增设置世代号并返回最新 ``settingsRevision``（用于共享域补充写盘后同步）。"""
    root = _resolve_config_dir(config_dir)
    lock_path = root / _CAS_LOCK_FILENAME
    state_path = root / _CAS_STATE_FILENAME
    with hold_io_lock(lock_path, exclusive=True, blocking=True) as locked:
        if not locked:
            raise ValueError("无法获取设置协调锁")
        state = _load_or_init_state_unlocked(state_path, allow_create=True)
        _check_pending(root, state)
        state["generation"] = int(state.get("generation", 0)) + 1
        new_revision = _compute_revision_unlocked(root, state)
        _atomic_write_private_json(state_path, state)
        return new_revision
