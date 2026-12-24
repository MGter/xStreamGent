"""轻量会话级 Unix Domain Socket IPC（设计 0012 Phase 3）。

用于在活跃会话运行期间，让外部终端的 ``xsgent agent send|wait|stop`` 直接控制
内存中的 ``SubagentRuntime``；不启动常驻 daemon，宿主退出后 socket 自动清理。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from xsgent.agent.runtime import ERR_HOST_NOT_RUNNING, AgentControlError

IpcHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def socket_path_for(root: Path, session_id: str) -> Path:
    """会话控制 socket 路径：``<root>/.xsgent/run/<session_id>.sock``。"""
    return root.resolve() / ".xsgent" / "run" / f"{session_id}.sock"


class SessionIpcServer:
    """挂载在活跃会话上的轻量 Unix Socket 控制服务端。"""

    def __init__(self, path: Path, handler: IpcHandler) -> None:
        self.path = path
        self._handler = handler
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            if self.path.exists():
                self.path.unlink()
        self._server = await asyncio.start_unix_server(self._serve_client, path=str(self.path))

    async def _serve_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=15.0)
            if not raw:
                return
            req = json.loads(raw.decode("utf-8"))
            op = str(req.get("op") or "")
            args = dict(req.get("args") or {})
            try:
                resp = await self._handler(op, args)
            except AgentControlError as exc:
                resp = exc.to_envelope()
            except Exception as exc:
                resp = {
                    "ok": False,
                    "data": {},
                    "error": {"code": "INTERNAL_ERROR", "message": str(exc)},
                    "next_action": None,
                }
            writer.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def aclose(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)


async def call_session_ipc(
    path: Path, op: str, args: dict[str, Any], *, timeout: float = 310.0
) -> dict[str, Any]:
    """向活跃会话的 Unix Socket 发送一次 RPC 请求。"""
    if not path.exists():
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            f"活跃会话 socket 不存在：{path}",
            next_action=(
                "离线可改用 xsgent agent list / status / logs 或 xsgent worktree diff / apply"
            ),
        )
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(path)), timeout=5.0
        )
    except (OSError, TimeoutError) as exc:
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            f"无法连接活跃会话 socket（{exc}）",
            next_action=(
                "离线可改用 xsgent agent list / status / logs 或 xsgent worktree diff / apply"
            ),
        ) from exc
    try:
        payload = (json.dumps({"op": op, "args": args}, ensure_ascii=False) + "\n").encode("utf-8")
        writer.write(payload)
        await writer.drain()
        raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if not raw:
            raise AgentControlError(ERR_HOST_NOT_RUNNING, "会话 socket 返回空响应")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise AgentControlError(ERR_HOST_NOT_RUNNING, "会话 socket 返回格式非法")
        return data
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


def find_active_session_socket(root: Path, session_id: str | None = None) -> Path:
    """按 session_id（或最新修改时间）定位 ``.xsgent/run/*.sock``。"""
    if session_id:
        return socket_path_for(root, session_id)
    run_dir = root.resolve() / ".xsgent" / "run"
    if not run_dir.is_dir():
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            "没有运行中的会话控制 socket",
            next_action=(
                "离线可改用 xsgent agent list / status / logs 或 xsgent worktree diff / apply"
            ),
        )
    socks = sorted(run_dir.glob("*.sock"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not socks:
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            "没有运行中的会话控制 socket",
            next_action=(
                "离线可改用 xsgent agent list / status / logs 或 xsgent worktree diff / apply"
            ),
        )
    return socks[0]
