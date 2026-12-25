"""轻量会话级本地 IPC（设计 0012 Phase 3）。

用于在活跃会话运行期间，让外部终端的 ``xsgent agent send|wait|stop`` 直接控制
内存中的 ``SubagentRuntime``；不启动常驻 daemon，宿主退出后端点自动清理。

传输按平台选择：
- POSIX：Unix Domain Socket（``.xsgent/run/<session_id>.sock``）；
- Windows：命名管道（``\\\\.\\pipe\\xsgent-...``），管道名与一次性 authkey 写入
  ``.xsgent/run/<session_id>.pipe`` 供客户端定位；authkey 同时用于认证与防止其他本地
  进程向服务端注入 pickle 数据。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from xsgent.agent.runtime import ERR_HOST_NOT_RUNNING, AgentControlError

IpcHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

_OFFLINE_ACTION = "离线可改用 xsgent agent list / status / logs 或 xsgent worktree diff / apply"
_PIPE_META_VERSION = 1


def ipc_transport() -> str:
    """当前平台的会话 IPC 传输：``"pipe"``（Windows 命名管道）、``"unix"`` 或 ``"none"``。"""
    if os.name == "nt":
        return "pipe"
    if callable(getattr(asyncio, "start_unix_server", None)) and callable(
        getattr(asyncio, "open_unix_connection", None)
    ):
        return "unix"
    return "none"


def ipc_supported() -> bool:
    """当前平台是否支持会话 IPC（Unix 域套接字或 Windows 命名管道）。"""
    return ipc_transport() != "none"


def _unsupported_error() -> AgentControlError:
    return AgentControlError(
        ERR_HOST_NOT_RUNNING,
        "当前平台不支持会话 IPC（需要 Unix 域套接字或 Windows 命名管道）",
        next_action=_OFFLINE_ACTION,
    )


def socket_path_for(root: Path, session_id: str) -> Path:
    """会话控制端点路径。

    POSIX 返回 Unix socket 文件 ``.xsgent/run/<session_id>.sock``；Windows 返回记录管道名
    与 authkey 的描述文件 ``.xsgent/run/<session_id>.pipe``。
    """
    suffix = "pipe" if ipc_transport() == "pipe" else "sock"
    return root.resolve() / ".xsgent" / "run" / f"{session_id}.{suffix}"


def _error_response(message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "data": {},
        "error": {"code": "INTERNAL_ERROR", "message": message},
        "next_action": None,
    }


class SessionIpcServer:
    """挂载在活跃会话上的轻量本地控制服务端（Unix socket / Windows 命名管道）。"""

    def __init__(self, path: Path, handler: IpcHandler) -> None:
        self.path = path
        self._handler = handler
        self._transport = ipc_transport()
        self._server: asyncio.Server | None = None
        self._pipe_name = ""
        self._pipe_key = b""
        self._pipe_listener: Any = None
        self._pipe_stop: threading.Event | None = None
        self._pipe_thread: threading.Thread | None = None

    async def _invoke(self, op: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await self._handler(op, args)
        except AgentControlError as exc:
            return exc.to_envelope()
        except Exception as exc:
            return _error_response(str(exc))

    async def start(self) -> None:
        if self._transport == "none":
            raise OSError("当前平台不支持会话 IPC")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            if self.path.exists():
                self.path.unlink()
        if self._transport == "pipe":
            self._start_pipe()
            return
        start_server = getattr(asyncio, "start_unix_server", None)
        if start_server is None:
            raise OSError("当前平台不支持 Unix 域套接字")
        self._server = await start_server(self._serve_client, path=str(self.path))

    def _start_pipe(self) -> None:
        """创建命名管道监听，启动后台接收线程并写入描述文件。"""
        from multiprocessing.connection import Listener

        key = secrets.token_bytes(32)
        raw_id = self.path.stem
        safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in raw_id)[:48]
        pipe_name = rf"\\.\pipe\xsgent-{safe_id}-{os.getpid()}-{secrets.token_hex(4)}"
        try:
            listener = Listener(pipe_name, family="AF_PIPE", authkey=key)
        except Exception as exc:
            raise OSError(f"无法创建会话 IPC 命名管道：{exc}") from exc
        loop = asyncio.get_running_loop()
        stop = threading.Event()
        thread = threading.Thread(
            target=self._serve_pipe_thread,
            args=(listener, loop, stop),
            name="xsgent-ipc-pipe",
            daemon=True,
        )
        meta = {
            "version": _PIPE_META_VERSION,
            "transport": "pipe",
            "pipe": pipe_name,
            "authkey": key.hex(),
            "pid": os.getpid(),
        }
        try:
            self.path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        except OSError as exc:
            with contextlib.suppress(Exception):
                listener.close()
            raise OSError(f"无法写入会话 IPC 描述文件：{exc}") from exc
        with contextlib.suppress(OSError):
            os.chmod(self.path, 0o600)
        self._pipe_name = pipe_name
        self._pipe_key = key
        self._pipe_listener = listener
        self._pipe_stop = stop
        self._pipe_thread = thread
        thread.start()

    def _serve_pipe_thread(
        self,
        listener: Any,
        loop: asyncio.AbstractEventLoop,
        stop: threading.Event,
    ) -> None:
        """在后台线程里按“一连接一请求”处理命名管道连接。"""
        while not stop.is_set():
            try:
                conn = listener.accept()
            except Exception:
                if stop.is_set():
                    break
                continue
            try:
                if stop.is_set():
                    break
                req = conn.recv()
                if not isinstance(req, dict):
                    continue
                op = str(req.get("op") or "")
                args = dict(req.get("args") or {})
                future = asyncio.run_coroutine_threadsafe(self._invoke(op, args), loop)
                resp = future.result()
                conn.send(resp)
            except (EOFError, OSError):
                pass
            except Exception as exc:
                with contextlib.suppress(Exception):
                    conn.send(_error_response(str(exc)))
            finally:
                with contextlib.suppress(Exception):
                    conn.close()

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
            resp = await self._invoke(op, args)
            writer.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def aclose(self) -> None:
        if self._pipe_thread is not None:
            await asyncio.to_thread(self._close_pipe)
            return
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)

    def _close_pipe(self) -> None:
        stop = self._pipe_stop
        thread = self._pipe_thread
        listener = self._pipe_listener
        if stop is not None:
            stop.set()
        if self._pipe_name and self._pipe_key:
            # 用一个已完成认证的空连接唤醒阻塞在 accept() 上的后台线程
            with contextlib.suppress(Exception):
                from multiprocessing.connection import Client

                wake = Client(self._pipe_name, family="AF_PIPE", authkey=self._pipe_key)
                wake.close()
        if thread is not None:
            thread.join(timeout=5.0)
        if listener is not None:
            with contextlib.suppress(Exception):
                listener.close()
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)
        self._pipe_thread = None
        self._pipe_listener = None
        self._pipe_stop = None


def _read_pipe_meta(path: Path) -> tuple[str, bytes]:
    if not path.exists():
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            f"活跃会话 IPC 端点不存在：{path}",
            next_action=_OFFLINE_ACTION,
        )
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
        pipe_name = str(meta["pipe"])
        authkey = bytes.fromhex(str(meta["authkey"]))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            f"无法读取活跃会话 IPC 描述文件（{exc}）",
            next_action=_OFFLINE_ACTION,
        ) from exc
    if not pipe_name:
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            "活跃会话 IPC 描述文件缺少管道名",
            next_action=_OFFLINE_ACTION,
        )
    return pipe_name, authkey


def _call_pipe(path: Path, op: str, args: dict[str, Any], timeout: float) -> dict[str, Any]:
    """阻塞版客户端：连接 Windows 命名管道并收发一次请求。"""
    from multiprocessing.connection import Client

    pipe_name, authkey = _read_pipe_meta(path)
    try:
        conn = Client(pipe_name, family="AF_PIPE", authkey=authkey)
    except Exception as exc:
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            f"无法连接活跃会话 IPC（{exc}）",
            next_action=_OFFLINE_ACTION,
        ) from exc
    try:
        conn.send({"op": op, "args": args})
        if not conn.poll(timeout):
            raise AgentControlError(
                ERR_HOST_NOT_RUNNING,
                f"等待会话 IPC 响应超时（{timeout:g} 秒）",
                next_action=_OFFLINE_ACTION,
            )
        data = conn.recv()
        if not isinstance(data, dict):
            raise AgentControlError(ERR_HOST_NOT_RUNNING, "会话 IPC 返回格式非法")
        return data
    except AgentControlError:
        raise
    except Exception as exc:
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            f"会话 IPC 通信失败（{exc}）",
            next_action=_OFFLINE_ACTION,
        ) from exc
    finally:
        with contextlib.suppress(Exception):
            conn.close()


async def call_session_ipc(
    path: Path, op: str, args: dict[str, Any], *, timeout: float = 310.0
) -> dict[str, Any]:
    """向活跃会话的会话 IPC 端点发送一次 RPC 请求。"""
    transport = ipc_transport()
    if transport == "pipe":
        return await asyncio.to_thread(_call_pipe, path, op, args, timeout)
    if transport == "none":
        raise _unsupported_error()
    if not path.exists():
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            f"活跃会话 socket 不存在：{path}",
            next_action=_OFFLINE_ACTION,
        )
    try:
        open_connection = getattr(asyncio, "open_unix_connection", None)
        if open_connection is None:
            raise _unsupported_error()
        reader, writer = await asyncio.wait_for(open_connection(str(path)), timeout=5.0)
    except (OSError, TimeoutError) as exc:
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            f"无法连接活跃会话 socket（{exc}）",
            next_action=_OFFLINE_ACTION,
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
    except AgentControlError:
        raise
    except Exception as exc:
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            f"会话 IPC 通信失败（{exc}）",
            next_action=_OFFLINE_ACTION,
        ) from exc
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


def find_active_session_socket(root: Path, session_id: str | None = None) -> Path:
    """按 session_id（或最新修改时间）定位活跃会话的控制端点。"""
    transport = ipc_transport()
    if transport == "none":
        raise _unsupported_error()
    if session_id:
        return socket_path_for(root, session_id)
    run_dir = root.resolve() / ".xsgent" / "run"
    pattern = "*.pipe" if transport == "pipe" else "*.sock"
    socks = (
        sorted(run_dir.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
        if run_dir.is_dir()
        else []
    )
    if not socks:
        raise AgentControlError(
            ERR_HOST_NOT_RUNNING,
            "没有运行中的会话控制端点",
            next_action=_OFFLINE_ACTION,
        )
    return socks[0]
