"""本地 CLI 与受管 Web 更新中心的统一 RPC 客户端（0046 U5-B，L3）。

严格分层约束：本模块位于 L3（``xsgent.app``），禁止导入 ``xsgent.web`` 或 ``xsgent.cli``。
所有控制面请求仅通过回环直连（禁用系统代理）、先 HMAC 身份挑战再发送端口作用域 Cookie、
并由独立后台 reader 协程持续排空非 ``re`` 异步广播帧。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import json
import os
import random
import secrets
import stat
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from websockets.asyncio.client import ClientConnection
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import WebSocketException
from websockets.typing import Origin

from xsgent.app.update import (
    EXIT_BUSY,
    EXIT_INSTALL_FAILED,
    EXIT_OK,
    EXIT_RECOVERY_REQUIRED,
    EXIT_ROLLED_BACK,
    EXIT_VERIFY_FAILED,
    UpdateService,
    normalize_update_proxy_url,
)
from xsgent.app.update_lifecycle import (
    CLI_UPDATE_PROTOCOL,
    detect_install_info,
    managed_root_dir,
    web_cookie_name,
    web_cookie_value,
)
from xsgent.config import xsgent_home

EXIT_CANCELLED = 25
EXIT_UNKNOWN = 26
EXIT_INTERRUPTED = 130

DEFAULT_WEB_PORT = 5080
MAX_TOKEN_BYTES = 4096
MAX_MARKER_BYTES = 16384
MAX_HEALTH_BYTES = 65536
MAX_WS_FRAME_BYTES = 4 * 1024 * 1024

ALLOWED_UPDATE_OPS = frozenset(
    {
        "update.status",
        "update.check",
        "update.install",
        "update.cancel",
        "update.rollback",
        "update.switch",
        "update.dev_branches",
        "update.dev_check",
        "update.dev_install",
    }
)

ACTIVE_UPDATE_STATES = frozenset(
    {
        "checking",
        "downloading",
        "verifying",
        "preparing",
        "waiting_idle",
        "draining",
        "switching",
        "starting",
        "health_check",
        "rollback",
    }
)

NON_CANCELLABLE_STATES = frozenset(
    {
        "switching",
        "starting",
        "health_check",
        "rollback",
    }
)


class UpdateClientError(RuntimeError):
    """CLI 更新客户端的结构化错误（携带稳定错误码与退出码）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "client_error",
        exit_code: int = 1,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.exit_code = exit_code
        self.details = dict(details or {})


@dataclass(frozen=True)
class ValidatedEndpoint:
    """经严格回环校验的 Web 控制端地址。"""

    scheme: str
    host: str
    port: int
    base_url: str
    origin: str
    ws_url: str


@dataclass(frozen=True)
class ReadyCandidate:
    """从 ``update/ready-*.json`` 发现的本机候选实例元数据。"""

    path: Path
    port: int
    pid: int
    version: str
    prefix: str
    mtime: float


@dataclass(frozen=True)
class HealthIdentity:
    """经 ``/api/desktop/health`` HMAC 挑战验明的本机服务身份。"""

    pid: int
    version: str
    instance: str | None


@dataclass(frozen=True)
class OutcomeVerdict:
    """更新事务观察与终态判定结果。"""

    terminal: bool
    outcome: str
    exit_code: int
    message: str
    status: dict[str, Any] = field(default_factory=dict)


def exit_code_for_error_code(code: str, *, default: int = 1) -> int:
    """将服务端或事务错误码映射为 CLI 退出码契约。"""
    normalized = (code or "").strip().lower()
    if normalized in ("busy", "revision_conflict", "writer_busy", "cannot_cancel"):
        return EXIT_BUSY
    if normalized == "verify_failed":
        return EXIT_VERIFY_FAILED
    if normalized in ("install_failed", "update_failed", "incompatible_data", "invalid_target"):
        return EXIT_INSTALL_FAILED
    if normalized in ("rolled_back", "health_failed"):
        return EXIT_ROLLED_BACK
    if normalized == "recovery_required":
        return EXIT_RECOVERY_REQUIRED
    if normalized == "cancelled":
        return EXIT_CANCELLED
    if normalized in ("request_unknown", "wait_timeout", "unknown", "interrupted"):
        return EXIT_UNKNOWN
    return default


def validate_operation_id(raw: str | None) -> str:
    """校验用户传入的 operationId（若为空则生成新的 UUID4）。"""
    if raw is None or not raw.strip():
        return uuid.uuid4().hex
    value = raw.strip()
    if len(value) < 8 or len(value) > 128 or any(ch.isspace() for ch in value):
        raise UpdateClientError(
            "operation-id 长度须在 8–128 之间且不能包含空白字符",
            code="invalid_argument",
            exit_code=2,
        )
    return value


def validate_loopback_url(raw: str) -> ValidatedEndpoint:
    """严格校验回环 HTTP/HTTPS 地址，拒绝非回环主机、userinfo、路径和查询串。"""
    text = (raw or "").strip()
    if not text:
        raise UpdateClientError("Web 服务地址不能为空", code="invalid_url", exit_code=2)
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError as exc:
        raise UpdateClientError("服务地址格式无效", code="invalid_url", exit_code=2) from exc
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise UpdateClientError(
            f"仅支持 http/https 回环地址，收到协议：{scheme or '(空)'}",
            code="invalid_url",
            exit_code=2,
        )
    if parsed.username is not None or parsed.password is not None:
        raise UpdateClientError(
            "服务地址不允许包含凭据（userinfo）", code="invalid_url", exit_code=2
        )
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise UpdateClientError(
            "服务地址只允许协议、回环主机和端口，不能包含路径或查询参数",
            code="invalid_url",
            exit_code=2,
        )
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise UpdateClientError("服务地址缺少主机名", code="invalid_url", exit_code=2)
    if host != "localhost":
        try:
            addr = ipaddress.ip_address(host)
        except ValueError as exc:
            raise UpdateClientError(
                f"仅允许连接本机回环地址（127.0.0.1 / ::1 / localhost），拒绝：{host}",
                code="invalid_url",
                exit_code=2,
            ) from exc
        if not addr.is_loopback:
            raise UpdateClientError(
                f"仅允许连接本机回环地址，拒绝外部地址：{host}",
                code="invalid_url",
                exit_code=2,
            )
    try:
        port = parsed.port if parsed.port is not None else (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise UpdateClientError("服务地址端口无效", code="invalid_url", exit_code=2) from exc
    if not (1 <= port <= 65535):
        raise UpdateClientError("服务地址端口超出 1..65535", code="invalid_url", exit_code=2)

    host_fmt = f"[{host}]" if ":" in host else host
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    authority = host_fmt if default_port else f"{host_fmt}:{port}"
    base_url = f"{scheme}://{authority}"
    ws_scheme = "wss" if scheme == "https" else "ws"
    ws_url = f"{ws_scheme}://{authority}/ws"
    return ValidatedEndpoint(
        scheme=scheme,
        host=host,
        port=port,
        base_url=base_url,
        origin=base_url,
        ws_url=ws_url,
    )


def _read_regular_owned_file(
    path: Path,
    *,
    max_bytes: int,
    require_private_mode: bool,
    missing_code: str,
    unsafe_code: str,
) -> str:
    try:
        lst = os.lstat(path)
    except FileNotFoundError as exc:
        raise UpdateClientError(f"未找到文件：{path}", code=missing_code, exit_code=1) from exc
    except OSError as exc:
        raise UpdateClientError(f"无法读取文件：{path}", code=unsafe_code, exit_code=1) from exc

    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise UpdateClientError(
            f"拒绝读取非普通文件或符号链接：{path}",
            code=unsafe_code,
            exit_code=1,
        )
    if lst.st_size > max_bytes:
        raise UpdateClientError(
            f"文件超出安全体积上限：{path}",
            code=unsafe_code,
            exit_code=1,
        )
    if hasattr(os, "getuid") and lst.st_uid != os.getuid():
        raise UpdateClientError(
            f"文件属主不匹配当前用户：{path}",
            code=unsafe_code,
            exit_code=1,
        )
    if require_private_mode and os.name == "posix" and (lst.st_mode & 0o077) != 0:
        raise UpdateClientError(
            f"凭据文件权限过宽（要求仅本人可读 0600）：{path}",
            code=unsafe_code,
            exit_code=1,
        )

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise UpdateClientError(f"打开文件失败：{path}", code=unsafe_code, exit_code=1) from exc
    try:
        fst = os.fstat(fd)
        if (
            not stat.S_ISREG(fst.st_mode)
            or fst.st_size > max_bytes
            or (fst.st_dev, fst.st_ino) != (lst.st_dev, lst.st_ino)
            or (require_private_mode and fst.st_nlink != 1)
        ):
            raise UpdateClientError(f"文件校验失败：{path}", code=unsafe_code, exit_code=1)
        if hasattr(os, "getuid") and fst.st_uid != os.getuid():
            raise UpdateClientError(f"文件属主校验失败：{path}", code=unsafe_code, exit_code=1)
        if require_private_mode and os.name == "posix" and (fst.st_mode & 0o077) != 0:
            raise UpdateClientError(f"凭据文件权限过宽：{path}", code=unsafe_code, exit_code=1)
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            content = stream.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise UpdateClientError(f"文件超出安全体积上限：{path}", code=unsafe_code)
        return content.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UpdateClientError(f"文件读取或编码校验失败：{path}", code=unsafe_code) from exc
    finally:
        if fd >= 0:
            os.close(fd)


def read_web_token(token_path: Path | None = None) -> str:
    """只读读取当前用户的 ``web-token``，绝不自动生成或覆写。"""
    path = token_path if token_path is not None else (xsgent_home() / "web-token")
    content = _read_regular_owned_file(
        path,
        max_bytes=MAX_TOKEN_BYTES,
        require_private_mode=True,
        missing_code="token_missing",
        unsafe_code="token_unsafe",
    )
    token = content.strip()
    if not token:
        raise UpdateClientError(
            f"Web 访问令牌文件为空：{path}",
            code="token_missing",
            exit_code=1,
        )
    return token


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    except OSError:
        return False
    return True


def discover_ready_candidates(managed_root: Path | None = None) -> list[ReadyCandidate]:
    """扫描同受管根下 ``update/ready-*.json``，仅返回有效、属主匹配且进程存活的候选。"""
    root = managed_root_dir(managed_root)
    update_dir = root / "update"
    if not update_dir.is_dir():
        return []
    candidates: list[ReadyCandidate] = []
    seen_ports: set[int] = set()
    for path in update_dir.glob("ready-*.json"):
        try:
            raw_text = _read_regular_owned_file(
                path,
                max_bytes=MAX_MARKER_BYTES,
                require_private_mode=False,
                missing_code="offline",
                unsafe_code="offline",
            )
            payload = json.loads(raw_text)
        except (UpdateClientError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        port = payload.get("port")
        pid = payload.get("pid")
        if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
            continue
        if not isinstance(pid, int) or isinstance(pid, bool) or not _pid_is_alive(pid):
            continue
        if port in seen_ports:
            continue
        seen_ports.add(port)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates.append(
            ReadyCandidate(
                path=path,
                port=port,
                pid=pid,
                version=str(payload.get("version") or ""),
                prefix=str(payload.get("prefix") or ""),
                mtime=mtime,
            )
        )
    return sorted(candidates, key=lambda candidate: candidate.mtime, reverse=True)


class _NoRedirectWebSocket(ws_connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # WebSocket libraries can follow HTTP redirects by default. Even if a
        # newer library strips auth headers, the peer is no longer verified.
        return exc


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """严格拒绝任何 HTTP 重定向，防止把认证请求诱导至跨 origin 地址。"""

    def redirect_request(  # type: ignore[override]
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        raise UpdateClientError(
            f"拒绝身份验证阶段的重定向响应（HTTP {code}）",
            code="identity_mismatch",
            exit_code=1,
        )


def _http_get_json_direct(url: str, *, timeout: float) -> tuple[int, dict[str, Any]]:
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _NoRedirectHandler(),
    )
    req = urllib.request.Request(
        url,
        method="GET",
        headers={"Accept": "application/json", "Cache-Control": "no-store"},
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200))
            body = resp.read(MAX_HEALTH_BYTES + 1)
    except urllib.error.HTTPError as exc:
        body = exc.read(MAX_HEALTH_BYTES + 1)
        try:
            parsed_err = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError:
            parsed_err = {}
        return int(exc.code), parsed_err if isinstance(parsed_err, dict) else {}
    except urllib.error.URLError as exc:
        raise UpdateClientError(
            f"无法连接本机 Web 服务：{exc.reason}",
            code="offline",
            exit_code=1,
        ) from exc
    except OSError as exc:
        raise UpdateClientError(
            f"连接本机 Web 服务失败：{exc}",
            code="offline",
            exit_code=1,
        ) from exc

    if len(body) > MAX_HEALTH_BYTES:
        raise UpdateClientError("健康检查响应超出体积上限", code="identity_mismatch", exit_code=1)
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UpdateClientError(
            "目标服务返回的不是合法 JSON", code="identity_mismatch", exit_code=1
        ) from exc
    if not isinstance(parsed, dict):
        raise UpdateClientError("目标服务返回格式不合法", code="identity_mismatch", exit_code=1)
    return status_code, parsed


def verify_desktop_health(
    endpoint: ValidatedEndpoint,
    token: str,
    *,
    timeout: float = 5.0,
) -> HealthIdentity:
    """先发 ``/api/desktop/health`` HMAC 挑战，验明服务身份与令牌一致性后才允许建连。"""
    nonce = f"port-{endpoint.port}-{secrets.token_hex(16)}"
    query = urllib.parse.urlencode({"nonce": nonce})
    url = f"{endpoint.base_url}/api/desktop/health?{query}"
    status_code, payload = _http_get_json_direct(url, timeout=timeout)
    if status_code == 503:
        raise UpdateClientError(
            str(payload.get("error") or "Web 服务正在维护或停止，请稍后重试"),
            code="maintenance",
            exit_code=EXIT_BUSY,
        )
    if status_code in (401, 403):
        raise UpdateClientError(
            "本机 Web 服务拒绝了身份挑战（非回环访问或未配置令牌）",
            code="auth_failed",
            exit_code=1,
        )
    if status_code != 200:
        raise UpdateClientError(
            f"目标端口返回 HTTP {status_code}，不是可用的 xsgent Web 实例",
            code="identity_mismatch",
            exit_code=1,
        )
    if payload.get("service") != "xsgent" or payload.get("nonce") != nonce:
        raise UpdateClientError(
            "目标端口服务身份不匹配，拒绝发送认证凭据",
            code="identity_mismatch",
            exit_code=1,
        )
    proof = payload.get("proof")
    if not isinstance(proof, str) or not proof:
        raise UpdateClientError(
            "目标服务未返回有效的 HMAC 证明",
            code="identity_mismatch",
            exit_code=1,
        )
    expected = hmac.new(
        token.encode("utf-8"),
        f"xsgent-health:{nonce}".encode(),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(proof, expected):
        raise UpdateClientError(
            "Web 访问令牌与运行中的服务不匹配，已中止连接",
            code="auth_failed",
            exit_code=1,
        )
    pid_val = payload.get("pid")
    return HealthIdentity(
        pid=int(pid_val) if isinstance(pid_val, int) and not isinstance(pid_val, bool) else 0,
        version=str(payload.get("version") or ""),
        instance=str(payload["instance"]) if payload.get("instance") is not None else None,
    )


class UpdateRpcClient:
    """面向 ``/ws`` 控制通道的异步 RPC 客户端（内置后台 reader 排空广播）。"""

    def __init__(
        self,
        endpoint: ValidatedEndpoint,
        token: str,
        identity: HealthIdentity,
        ws: ClientConnection,
    ) -> None:
        del token
        self.endpoint = endpoint
        self.identity = identity
        self._ws = ws
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._closed = False
        self._reader_task: asyncio.Task[None] = asyncio.create_task(
            self._read_loop(),
            name="xsgent-cli-update-ws-reader",
        )

    @classmethod
    async def connect(
        cls,
        endpoint: ValidatedEndpoint,
        token: str,
        *,
        timeout: float = 5.0,
    ) -> UpdateRpcClient:
        identity = await asyncio.to_thread(verify_desktop_health, endpoint, token, timeout=timeout)
        cookie = web_cookie_value(token)
        cookie_header = f"{web_cookie_name(endpoint.port)}={cookie}"
        if (endpoint.scheme, endpoint.port) in (("http", 80), ("https", 443)):
            # Host may omit the default port, matching WebAuth.cookie_name.
            cookie_header += f"; {web_cookie_name(None)}={cookie}"
        try:
            ws = await _NoRedirectWebSocket(
                endpoint.ws_url,
                origin=Origin(endpoint.origin),
                additional_headers={"Cookie": cookie_header},
                proxy=None,
                open_timeout=timeout,
                max_size=MAX_WS_FRAME_BYTES,
            )
        except (WebSocketException, OSError, TimeoutError) as exc:
            raise UpdateClientError(
                f"连接控制通道 /ws 失败：{exc}",
                code="offline",
                exit_code=1,
            ) from exc
        return cls(endpoint, token, identity, ws)

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                if not isinstance(raw, str):
                    continue
                try:
                    frame = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                req_id = frame.get("re")
                if not isinstance(req_id, str):
                    # 丢弃所有非 re 异步广播事件，避免活跃会话流塞满服务端发送队列触发 1013
                    continue
                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(frame)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._fail_pending(
                UpdateClientError(
                    f"控制通道连接已断开：{exc}",
                    code="disconnected",
                    exit_code=EXIT_UNKNOWN,
                )
            )
        else:
            self._fail_pending(
                UpdateClientError(
                    "控制通道连接已关闭",
                    code="disconnected",
                    exit_code=EXIT_UNKNOWN,
                )
            )
        finally:
            self._closed = True

    def _fail_pending(self, exc: UpdateClientError) -> None:
        for req_id, fut in list(self._pending.items()):
            self._pending.pop(req_id, None)
            if not fut.done():
                fut.set_exception(exc)

    async def call(
        self,
        op: str,
        args: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        is_mutation: bool = False,
    ) -> dict[str, Any]:
        if op not in ALLOWED_UPDATE_OPS:
            raise UpdateClientError(f"拒绝未授权的更新操作：{op}", code="invalid_op", exit_code=2)
        if self._closed:
            raise UpdateClientError("控制通道已关闭", code="offline", exit_code=1)

        req_id = f"cli-{uuid.uuid4().hex}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[req_id] = fut
        payload = json.dumps({"id": req_id, "op": op, "args": args or {}}, ensure_ascii=False)
        sent = False
        try:
            # A transport error during send may still mean the server accepted
            # the message. Once attempted, a write is never safe to retry blindly.
            sent = True
            async with asyncio.timeout(timeout):
                await self._ws.send(payload)
                frame = await fut
        except TimeoutError as exc:
            self._pending.pop(req_id, None)
            if is_mutation and sent:
                raise UpdateClientError(
                    "写请求等待响应超时，无法确认服务端是否已受理，请按原 operationId 查询状态",
                    code="request_unknown",
                    exit_code=EXIT_UNKNOWN,
                ) from exc
            raise UpdateClientError(
                f"请求 {op} 超时",
                code="timeout",
                exit_code=EXIT_UNKNOWN,
            ) from exc
        except UpdateClientError as exc:
            self._pending.pop(req_id, None)
            if is_mutation and sent and exc.code == "disconnected":
                raise UpdateClientError(
                    "写请求发送后连接断开，无法确认是否已受理，请按原 operationId 查询状态",
                    code="request_unknown",
                    exit_code=EXIT_UNKNOWN,
                ) from exc
            raise
        except (WebSocketException, OSError) as exc:
            self._pending.pop(req_id, None)
            if is_mutation and sent:
                raise UpdateClientError(
                    f"写请求发送后传输中断（{exc}），请按原 operationId 查询状态",
                    code="request_unknown",
                    exit_code=EXIT_UNKNOWN,
                ) from exc
            raise UpdateClientError(
                f"控制通道通信失败：{exc}",
                code="offline",
                exit_code=1,
            ) from exc

        error = frame.get("error")
        if error:
            raw_extra = frame.get("extra")
            extra: dict[str, Any] = raw_extra if isinstance(raw_extra, dict) else {}
            err_code = str(extra.get("code") or "rpc_error")
            raise UpdateClientError(
                str(error),
                code=err_code,
                exit_code=exit_code_for_error_code(err_code, default=1),
                details=extra,
            )
        data = frame.get("data")
        if not isinstance(data, dict):
            raise UpdateClientError(
                f"服务端返回了非预期的 {op} 响应结构",
                code="protocol_error",
                exit_code=EXIT_UNKNOWN,
            )
        return data

    async def close(self) -> None:
        self._closed = True
        self._reader_task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._reader_task
        with contextlib.suppress(Exception):
            await self._ws.close()
        self._fail_pending(UpdateClientError("客户端已关闭", code="closed", exit_code=1))


async def discover_and_connect(
    *,
    explicit_url: str | None = None,
    managed_root: Path | None = None,
    token: str | None = None,
    token_path: Path | None = None,
    timeout: float = 5.0,
    verify_managed_root: bool = True,
) -> tuple[UpdateRpcClient, dict[str, Any]]:
    """发现并认证唯一的本机 xsgent Web 实例，返回活跃客户端与初始 ``update.status``。"""
    root = managed_root_dir(managed_root)
    resolved_token = token if token is not None else read_web_token(token_path)

    env_url = os.environ.get("XSGENT_UPDATE_URL", "").strip()
    target_url = (explicit_url or "").strip() or env_url
    if target_url:
        endpoints = [validate_loopback_url(target_url)]
        explicit = True
    else:
        candidates = discover_ready_candidates(root)
        if candidates:
            endpoints = [
                validate_loopback_url(f"http://127.0.0.1:{cand.port}") for cand in candidates
            ]
        else:
            endpoints = [validate_loopback_url(f"http://127.0.0.1:{DEFAULT_WEB_PORT}")]
        explicit = False

    verified: list[tuple[UpdateRpcClient, dict[str, Any]]] = []
    last_error: UpdateClientError | None = None

    for endpoint in endpoints:
        client: UpdateRpcClient | None = None
        try:
            client = await UpdateRpcClient.connect(endpoint, resolved_token, timeout=timeout)
            status = await client.call("update.status", {}, timeout=timeout)
            if verify_managed_root:
                install = status.get("install")
                if isinstance(install, dict) and install.get("installMode") == "managed":
                    remote_root = str(install.get("managedRoot") or "").strip()
                    if not remote_root or Path(remote_root).resolve() != root:
                        await client.close()
                        raise UpdateClientError(
                            f"目标 Web 属于其他受管安装根（{remote_root or '未知'}），"
                            f"与当前根 {root} 不一致",
                            code="root_mismatch",
                            exit_code=1,
                        )
            verified.append((client, status))
        except UpdateClientError as exc:
            if client is not None:
                await client.close()
            last_error = exc
            if explicit:
                raise

    if len(verified) == 1:
        return verified[0]
    if len(verified) > 1:
        for client, _ in verified:
            await client.close()
        urls = ", ".join(c.endpoint.base_url for c, _ in verified)
        raise UpdateClientError(
            f"检测到多个运行中的本机 Web 实例（{urls}），请通过 --url 明确指定目标地址",
            code="ambiguous_instance",
            exit_code=1,
        )
    if last_error is not None:
        raise last_error
    raise UpdateClientError("未检测到运行中的本机 Web 服务", code="offline", exit_code=1)


def classify_update_outcome(
    status: dict[str, Any],
    *,
    operation_id: str = "",
    expected_action: str = "",
    expected_target_version: str = "",
    expected_target_commit: str = "",
    expected_target_dir: str = "",
    expected_channel: str = "",
) -> OutcomeVerdict:
    """按 0046 终态表判定事务当前是否仍在运行或已达可证实终态。"""
    state = str(status.get("state") or "")
    pending_action = str(status.get("pendingAction") or "")
    raw_maint = status.get("maintenance")
    maint: dict[str, Any] = raw_maint if isinstance(raw_maint, dict) else {}
    maint_active = bool(maint.get("active"))
    raw_err = status.get("lastError")
    last_error: dict[str, Any] = raw_err if isinstance(raw_err, dict) else {}
    err_code = str(last_error.get("code") or "")
    err_msg = str(last_error.get("message") or "")
    status_op_id = str(status.get("operationId") or "")

    if state == "recovery_required":
        return OutcomeVerdict(
            terminal=True,
            outcome="recovery_required",
            exit_code=EXIT_RECOVERY_REQUIRED,
            message=err_msg or "检测到需要人工恢复的更新状态，已禁止继续自动提交",
            status=status,
        )

    if operation_id and status_op_id != operation_id:
        if status_op_id:
            return OutcomeVerdict(
                terminal=True,
                outcome="unknown_overwritten",
                exit_code=EXIT_UNKNOWN,
                message=(
                    f"事务记录已被其他操作覆盖（当前 operationId={status_op_id}），"
                    f"无法确认 {operation_id} 的最终结果"
                ),
                status=status,
            )
        if not pending_action and not maint_active and state not in ACTIVE_UPDATE_STATES:
            return OutcomeVerdict(
                terminal=True,
                outcome="unknown_missing",
                exit_code=EXIT_UNKNOWN,
                message=f"当前状态未包含目标事务 {operation_id} 的持久证据，结果未知",
                status=status,
            )

    if pending_action or maint_active or state in ACTIVE_UPDATE_STATES:
        return OutcomeVerdict(
            terminal=False,
            outcome="in_progress",
            exit_code=EXIT_OK,
            message=f"事务进行中：{state or pending_action}",
            status=status,
        )

    if state == "staged":
        if err_code == "writer_busy":
            return OutcomeVerdict(
                terminal=True,
                outcome="writer_busy",
                exit_code=EXIT_BUSY,
                message=err_msg or "新版本已暂存，但存在其他写者占用；请关闭其他进程后重试",
                status=status,
            )
        return OutcomeVerdict(
            terminal=True,
            outcome="staged",
            exit_code=EXIT_BUSY,
            message=err_msg or "新版本已暂存但尚未切换",
            status=status,
        )

    raw_install = status.get("install")
    install: dict[str, Any] = raw_install if isinstance(raw_install, dict) else {}
    actual_version = str(install.get("version") or "")
    cur_dir = str(install.get("currentDir") or "")
    actual_dir = Path(cur_dir).name if cur_dir else ""
    actual_commit = str(status.get("currentCommit") or "")
    actual_channel = str(status.get("currentChannel") or "")

    if state == "committed":
        if err_code:
            return OutcomeVerdict(
                terminal=True,
                outcome="unknown_mismatch",
                exit_code=EXIT_UNKNOWN,
                message=f"事务处于 committed 但仍带错误码 {err_code}，无法确认成功",
                status=status,
            )
        mismatches: list[str] = []
        # A resumed wait may have lost the caller's expected values. Use the
        # journal's persisted target rather than trusting "committed" alone.
        expected_target_version = expected_target_version or str(status.get("targetVersion") or "")
        if not actual_version or not actual_dir:
            mismatches.append("当前运行收据不完整")
        if expected_target_version and actual_version != expected_target_version:
            mismatches.append(f"版本期望 {expected_target_version} 实际 {actual_version}")
        if expected_target_commit and actual_commit != expected_target_commit:
            mismatches.append(f"提交期望 {expected_target_commit[:12]} 实际 {actual_commit[:12]}")
        if expected_target_dir and actual_dir != expected_target_dir:
            mismatches.append(f"目录期望 {expected_target_dir} 实际 {actual_dir}")
        if expected_channel and actual_channel != expected_channel:
            mismatches.append(f"渠道期望 {expected_channel} 实际 {actual_channel}")
        if mismatches:
            return OutcomeVerdict(
                terminal=True,
                outcome="unknown_mismatch",
                exit_code=EXIT_UNKNOWN,
                message="目标收据核对不一致：" + "；".join(mismatches),
                status=status,
            )
        return OutcomeVerdict(
            terminal=True,
            outcome="committed",
            exit_code=EXIT_OK,
            message=f"已切换并验证生效：{actual_version or actual_dir}",
            status=status,
        )

    if state == "rolled_back":
        if (
            expected_action == "rollback" or (not expected_action and operation_id)
        ) and not err_code:
            if not actual_version or not actual_dir or (
                expected_target_dir and actual_dir != expected_target_dir
            ):
                return OutcomeVerdict(
                    terminal=True,
                    outcome="unknown_mismatch",
                    exit_code=EXIT_UNKNOWN,
                    message=f"回滚后目录不匹配：期望 {expected_target_dir}，实际 {actual_dir}",
                    status=status,
                )
            return OutcomeVerdict(
                terminal=True,
                outcome="rolled_back_intentional",
                exit_code=EXIT_OK,
                message=f"主动回滚成功，当前运行：{actual_version or actual_dir}",
                status=status,
            )
        return OutcomeVerdict(
            terminal=True,
            outcome="rolled_back_auto",
            exit_code=EXIT_ROLLED_BACK,
            message=err_msg or "新版本启动或探活失败，已自动回滚到旧版本",
            status=status,
        )

    if state == "idle":
        if err_code == "cancelled":
            return OutcomeVerdict(
                terminal=True,
                outcome="cancelled",
                exit_code=EXIT_CANCELLED,
                message=err_msg or "更新事务已取消，原版本未被替换",
                status=status,
            )
        if err_code:
            return OutcomeVerdict(
                terminal=True,
                outcome="failed",
                exit_code=exit_code_for_error_code(err_code, default=EXIT_INSTALL_FAILED),
                message=err_msg or f"更新失败（{err_code}），原版本未被替换",
                status=status,
            )
        if expected_action:
            return OutcomeVerdict(
                terminal=True,
                outcome="unknown",
                exit_code=EXIT_UNKNOWN,
                message="事务返回空闲且无提交记录，无法确认更新是否生效",
                status=status,
            )
        return OutcomeVerdict(
            terminal=True,
            outcome="idle",
            exit_code=EXIT_OK,
            message="当前无进行中的更新事务",
            status=status,
        )

    return OutcomeVerdict(
        terminal=True,
        outcome="unknown",
        exit_code=EXIT_UNKNOWN,
        message=f"未知更新状态：{state or '(空)'}",
        status=status,
    )


async def wait_for_operation(
    *,
    operation_id: str,
    explicit_url: str | None = None,
    managed_root: Path | None = None,
    token: str | None = None,
    token_path: Path | None = None,
    expected_action: str = "",
    expected_target_version: str = "",
    expected_target_commit: str = "",
    expected_target_dir: str = "",
    expected_channel: str = "",
    timeout_seconds: float = 900.0,
    poll_interval: float = 1.0,
    client: UpdateRpcClient | None = None,
    on_status: Callable[[dict[str, Any]], None] | None = None,
    verify_managed_root: bool = True,
) -> OutcomeVerdict:
    """持续轮询并断线重连，直至事务进入可证实终态或超时（超时不触发 cancel）。"""
    deadline = time.monotonic() + max(1.0, timeout_seconds)
    backoff = 1.0
    last_status: dict[str, Any] = {}
    last_sig: tuple[Any, ...] | None = None
    active_client = client
    owns_client = client is None

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return OutcomeVerdict(
                    terminal=True,
                    outcome="timeout",
                    exit_code=EXIT_UNKNOWN,
                    message=(
                        f"等待超时（已达 {int(timeout_seconds)} 秒），后台事务仍由监督器继续推进，"
                        "未执行取消；请稍后用 `xsgent update status` 或 `xsgent update wait` 复查"
                    ),
                    status=last_status,
                )

            try:
                if active_client is None:
                    active_client, status = await discover_and_connect(
                        explicit_url=explicit_url,
                        managed_root=managed_root,
                        token=token,
                        token_path=token_path,
                        timeout=min(5.0, remaining),
                        verify_managed_root=verify_managed_root,
                    )
                    owns_client = True
                else:
                    status = await active_client.call(
                        "update.status",
                        {},
                        timeout=min(10.0, remaining),
                    )
                backoff = 1.0
                last_status = status
                sig = (
                    status.get("state"),
                    status.get("stateRevision"),
                    status.get("pendingAction"),
                    status.get("cancelRequested"),
                )
                if on_status is not None and sig != last_sig:
                    last_sig = sig
                    on_status(status)

                verdict = classify_update_outcome(
                    status,
                    operation_id=operation_id,
                    expected_action=expected_action,
                    expected_target_version=expected_target_version,
                    expected_target_commit=expected_target_commit,
                    expected_target_dir=expected_target_dir,
                    expected_channel=expected_channel,
                )
                if verdict.terminal:
                    return verdict

                await asyncio.sleep(min(poll_interval, max(0.05, deadline - time.monotonic())))
            except UpdateClientError as exc:
                if exc.code in ("auth_failed", "identity_mismatch", "root_mismatch", "invalid_url"):
                    raise
                if active_client is not None:
                    if owns_client:
                        await active_client.close()
                    active_client = None
                sleep_for = min(
                    backoff + random.uniform(0.0, 0.25),
                    max(0.05, deadline - time.monotonic()),
                )
                backoff = min(5.0, backoff * 2.0)
                await asyncio.sleep(sleep_for)
    finally:
        if active_client is not None and owns_client:
            await active_client.close()


def has_systemd_user_unit() -> bool:
    """检查当前用户是否已配置 ``xsgent-web.service`` systemd 用户单元。"""
    xdg_config = os.environ.get("XDG_CONFIG_HOME", "").strip()
    base = Path(xdg_config).expanduser() if xdg_config else Path.home() / ".config"
    return (base / "systemd" / "user" / "xsgent-web.service").is_file()


def web_start_hints() -> list[str]:
    """生成离线时的本地 Web 启动指引（不自行启停服务）。"""
    hints = ["xsgent web --no-open"]
    if has_systemd_user_unit():
        hints.append("systemctl --user start xsgent-web")
    return hints


def check_cli_protocol_capability(managed_root: Path | None = None) -> tuple[bool, str]:
    """检查当前受管进程是否通过支持 ``rpc-v1`` 免锁协议的新版启动器运行。"""
    root = managed_root_dir(managed_root)
    info = detect_install_info(managed_root=root, verified_lifecycle=False)
    if info.install_mode != "managed":
        return True, ""
    if os.environ.get("XSGENT_UPDATE_CLI_PROTOCOL", "").strip() != CLI_UPDATE_PROTOCOL:
        return (
            False,
            "当前启动器尚未升级到免写者租约协议（rpc-v1），为避免更新切换自锁，"
            "已禁止 CLI 写操作；请按 0046 维护说明验证正式发行包并刷新固定 bootstrap，"
            "仅升级 Python wheel 不会改变启动器。",
        )
    receipt_path = root / "current" / "install-receipt.json"
    try:
        raw = json.loads(receipt_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict) or raw.get("cli_update_protocol") != CLI_UPDATE_PROTOCOL:
        return (
            False,
            "当前版本收据缺少 rpc-v1 能力声明，已禁止从 CLI 提交写操作；"
            "请使用已刷新 bootstrap 安装支持 rpc-v1 的版本；不得手工伪造收据。",
        )
    return True, ""


def read_local_offline_snapshot(managed_root: Path | None = None) -> dict[str, Any]:
    """Web 未运行时提供只读本地快照与启动指引（绝不写入任何文件）。"""
    root = managed_root_dir(managed_root)
    svc = UpdateService(managed_root=root, verified_lifecycle=False)
    snapshot = svc.status(client_ip="127.0.0.1")
    return {
        **snapshot,
        "webOnline": False,
        "readOnlyOffline": True,
        "startHints": web_start_hints(),
    }


def validate_download_proxy(proxy_url: str | None) -> str:
    """复用服务端 ``normalize_update_proxy_url`` 校验下载代理地址（仅允许无凭据回环）。"""
    if not proxy_url or not proxy_url.strip():
        return ""
    try:
        return normalize_update_proxy_url(proxy_url)
    except Exception as exc:
        raise UpdateClientError(str(exc), code="invalid_proxy", exit_code=2) from exc
