"""远端宿主与本地客户端之间的 JSON Lines 协议：一行一个 JSON 对象（UTF-8）。

请求 ``{"id": 1, "method": "execute", "params": {...}}``；
响应 ``{"id": 1, "result": ...}`` 或 ``{"id": 1, "error": {"type": "...", "message": "..."}}``。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import (
    SandboxBackend,
    SandboxCapabilities,
    SandboxExecutionPolicy,
    SandboxUnavailable,
)
from xsgent.agent.telemetry import CommandMeta, ReasonCode, ToolExecMeta, ToolStatus

PROTOCOL_VERSION = 1
PROTOCOL_POLICY_VERSION = 2
# 单行上限：read_file / run_command 的输出本身已截断到几十 KB，这里留足余量
MAX_LINE_BYTES = 64 * 1024 * 1024

METHODS = frozenset(
    {
        "hello",
        "execute",
        "context",
        "stat",
        "checkpoint",
        "listdir",
        "read_bytes",
        "exec",
        "ping",
        "shutdown",
    }
)


class RemoteError(Exception):
    """连接、部署或协议层面的错误（不是工具本身的 ToolError）。"""


class RemotePlatformRequiredError(RemoteError):
    """SSH 已通但无法通过 POSIX sh 自动识别对端系统，需用户选择 Linux / macOS / Windows。"""

    def __init__(self, message: str, *, host: str = "", origin: str = "") -> None:
        super().__init__(message)
        self.host = host
        self.origin = origin


def encode(message: dict[str, Any]) -> bytes:
    return (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def decode(line: bytes) -> dict[str, Any]:
    value = json.loads(line.decode("utf-8"))
    if not isinstance(value, dict):
        raise ValueError("协议消息必须是 JSON 对象")
    return value


def _serialize_policy_path(path: Path, *, posix: bool | None) -> str:
    if posix is True:
        return path.as_posix()
    if posix is False:
        return str(path).replace("/", "\\")
    return str(path)


def policy_to_json(
    policy: SandboxExecutionPolicy, *, posix: bool | None = None
) -> dict[str, Any]:
    return {
        "policy_version": PROTOCOL_POLICY_VERSION,
        "mode": policy.mode.value,
        "workspace_root": _serialize_policy_path(policy.workspace_root, posix=posix),
        "additional_writable_roots": [
            _serialize_policy_path(root, posix=posix) for root in policy.additional_writable_roots
        ],
        "session_id": policy.session_id,
        "network_mode": policy.network_mode,
        "strict_isolation": policy.strict_isolation,
        "env_profile": policy.env_profile,
        "read_only_roots": [
            _serialize_policy_path(root, posix=posix) for root in policy.read_only_roots
        ],
    }


def policy_from_json(data: dict[str, Any]) -> SandboxExecutionPolicy:
    net_raw = str(data.get("network_mode") or "deny")
    network_mode = "allow" if net_raw == "allow" else "deny"
    return SandboxExecutionPolicy(
        mode=SandboxMode(str(data["mode"])),
        workspace_root=Path(str(data["workspace_root"])),
        additional_writable_roots=tuple(
            Path(str(root)) for root in data.get("additional_writable_roots") or ()
        ),
        session_id=data.get("session_id"),
        network_mode=network_mode,  # type: ignore[arg-type]
        strict_isolation=bool(data.get("strict_isolation", False)),
        env_profile=str(data.get("env_profile") or "model_exec"),
        read_only_roots=tuple(
            Path(str(root)) for root in data.get("read_only_roots") or ()
        ),
    )


def backend_to_json(backend: SandboxBackend | None) -> dict[str, Any] | None:
    if backend is None:
        return None
    payload: dict[str, Any] = {
        "name": backend.name,
        "enforcement": backend.enforcement,
        "detail": backend.detail,
    }
    if backend.capabilities is not None:
        payload["capabilities"] = backend.capabilities.to_dict()
    return payload


def backend_from_json(data: Any) -> SandboxBackend | None:
    if not isinstance(data, dict):
        return None
    caps = SandboxCapabilities.from_dict(data.get("capabilities"))
    return SandboxBackend(
        str(data.get("name", "")),
        str(data.get("enforcement", "")),
        detail=str(data.get("detail", "")),
        capabilities=caps,
    )


def validate_remote_strict_capability(
    policy: SandboxExecutionPolicy,
    backend: SandboxBackend | None,
    *,
    peer_policy_version: int = 1,
) -> None:
    """0036 S4：远端协议版本或能力不足时，严格隔离请求必须 fail-closed。"""
    if not policy.strict_isolation:
        return
    if peer_policy_version < PROTOCOL_POLICY_VERSION:
        raise SandboxUnavailable(
            f"POLICY_UNAVAILABLE：远端主机协议版本过旧"
            f"（v{peer_policy_version} < v{PROTOCOL_POLICY_VERSION}），"
            "无法验证严格隔离策略"
        )
    if backend is None or backend.capabilities is None:
        raise SandboxUnavailable("POLICY_UNAVAILABLE：远端主机未声明多维沙箱能力，拒绝严格模式执行")
    caps = backend.capabilities
    if policy.network_mode == "deny" and caps.network != "verified":
        raise SandboxUnavailable(
            f"POLICY_UNAVAILABLE：远端沙箱 {backend.name} 网络隔离能力为 "
            f"{caps.network}，拒绝静默降级"
        )
    if caps.fs_read != "verified" and "strict_isolation_supported" not in caps.notes:
        raise SandboxUnavailable(
            f"POLICY_UNAVAILABLE：远端沙箱 {backend.name} 读隔离能力为 {caps.fs_read}，拒绝静默降级"
        )


def tool_meta_to_json(meta: ToolExecMeta) -> dict[str, Any]:
    """序列化远端工具执行的结构化事实，避免经 RPC 退化为纯文本。"""
    return {
        "version": 1,
        "status": meta.status.value,
        "reason_code": meta.reason_code.value,
        "error_kind": meta.error_kind,
        "syntax_error_detected": meta.syntax_error_detected,
        "target_paths": list(meta.target_paths),
        "changed_paths": list(meta.changed_paths),
        "edit_lines_added": meta.edit_lines_added,
        "edit_lines_removed": meta.edit_lines_removed,
        "spill_ref": meta.spill_ref,
        "read_meta": meta.read_meta,
        "write_meta": meta.write_meta,
        "verify_meta": meta.verify_meta,
        "discovery": meta.discovery,
        "pre_mutation_failure": meta.pre_mutation_failure,
        "cmd": meta.cmd.to_dict() if meta.cmd is not None else None,
    }


def apply_tool_meta_from_json(meta: ToolExecMeta, data: dict[str, Any]) -> None:
    """将远端返回的结构化执行事实还原到本地 ToolExecMeta。"""
    # 无法识别的协议不得默认 OK；远端可能已发生副作用，因此也不能自动重试。
    try:
        if data.get("version") != 1:
            raise ValueError("不支持的远端结果版本")
        meta.status = ToolStatus(data["status"])
        meta.reason_code = ReasonCode(data["reason_code"])
    except (KeyError, TypeError, ValueError):
        meta.status = ToolStatus.UNKNOWN
        meta.reason_code = ReasonCode.REMOTE_UNSTRUCTURED
        return
    if data.get("error_kind") is not None:
        meta.error_kind = str(data["error_kind"])
    meta.syntax_error_detected = bool(data.get("syntax_error_detected", False))
    for path in data["target_paths"] if isinstance(data.get("target_paths"), list) else ():
        if isinstance(path, str):
            meta.add_target_path(path)
    for path in data["changed_paths"] if isinstance(data.get("changed_paths"), list) else ():
        if isinstance(path, str) and path not in meta.changed_paths:
            meta.changed_paths.append(path)
    meta.edit_lines_added = int(data.get("edit_lines_added") or 0)
    meta.edit_lines_removed = int(data.get("edit_lines_removed") or 0)
    if data.get("spill_ref") is not None:
        meta.spill_ref = str(data["spill_ref"])
    if isinstance(data.get("read_meta"), dict):
        meta.read_meta = dict(data["read_meta"])
    if isinstance(data.get("write_meta"), dict):
        meta.write_meta = dict(data["write_meta"])
    if isinstance(data.get("verify_meta"), dict):
        meta.verify_meta = dict(data["verify_meta"])
    if isinstance(data.get("discovery"), dict):
        meta.discovery = dict(data["discovery"])
    meta.pre_mutation_failure = bool(data.get("pre_mutation_failure", False))
    raw_cmd = data.get("cmd")
    if isinstance(raw_cmd, dict):
        meta.cmd = CommandMeta(
            command_preview=str(raw_cmd.get("command_preview") or ""),
            command_prefix=str(raw_cmd.get("command_prefix") or ""),
            is_verify=bool(raw_cmd.get("is_verify", False)),
            exit_code=(
                int(raw_cmd["exit_code"])
                if raw_cmd.get("exit_code") is not None
                else None
            ),
            timed_out=bool(raw_cmd.get("timed_out", False)),
            timeout_seconds=(
                float(raw_cmd["timeout_seconds"])
                if raw_cmd.get("timeout_seconds") is not None
                else None
            ),
            background=bool(raw_cmd.get("background", False)),
            job_id=str(raw_cmd["job_id"]) if raw_cmd.get("job_id") is not None else None,
            sandbox_mode=str(raw_cmd.get("sandbox_mode") or ""),
            escalated=bool(raw_cmd.get("escalated", False)),
            output_raw_chars=int(raw_cmd.get("output_raw_chars") or 0),
            output_compacted=bool(raw_cmd.get("output_compacted", False)),
            output_compacted_chars=int(raw_cmd.get("output_compacted_chars") or 0),
            filter_pack=(
                str(raw_cmd["filter_pack"])
                if raw_cmd.get("filter_pack") is not None
                else None
            ),
            filter_fallback_reason=(
                str(raw_cmd["filter_fallback_reason"])
                if raw_cmd.get("filter_fallback_reason") is not None
                else None
            ),
            spill_ref=(
                str(raw_cmd["spill_ref"])
                if raw_cmd.get("spill_ref") is not None
                else None
            ),
            masked_failure=(
                str(raw_cmd["masked_failure"])
                if raw_cmd.get("masked_failure") is not None
                else None
            ),
        )
