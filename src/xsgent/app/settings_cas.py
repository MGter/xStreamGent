"""跨标签页、跨客户端、跨进程设置 CAS 协调器（0042 W3）。

通过 ``hold_io_lock`` + 本地密钥 HMAC 内容指纹 + 单调世代号 + ``operation_id`` 幂等表，
在不引入数据库的前提下为共享设置持久域提供乐观并发控制（CAS）：
- 任意客户端/进程先读取一致快照与不透明 ``settingsRevision``；
- 提交时携带 ``expectedRevision`` 与可选 ``operationId``；
- 发生并发修改或外部手工编辑时立即抛出 ``SettingsConflictError``（零磁盘写入）；
- 重复提交同一已落盘 ``operationId`` 时直接确认已提交，绝不重复落盘。
"""

from __future__ import annotations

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
_MAX_RECORDED_OPERATIONS = 128

# 纳入共享持久域指纹的相对文件名（按字典序稳定哈希）
_OVERLAPPING_SETTINGS_FILES: tuple[str, ...] = (
    "SOUL.md",
    "USER.md",
    "config.toml",
    "disabled_skills.json",
    "experts.json",
    "hooks.json",
    "identity.json",
    "keymap.json",
    "preferences.json",
    "providers.json",
    "web_network.json",
    "web_search.json",
)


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
                }
        except (OSError, ValueError, TypeError):
            pass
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
            except OSError:
                mac.update(f"err:{rel}\n".encode())
            else:
                mac.update(f"file:{rel}:{len(content)}\n".encode())
                mac.update(content)
                mac.update(b"\n")
        else:
            mac.update(f"absent:{rel}\n".encode())
    digest = mac.hexdigest()[:24]
    return f"rev1:{generation}:{digest}"


def compute_settings_revision(config_dir: Path | None = None) -> str:
    """在共享锁内读取当前共享持久域的一致不透明 ``settingsRevision``。"""
    root = _resolve_config_dir(config_dir)
    lock_path = root / _CAS_LOCK_FILENAME
    state_path = root / _CAS_STATE_FILENAME
    # 若状态文件尚不存在，短暂取独占锁初始化本地 HMAC 密钥以保证跨进程一致
    if not state_path.exists():
        with hold_io_lock(lock_path, exclusive=True, blocking=True) as locked:
            if not locked:
                raise ValueError("无法获取设置协调锁")
            state = _load_or_init_state_unlocked(state_path, allow_create=True)
            return _compute_revision_unlocked(root, state)
    with hold_io_lock(lock_path, exclusive=False, blocking=True) as locked:
        if not locked:
            raise ValueError("无法获取设置协调锁")
        state = _load_or_init_state_unlocked(state_path, allow_create=False)
        return _compute_revision_unlocked(root, state)


def lookup_committed_operation(
    operation_id: str,
    *,
    config_dir: Path | None = None,
) -> dict[str, Any] | None:
    """失联后只读核验 ``operationId`` 是否已真实落盘。"""
    op_id = operation_id.strip()
    if not op_id:
        return None
    root = _resolve_config_dir(config_dir)
    lock_path = root / _CAS_LOCK_FILENAME
    state_path = root / _CAS_STATE_FILENAME
    if not state_path.exists():
        return None
    with hold_io_lock(lock_path, exclusive=False, blocking=True) as locked:
        if not locked:
            raise ValueError("无法获取设置协调锁")
        state = _load_or_init_state_unlocked(state_path, allow_create=False)
        entry = state.get("recent_operations", {}).get(op_id)
        return dict(entry) if isinstance(entry, dict) else None


def run_settings_cas_transaction[T](
    write_fn: Callable[[], T],
    *,
    expected_revision: str | None = None,
    operation_id: str | None = None,
    config_dir: Path | None = None,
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

    with hold_io_lock(lock_path, exclusive=True, blocking=True) as locked:
        if not locked:
            raise ValueError("无法获取设置协调锁")
        state = _load_or_init_state_unlocked(state_path, allow_create=True)
        if op_id is not None:
            existing_op = state["recent_operations"].get(op_id)
            if isinstance(existing_op, dict) and isinstance(existing_op.get("revision"), str):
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

        result = write_fn()

        state["generation"] = int(state.get("generation", 0)) + 1
        new_revision = _compute_revision_unlocked(root, state)
        if op_id is not None:
            ops: dict[str, Any] = dict(state.get("recent_operations", {}))
            ops[op_id] = {
                "revision": new_revision,
                "committed_at": datetime.now(UTC).isoformat(),
            }
            if len(ops) > _MAX_RECORDED_OPERATIONS:
                # 保留最新的记录
                for old_key in list(ops.keys())[:-_MAX_RECORDED_OPERATIONS]:
                    ops.pop(old_key, None)
            state["recent_operations"] = ops
        _atomic_write_private_json(state_path, state)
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
        state["generation"] = int(state.get("generation", 0)) + 1
        new_revision = _compute_revision_unlocked(root, state)
        _atomic_write_private_json(state_path, state)
        return new_revision
