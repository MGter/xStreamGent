"""轻量会话级本地 IPC（设计 0012 Phase 3）。

用于在活跃会话运行期间，让外部终端的 ``xsgent agent send|wait|stop`` 直接控制
内存中的 ``SubagentRuntime``；不启动常驻 daemon，宿主退出后端点自动清理。

传输按平台选择：
- POSIX：Unix Domain Socket（``.xsgent/run/<session_id>.sock``），换行分隔 JSON；
- Windows：命名管道（``\\\\.\\pipe\\xsgent-...``），管道名与一次性随机 authkey 写入
  ``.xsgent/run/<session_id>.pipe`` 供客户端定位。连接通过 ``authkey`` 做挑战应答认证，
  载荷统一使用 ``send_bytes`` / ``recv_bytes`` 传输 UTF-8 JSON，完全不使用 ``pickle``；
  服务端按连接并发处理，避免长请求（如 ``agent.wait``）阻塞 ``agent.stop`` 或关闭流程。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from xsgent.agent.branch.models import (
    HOST_NOT_RUNNING,
    IPC_OPERATION_CONFLICT,
    IPC_OUTCOME_UNKNOWN,
    IPC_RESPONSE_UNAVAILABLE,
    BranchControlError,
)
from xsgent.logs import get_logger

IpcHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

_log = get_logger("ipc")
_OFFLINE_ACTION = (
    "离线可改用 xsgent branch list / status / logs / signals / graph"
    " 或 xsgent worktree diff / apply"
)
_PIPE_META_VERSION = 1
_MAX_IPC_BYTES = 16 * 1024 * 1024
_PIPE_READ_TIMEOUT = 15.0
_PIPE_NAME_PREFIX = "\\\\.\\pipe\\"
_MIN_AUTHKEY_BYTES = 16
_PIPE_MAX_WORKERS = 16
_PIPE_MAX_ACCEPT_ERRORS = 10
_MUTATING_IPC_OPS = frozenset({"branch.send", "branch.stop", "agent.send", "agent.stop"})
# A receipt is scoped to one live host generation. Do not evict it while the
# host is alive: expiry or LRU eviction would turn a replay into a new mutation.
_MAX_OPERATION_RECEIPTS = 4096
_MAX_OPERATION_RESULT_BYTES = 256 * 1024
_OPERATION_ID = re.compile(r"^[0-9a-f]{32}\.[0-9a-f]{32}$")


def _unknown_outcome(operation_id: str, message: str) -> BranchControlError:
    return BranchControlError(
        IPC_OUTCOME_UNKNOWN,
        message,
        data={"operation_id": operation_id, "state": "unknown"},
        next_action=(
            f"先核对分支状态；仅原宿主仍运行时可携带 --operation-id {operation_id} 重试原请求。"
        ),
    )


def _response_unavailable(operation_id: str | None, message: str) -> BranchControlError:
    if operation_id:
        return _unknown_outcome(operation_id, message)
    return BranchControlError(IPC_RESPONSE_UNAVAILABLE, message, next_action="可重试只读查询。")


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


def _unsupported_error() -> BranchControlError:
    return BranchControlError(
        HOST_NOT_RUNNING,
        "当前平台不支持会话 IPC（需要 Unix 域套接字或 Windows 命名管道）",
        next_action=_OFFLINE_ACTION,
    )


_UNIX_SOCKET_PATH_LIMIT = 100


def _current_uid() -> int:
    if hasattr(os, "getuid"):
        return int(os.getuid())  # pyright: ignore[reportAttributeAccessIssue]
    return 0


def _fallback_ipc_dir(root: Path) -> Path:
    """长工作区使用临时短目录；按用户和规范化工作区隔离。"""
    root_key = hashlib.sha256(os.fsencode(str(root))).hexdigest()[:16]
    base = Path("/tmp") if Path("/tmp").is_dir() else Path(tempfile.gettempdir())
    return base / f"xsgent-{_current_uid()}" / root_key


def socket_path_for(root: Path, session_id: str) -> Path:
    """会话控制端点路径。

    POSIX 返回 Unix socket 文件 ``.xsgent/run/<session_id>.sock``；路径接近系统长度限制时
    回退到按工作区隔离的临时短目录。Windows 返回记录管道名与 authkey 的描述文件
    ``.xsgent/run/<session_id>.pipe``。
    """
    resolved = root.resolve()
    suffix = "pipe" if ipc_transport() == "pipe" else "sock"
    from xsgent.paths import workspace_runtime_dir

    path = workspace_runtime_dir(resolved) / "run" / f"{session_id}.{suffix}"
    if suffix == "pipe" or len(os.fsencode(path)) <= _UNIX_SOCKET_PATH_LIMIT:
        return path
    session_key = hashlib.sha256(os.fsencode(session_id)).hexdigest()[:32]
    return _fallback_ipc_dir(resolved) / f"{session_key}.{suffix}"


def _error_response(message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "data": {},
        "error": {"code": "INTERNAL_ERROR", "message": message},
        "next_action": None,
    }


def _encode_json(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


# Only protocol names known to the control plane may appear in diagnostics.
# Unknown op is untrusted JSON and can itself contain credentials or line breaks.
_LOGGED_IPC_OPS = frozenset(
    {
        "branch.list",
        "branch.status",
        "branch.logs",
        "branch.signals",
        "branch.graph",
        "branch.send",
        "branch.wait",
        "branch.stop",
        "agent.list",
        "agent.status",
        "agent.logs",
        "agent.send",
        "agent.wait",
        "agent.stop",
        "<parse>",
    }
)


def _diagnostic_op(op: str) -> str:
    return op if op in _LOGGED_IPC_OPS else ("<unknown>" if op else "-")


def _encode_response_safe(
    payload: dict[str, Any], *, op: str, transport: str, req_id: str
) -> bytes:
    """安全序列化响应；遇到不可序列化对象时记录最小诊断并回退为 INTERNAL_ERROR 信封。"""
    try:
        return _encode_json(payload)
    except (TypeError, ValueError) as exc:
        _log.warning(
            "会话 IPC 响应序列化失败 transport=%s req_id=%s op=%s err=%s",
            transport,
            req_id,
            _diagnostic_op(op),
            type(exc).__name__,
        )
        return _encode_json(_error_response(f"响应序列化失败：{type(exc).__name__}"))


def _parse_request(raw: bytes) -> tuple[str, dict[str, Any], str | None] | dict[str, Any]:
    """解析 JSON 请求体；格式不合规时直接返回 ``INTERNAL_ERROR`` 信封。"""
    try:
        req = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _error_response(f"请求 JSON 非法：{exc}")
    if not isinstance(req, dict):
        return _error_response("请求体必须是 JSON 对象")
    raw_args = req.get("args")
    if raw_args is not None and not isinstance(raw_args, dict):
        return _error_response("请求参数 args 必须是 JSON 对象")
    op = str(req.get("op") or "")
    args = dict(raw_args) if raw_args is not None else {}
    operation_id = req.get("operation_id")
    if operation_id is not None and (
        not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id)
    ):
        return _error_response("非法 operation_id")
    return op, args, operation_id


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
        self._pipe_executor: concurrent.futures.ThreadPoolExecutor | None = None
        self._pipe_lock = threading.Lock()
        self._pipe_futures: set[concurrent.futures.Future[dict[str, Any]]] = set()
        self._generation = secrets.token_hex(16)
        self._operations: dict[str, tuple[str, asyncio.Task[dict[str, Any]]]] = {}
        self._closing = False

    async def _invoke(
        self,
        op: str,
        args: dict[str, Any],
        *,
        req_id: str = "",
        transport: str = "",
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        if op == "ipc.identity":
            return {
                "ok": True,
                "data": {"generation": self._generation},
                "error": None,
                "next_action": None,
            }
        if op == "ipc.operation_status":
            query_id = args.get("operation_id")
            if not isinstance(query_id, str) or not _OPERATION_ID.fullmatch(query_id):
                return _error_response("非法 operation_id")
            receipt = self._operations.get(query_id)
            if receipt is None:
                return _unknown_outcome(query_id, "宿主没有可核实的操作回执").to_envelope()
            task = receipt[1]
            if not task.done():
                return {
                    "ok": True,
                    "data": {"operation_id": query_id, "state": "running"},
                    "error": None,
                    "next_action": None,
                }
            return await asyncio.shield(task)
        if op in _MUTATING_IPC_OPS and operation_id is not None:
            if not operation_id.startswith(self._generation + "."):
                return _unknown_outcome(
                    operation_id, "原 IPC 宿主已退出或更换，不自动重放"
                ).to_envelope()
            # Preserve the caller's semantic identity as well as the receipt ID.
            fingerprint = hashlib.sha256(
                json.dumps(
                    [op, args], ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode("utf-8")
            ).hexdigest()
            existing = self._operations.get(operation_id)
            if existing is not None:
                if existing[0] != fingerprint:
                    return BranchControlError(
                        IPC_OPERATION_CONFLICT,
                        "operation_id 已用于不同请求",
                        data={"operation_id": operation_id},
                    ).to_envelope()
                return await asyncio.shield(existing[1])
            if self._closing or len(self._operations) >= _MAX_OPERATION_RECEIPTS:
                return BranchControlError(
                    IPC_OPERATION_CONFLICT,
                    "宿主正在关闭或操作回执容量已满，未接受新操作",
                    data={"operation_id": operation_id, "state": "rejected"},
                ).to_envelope()
            # No await between begin and ownership publication. Shield the task
            # from a disconnected caller; commit even failed/unknown receipts,
            # never abort and replay a possibly partially executed mutation.
            task = asyncio.create_task(
                self._settle_operation(
                    op,
                    args,
                    operation_id,
                    req_id=req_id,
                    transport=transport,
                )
            )
            self._operations[operation_id] = (fingerprint, task)
            return await asyncio.shield(task)
        return await self._invoke_handler(op, args, req_id=req_id, transport=transport)

    async def _settle_operation(
        self,
        op: str,
        args: dict[str, Any],
        operation_id: str,
        *,
        req_id: str,
        transport: str,
    ) -> dict[str, Any]:
        try:
            result = await self._invoke_handler(op, args, req_id=req_id, transport=transport)
            error = result.get("error")
            state = (
                "unknown"
                if isinstance(error, dict) and error.get("code") == "INTERNAL_ERROR"
                else "settled"
            )
            result = {**result, "operation_id": operation_id, "state": state}
            wire = _encode_json(result)
            if len(wire) > _MAX_OPERATION_RESULT_BYTES:
                raise ValueError("operation receipt too large")
            # Freeze the response, not a mutable projection owned by the engine.
            return json.loads(wire)
        except (asyncio.CancelledError, TypeError, ValueError):
            return _unknown_outcome(operation_id, "操作已受理，但无法核实最终结果").to_envelope()

    async def _invoke_handler(
        self,
        op: str,
        args: dict[str, Any],
        *,
        req_id: str = "",
        transport: str = "",
    ) -> dict[str, Any]:
        try:
            return await self._handler(op, args)
        except BranchControlError as exc:
            return exc.to_envelope()
        except Exception as exc:
            _log.warning(
                "会话 IPC 处理器异常 transport=%s req_id=%s op=%s err=%s",
                transport or self._transport,
                req_id or "-",
                _diagnostic_op(op),
                type(exc).__name__,
            )
            return _error_response(str(exc))

    async def start(self) -> None:
        if self._server is not None or self._pipe_listener is not None:
            raise RuntimeError("IPC 宿主已经启动")
        self._closing = False
        self._generation = secrets.token_hex(16)
        self._operations.clear()
        if self._transport == "none":
            raise OSError("当前平台不支持会话 IPC")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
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
        """创建命名管道监听，启动后台接收线程与并发线程池并写入描述文件。"""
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
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=_PIPE_MAX_WORKERS, thread_name_prefix="xsgent-ipc-conn"
        )
        thread = threading.Thread(
            target=self._serve_pipe_thread,
            args=(listener, loop, stop, executor),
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
            executor.shutdown(wait=False, cancel_futures=True)
            with contextlib.suppress(Exception):
                listener.close()
            raise OSError(f"无法写入会话 IPC 描述文件：{exc}") from exc
        with contextlib.suppress(OSError):
            os.chmod(self.path, 0o600)
        self._pipe_name = pipe_name
        self._pipe_key = key
        self._pipe_listener = listener
        self._pipe_stop = stop
        self._pipe_executor = executor
        self._pipe_thread = thread
        try:
            thread.start()
        except Exception as exc:
            self._pipe_name = ""
            self._pipe_key = b""
            self._pipe_listener = None
            self._pipe_stop = None
            self._pipe_executor = None
            self._pipe_thread = None
            executor.shutdown(wait=False, cancel_futures=True)
            with contextlib.suppress(Exception):
                listener.close()
            with contextlib.suppress(OSError):
                self.path.unlink(missing_ok=True)
            raise OSError(f"无法启动会话 IPC 监听线程：{exc}") from exc

    def _serve_pipe_thread(
        self,
        listener: Any,
        loop: asyncio.AbstractEventLoop,
        stop: threading.Event,
        executor: concurrent.futures.ThreadPoolExecutor,
    ) -> None:
        """只负责 accept 连接并提交给并发线程池，避免长 RPC 阻塞后续控制指令。"""
        consecutive_errors = 0
        while not stop.is_set():
            try:
                conn = listener.accept()
            except Exception as exc:
                if stop.is_set():
                    break
                consecutive_errors += 1
                _log.debug(
                    "会话 IPC 命名管道 accept 失败（第 %d 次）：%s",
                    consecutive_errors,
                    exc,
                )
                if consecutive_errors >= _PIPE_MAX_ACCEPT_ERRORS:
                    _log.warning(
                        "会话 IPC 命名管道连续 accept 失败 %d 次，停止监听",
                        consecutive_errors,
                    )
                    break
                if stop.wait(min(0.05 * consecutive_errors, 0.5)):
                    break
                continue
            consecutive_errors = 0
            if stop.is_set():
                with contextlib.suppress(Exception):
                    conn.close()
                break
            try:
                executor.submit(self._handle_pipe_conn, conn, loop, stop)
            except Exception:
                with contextlib.suppress(Exception):
                    conn.close()
                if stop.is_set():
                    break

    def _handle_pipe_conn(
        self,
        conn: Any,
        loop: asyncio.AbstractEventLoop,
        stop: threading.Event,
    ) -> None:
        """按“一连接一请求”处理单个命名管道连接，载荷为 UTF-8 JSON 字节帧。"""
        future: concurrent.futures.Future[dict[str, Any]] | None = None
        req_id = secrets.token_hex(4)
        op = ""
        response_started = False
        try:
            if stop.is_set() or not conn.poll(_PIPE_READ_TIMEOUT):
                return
            raw = conn.recv_bytes(_MAX_IPC_BYTES)
            parsed = _parse_request(raw)
            if isinstance(parsed, dict):
                if not stop.is_set():
                    wire = _encode_response_safe(
                        parsed, op="<parse>", transport="pipe", req_id=req_id
                    )
                    response_started = True
                    conn.send_bytes(wire)
                return
            op, args, operation_id = parsed
            future = asyncio.run_coroutine_threadsafe(
                self._invoke(op, args, req_id=req_id, transport="pipe", operation_id=operation_id),
                loop,
            )
            with self._pipe_lock:
                if stop.is_set():
                    future.cancel()
                    return
                self._pipe_futures.add(future)
            resp = future.result()
            if not stop.is_set():
                wire = _encode_response_safe(resp, op=op, transport="pipe", req_id=req_id)
                response_started = True
                conn.send_bytes(wire)
        except (concurrent.futures.CancelledError, EOFError, OSError) as exc:
            _log.debug(
                "会话 IPC 管道连接正常结束或断开 req_id=%s op=%s err=%s",
                req_id,
                _diagnostic_op(op),
                type(exc).__name__,
            )
        except Exception as exc:
            _log.warning(
                "会话 IPC 管道处理异常 transport=pipe req_id=%s op=%s err=%s",
                req_id,
                _diagnostic_op(op),
                type(exc).__name__,
            )
            if not stop.is_set() and not response_started:
                with contextlib.suppress(Exception):
                    conn.send_bytes(
                        _encode_json(_error_response(f"IPC 处理失败：{type(exc).__name__}"))
                    )
        finally:
            if future is not None:
                with self._pipe_lock:
                    self._pipe_futures.discard(future)
            with contextlib.suppress(Exception):
                conn.close()

    async def _serve_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        req_id = secrets.token_hex(4)
        op = ""
        response_started = False
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=15.0)
            if not raw:
                return
            parsed = _parse_request(raw)
            if isinstance(parsed, dict):
                resp = parsed
                op = "<parse>"
            else:
                op, args, operation_id = parsed
                resp = await self._invoke(
                    op, args, req_id=req_id, transport="unix", operation_id=operation_id
                )
            wire = _encode_response_safe(resp, op=op, transport="unix", req_id=req_id)
            response_started = True
            writer.write(wire + b"\n")
            await writer.drain()
        except (TimeoutError, ConnectionError, EOFError, OSError) as exc:
            _log.debug(
                "会话 IPC 客户端连接结束或超时 transport=unix req_id=%s op=%s err=%s",
                req_id,
                _diagnostic_op(op),
                type(exc).__name__,
            )
        except Exception as exc:
            _log.warning(
                "会话 IPC 服务端处理异常 transport=unix req_id=%s op=%s err=%s",
                req_id,
                _diagnostic_op(op),
                type(exc).__name__,
            )
            if not response_started:
                with contextlib.suppress(Exception):
                    writer.write(
                        _encode_json(_error_response(f"IPC 处理失败：{type(exc).__name__}")) + b"\n"
                    )
                    await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def aclose(self) -> None:
        self._closing = True
        if self._pipe_thread is not None or self._pipe_listener is not None:
            await asyncio.to_thread(self._close_pipe)
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None
        # The branch engine may be closed next. Cancel operation owners and
        # wait for their actual settlement before allowing engine teardown.
        tasks = [task for _, task in self._operations.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)

    def _close_pipe(self) -> None:
        stop = self._pipe_stop
        thread = self._pipe_thread
        listener = self._pipe_listener
        executor = self._pipe_executor
        pipe_name = self._pipe_name
        pipe_key = self._pipe_key
        if stop is not None:
            stop.set()
        with self._pipe_lock:
            futures = list(self._pipe_futures)
            self._pipe_futures.clear()
        for fut in futures:
            fut.cancel()
        if pipe_name and pipe_key:
            # 用独立 daemon 线程发起已认证的空连接唤醒 accept()，即使异常阻塞也不拖死关闭
            def _wake() -> None:
                with contextlib.suppress(Exception):
                    from multiprocessing.connection import Client

                    wake = Client(pipe_name, family="AF_PIPE", authkey=pipe_key)
                    wake.close()

            wake_thread = threading.Thread(target=_wake, name="xsgent-ipc-wake", daemon=True)
            wake_thread.start()
            wake_thread.join(timeout=1.5)
        if thread is not None:
            thread.join(timeout=2.0)
        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)
        if listener is not None:
            with contextlib.suppress(Exception):
                listener.close()
        with contextlib.suppress(OSError):
            self.path.unlink(missing_ok=True)
        self._pipe_name = ""
        self._pipe_key = b""
        self._pipe_thread = None
        self._pipe_listener = None
        self._pipe_stop = None
        self._pipe_executor = None


def _read_pipe_meta(path: Path) -> tuple[str, bytes]:
    if not path.exists():
        raise BranchControlError(
            HOST_NOT_RUNNING,
            f"活跃会话 IPC 端点不存在：{path}",
            next_action=_OFFLINE_ACTION,
        )
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise BranchControlError(
            HOST_NOT_RUNNING,
            f"无法读取活跃会话 IPC 描述文件（{exc}）",
            next_action=_OFFLINE_ACTION,
        ) from exc
    if not isinstance(meta, dict):
        raise BranchControlError(
            HOST_NOT_RUNNING,
            "活跃会话 IPC 描述文件格式非法",
            next_action=_OFFLINE_ACTION,
        )
    pipe_name = meta.get("pipe")
    if not isinstance(pipe_name, str) or not pipe_name.startswith(_PIPE_NAME_PREFIX):
        raise BranchControlError(
            HOST_NOT_RUNNING,
            "活跃会话 IPC 描述文件管道名非法",
            next_action=_OFFLINE_ACTION,
        )
    pipe_suffix = pipe_name.removeprefix(_PIPE_NAME_PREFIX)
    if not pipe_suffix or "\\" in pipe_suffix or "/" in pipe_suffix:
        raise BranchControlError(
            HOST_NOT_RUNNING,
            "活跃会话 IPC 描述文件管道名非法",
            next_action=_OFFLINE_ACTION,
        )
    authkey_raw = meta.get("authkey")
    if not isinstance(authkey_raw, str):
        raise BranchControlError(
            HOST_NOT_RUNNING,
            "活跃会话 IPC 描述文件缺少合法 authkey",
            next_action=_OFFLINE_ACTION,
        )
    try:
        authkey = bytes.fromhex(authkey_raw)
    except ValueError as exc:
        raise BranchControlError(
            HOST_NOT_RUNNING,
            f"活跃会话 IPC 描述文件 authkey 非法（{exc}）",
            next_action=_OFFLINE_ACTION,
        ) from exc
    if len(authkey) < _MIN_AUTHKEY_BYTES:
        raise BranchControlError(
            HOST_NOT_RUNNING,
            "活跃会话 IPC 描述文件 authkey 长度不足",
            next_action=_OFFLINE_ACTION,
        )
    return pipe_name, authkey


def _connect_failure(operation_id: str | None, message: str) -> BranchControlError:
    if operation_id:
        return _unknown_outcome(operation_id, message)
    return BranchControlError(HOST_NOT_RUNNING, message, next_action=_OFFLINE_ACTION)


def _request_payload(op: str, args: dict[str, Any], operation_id: str | None) -> bytes:
    request: dict[str, Any] = {"op": op, "args": args}
    if operation_id is not None:
        request["operation_id"] = operation_id
    return _encode_json(request)


def _call_pipe(
    path: Path,
    op: str,
    args: dict[str, Any],
    timeout: float,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """阻塞版客户端：Windows 命名管道；写入后通信失败不等同于宿主未运行。"""
    from multiprocessing.connection import Client

    try:
        pipe_name, authkey = _read_pipe_meta(path)
        conn = Client(pipe_name, family="AF_PIPE", authkey=authkey)
    except Exception as exc:
        raise _connect_failure(operation_id, "无法连接活跃会话 IPC") from exc
    try:
        wire = _request_payload(op, args, operation_id)
        conn.send_bytes(wire)
        if not conn.poll(timeout):
            raise _response_unavailable(operation_id, f"等待会话 IPC 响应超时（{timeout:g} 秒）")
        raw = conn.recv_bytes(_MAX_IPC_BYTES)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise _response_unavailable(operation_id, "会话 IPC 返回格式非法")
        return data
    except BranchControlError:
        raise
    except Exception as exc:
        raise _response_unavailable(operation_id, "会话 IPC 响应无法核实") from exc
    finally:
        with contextlib.suppress(Exception):
            conn.close()


async def _call_session_ipc_once(
    path: Path,
    op: str,
    args: dict[str, Any],
    *,
    timeout: float,
    operation_id: str | None,
) -> dict[str, Any]:
    transport = ipc_transport()
    if transport == "pipe":
        return await asyncio.to_thread(_call_pipe, path, op, args, timeout, operation_id)
    if transport == "none":
        raise _connect_failure(operation_id, "当前平台不支持会话 IPC")
    if not path.exists():
        raise _connect_failure(operation_id, "活跃会话 socket 不存在")
    try:
        open_connection = getattr(asyncio, "open_unix_connection", None)
        if open_connection is None:
            raise _unsupported_error()
        reader, writer = await asyncio.wait_for(
            open_connection(str(path), limit=_MAX_IPC_BYTES), timeout=5.0
        )
    except (OSError, TimeoutError) as exc:
        raise _connect_failure(operation_id, "无法连接活跃会话 socket") from exc
    try:
        writer.write(_request_payload(op, args, operation_id) + b"\n")
        await writer.drain()
        raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
        if not raw:
            raise _response_unavailable(operation_id, "会话 socket 返回空响应")
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise _response_unavailable(operation_id, "会话 socket 返回格式非法")
        return data
    except BranchControlError:
        raise
    except Exception as exc:
        raise _response_unavailable(operation_id, "会话 IPC 响应无法核实") from exc
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def call_session_ipc(
    path: Path,
    op: str,
    args: dict[str, Any],
    *,
    timeout: float = 310.0,
    operation_id: str | None = None,
    on_operation_id: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """调用活跃会话；变更请求生成宿主代际绑定的回执 ID，支持同 ID 重试。"""
    if operation_id is not None and (
        op not in _MUTATING_IPC_OPS
        or not isinstance(operation_id, str)
        or not _OPERATION_ID.fullmatch(operation_id)
    ):
        raise BranchControlError(IPC_OPERATION_CONFLICT, "非法 operation_id 或只读操作")
    if op in _MUTATING_IPC_OPS and operation_id is None:
        identity = await _call_session_ipc_once(
            path,
            "ipc.identity",
            {},
            timeout=min(timeout, 5.0),
            operation_id=None,
        )
        generation = identity.get("data", {})
        generation = generation.get("generation") if isinstance(generation, dict) else None
        if (
            not identity.get("ok")
            or not isinstance(generation, str)
            or not re.fullmatch(
                r"[0-9a-f]{32}",
                generation,
            )
        ):
            raise BranchControlError(
                IPC_RESPONSE_UNAVAILABLE,
                "宿主不支持变更操作回执协议，未发送变更请求；请升级宿主",
            )
        operation_id = generation + "." + secrets.token_hex(16)
    if operation_id is not None and on_operation_id is not None:
        # Publish before sending the mutation so a caller can retain the ID
        # even if its own task or process is interrupted during transmission.
        on_operation_id(operation_id)
    result = await _call_session_ipc_once(
        path,
        op,
        args,
        timeout=timeout,
        operation_id=operation_id,
    )
    if operation_id is not None:
        data = result.get("data")
        reported_id = result.get("operation_id") or (
            data.get("operation_id") if isinstance(data, dict) else None
        )
        if reported_id != operation_id:
            raise _unknown_outcome(operation_id, "宿主未返回匹配的操作回执")
        result.setdefault("operation_id", operation_id)
    return result


def find_active_session_socket(root: Path, session_id: str | None = None) -> Path:
    """按 session_id（或最新修改时间）定位活跃会话的控制端点。"""
    transport = ipc_transport()
    if transport == "none":
        raise _unsupported_error()
    if session_id:
        return socket_path_for(root, session_id)
    resolved = root.resolve()
    from xsgent.paths import workspace_runtime_dir

    run_dirs = [workspace_runtime_dir(resolved) / "run"]
    if transport == "unix":
        run_dirs.append(_fallback_ipc_dir(resolved))
    pattern = "*.pipe" if transport == "pipe" else "*.sock"
    socks = sorted(
        (path for directory in run_dirs if directory.is_dir() for path in directory.glob(pattern)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not socks:
        raise BranchControlError(
            HOST_NOT_RUNNING,
            "没有运行中的会话控制端点",
            next_action=_OFFLINE_ACTION,
        )
    return socks[0]
