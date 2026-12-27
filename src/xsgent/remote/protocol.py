"""远端宿主与本地客户端之间的 JSON Lines 协议：一行一个 JSON 对象（UTF-8）。

请求 ``{"id": 1, "method": "execute", "params": {...}}``；
响应 ``{"id": 1, "result": ...}`` 或 ``{"id": 1, "error": {"type": "...", "message": "..."}}``。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxBackend, SandboxExecutionPolicy

PROTOCOL_VERSION = 1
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
        "mode": policy.mode.value,
        "workspace_root": _serialize_policy_path(policy.workspace_root, posix=posix),
        "additional_writable_roots": [
            _serialize_policy_path(root, posix=posix) for root in policy.additional_writable_roots
        ],
        "session_id": policy.session_id,
    }


def policy_from_json(data: dict[str, Any]) -> SandboxExecutionPolicy:
    return SandboxExecutionPolicy(
        mode=SandboxMode(str(data["mode"])),
        workspace_root=Path(str(data["workspace_root"])),
        additional_writable_roots=tuple(
            Path(str(root)) for root in data.get("additional_writable_roots") or ()
        ),
        session_id=data.get("session_id"),
    )


def backend_to_json(backend: SandboxBackend | None) -> dict[str, str] | None:
    if backend is None:
        return None
    return {"name": backend.name, "enforcement": backend.enforcement, "detail": backend.detail}


def backend_from_json(data: Any) -> SandboxBackend | None:
    if not isinstance(data, dict):
        return None
    return SandboxBackend(
        str(data.get("name", "")),
        str(data.get("enforcement", "")),
        detail=str(data.get("detail", "")),
    )
