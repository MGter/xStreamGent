"""Web 服务：静态页面、令牌登录、WebSocket（操作与事件、终端）、文件上传下载。

安全边界：除登录页和本机健康挑战外都需认证。桌面关停使用一次性签名，网页使用 HttpOnly Cookie；
有副作用的入口（WebSocket、POST）另外要求 Origin 与访问地址一致，同主机其他端口上的页面
也不能借用户的 Cookie 操作。
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import socket
import sys
import tempfile
import time
import webbrowser
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import click
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from xsgent.agent.sandbox_linux import select_sandbox_provider
from xsgent.agent.session import SESSION_ID_PATTERN, SessionError, SessionStore
from xsgent.app.pairing import PairingTicketVerifier, create_pairing_ticket
from xsgent.config import Settings, xsgent_home
from xsgent.extensions.runtime import ExtensionRuntime
from xsgent.logs import get_logger, install_asyncio_handler
from xsgent.model_catalog import ModelListError
from xsgent.remote.protocol import RemoteError
from xsgent.terminal import TerminalPool
from xsgent.web.hub import Hub, HubError, View
from xsgent.web.network import WebNetworkPolicy
from xsgent.web.preview import (
    OfficePdfCache,
)
from xsgent.web.routes.auth import WebAuth
from xsgent.web.static_assets import DynamicStaticFiles

_log = get_logger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
# Windows 注册表常缺少 .mjs 映射，guess_type 会退回 text/plain，浏览器对 ES 模块做严格
# MIME 校验会直接拒绝加载，导致整页脚本不执行；这里显式登记（与平台无关，覆盖坏配置）。
mimetypes.add_type("text/javascript", ".mjs")
_IP_FREEBIND, _IPV6_FREEBIND = 15, 78  # linux/in.h、in6.h；标准库没有导出
_COOKIE_MAX_AGE = 30 * 24 * 3600
_CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
# 这些异常的文字本来就是写给用户看的，直接显示；其余的只记日志
_USER_ERRORS = (HubError, SessionError, RemoteError, ModelListError, OSError, ValueError)


def load_token() -> str:
    """读取或生成访问令牌（``~/.xsgent/web-token``，仅本人可读）；重启后保持登录。"""
    path = xsgent_home() / "web-token"
    with contextlib.suppress(OSError):
        token = path.read_text("utf-8").strip()
        if len(token) >= 32:
            path.chmod(0o600)
            return token
    token = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        stream.write(token + "\n")
    return token


def _same_origin(connection: HTTPConnection) -> bool:
    origin = connection.headers.get("origin")
    return origin is not None and urlsplit(origin).netloc == connection.headers.get("host")


class _IPAccessControl:
    """来源 IP 黑白名单 / 内网模式实时拦截中间件（覆盖 HTTP 与 WebSocket）。"""

    def __init__(self, app: ASGIApp, policy: WebNetworkPolicy) -> None:
        self._app = app
        self._policy = policy

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        decision = self._policy.check_scope(scope)
        if decision.allowed:
            await self._app(scope, receive, send)
            return
        _log.warning(
            "IP 访问控制拦截 %s（%s）", decision.normalized_ip or "unknown", decision.reason
        )
        if scope_type == "websocket":
            await send({"type": "websocket.close", "code": 4403})
            return
        body = (
            f"访问被拒绝：来源 IP（{decision.normalized_ip or '未知'}）不在允许范围内。"
        ).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


class _SecurityHeaders:
    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {key.lower() for key, _ in headers}
                defaults = (
                    (b"content-security-policy", _CSP.encode()),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"cache-control", b"no-cache"),
                )
                for key, value in defaults:
                    if key not in present:
                        headers.append((key, value))
                message["headers"] = headers
            await send(message)

        await self._app(scope, receive, send_with_headers if scope["type"] == "http" else send)


_LOGIN_PAGE = """<!DOCTYPE html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>xSgent 登录</title>
<link rel="stylesheet" href="/static/app.css"><body class="login">
<form method="post" action="/login">
<h1>✦ xSgent</h1><p>请打开启动 <code>xsgent web</code> 时显示的配对链接，或输入
<code>~/.xsgent/web-token</code> 文件中的访问令牌。</p><p class="error">{error}</p>
<input type="password" name="token" aria-label="访问令牌" autocomplete="current-password" autofocus>
<button class="primary">登录</button></form></body></html>"""


def create_app(
    hub: Hub,
    token: str,
    *,
    network_policy: WebNetworkPolicy | None = None,
) -> Starlette:
    policy = network_policy or getattr(hub, "network_policy", None) or WebNetworkPolicy()
    hub.network_policy = policy
    auth = WebAuth(token)
    tickets = PairingTicketVerifier(token)
    instance = os.environ.pop("XSGENT_DESKTOP_INSTANCE", None)
    terminals = TerminalPool()
    from xsgent.web.update_control import UpdateAdmission, UpdateControl

    update_control = UpdateControl(hub, terminals)
    hub.update_control = update_control
    from xsgent.app.evaluation import EvaluationControl

    evaluation = EvaluationControl()
    update_control.evaluation_busy = evaluation.is_busy
    update_control.evaluation_source_sync = evaluation.source_sync
    office_pdfs = OfficePdfCache()
    new_file_mode = 0o666 & ~_umask()

    async def view_for(request: Request) -> View:
        view = await hub.get_view(request.query_params.get("session", ""))
        if view is None:
            raise HubError("会话还没打开，请刷新页面")
        return view

    def _resolve_audit_session_id(raw_sid: str) -> str:
        sid = raw_sid.strip()
        if not sid:
            raise HubError("缺少 session_id")
        if sid in hub.views:
            return hub.views[sid].session.id
        if not SESSION_ID_PATTERN.fullmatch(sid):
            raise HubError(f"非法的会话 ID：{sid}")
        if not hub.store.exists(sid):
            raise FileNotFoundError(f"找不到会话：{sid}")
        return sid

    async def _read_json_body(request: Request) -> dict[str, Any]:
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 128 * 1024:
                raise HubError("请求体过大")
        try:
            parsed = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HubError("JSON 格式不合法") from exc
        if not isinstance(parsed, dict):
            raise HubError("JSON 请求体必须是对象")
        return parsed

    from xsgent.web.routes.audit import AuditRouteBindings, make_audit_routes
    from xsgent.web.routes.auth import AuthRouteBindings, make_auth_routes
    from xsgent.web.routes.evaluation import make_evaluation_routes
    from xsgent.web.routes.files import FileRouteBindings, make_file_routes
    from xsgent.web.routes.presets import PresetRouteBindings, make_preset_routes
    from xsgent.web.routes.sessions import SessionRouteBindings, make_session_route_handlers
    from xsgent.web.routes.ws import WebSocketRouteBindings, make_ws_routes

    auth_routes = make_auth_routes(
        AuthRouteBindings(
            token=token,
            auth=auth,
            tickets=tickets,
            instance=instance,
            static_dir=STATIC_DIR,
            login_page=_LOGIN_PAGE,
            cookie_max_age=_COOKIE_MAX_AGE,
            is_loopback=_is_loopback,
        )
    )
    preset_routes = make_preset_routes(
        PresetRouteBindings(is_allowed=auth.allowed, same_origin=_same_origin)
    )
    file_routes = make_file_routes(
        FileRouteBindings(
            hub=hub,
            office_pdfs=office_pdfs,
            new_file_mode=new_file_mode,
            is_allowed=auth.allowed,
            same_origin=_same_origin,
            view_for=view_for,
            user_errors=_USER_ERRORS,
        )
    )
    audit_routes = make_audit_routes(
        AuditRouteBindings(
            hub=hub,
            is_allowed=auth.allowed,
            same_origin=_same_origin,
            resolve_session_id=_resolve_audit_session_id,
            view_for=view_for,
            read_json_body=_read_json_body,
            user_errors=_USER_ERRORS,
        )
    )
    session_freeze_route, session_unfreeze_route = make_session_route_handlers(
        SessionRouteBindings(
            is_allowed=auth.allowed,
            same_origin=_same_origin,
            resolve_session_id=_resolve_audit_session_id,
            read_json_body=_read_json_body,
        )
    )
    ws_routes = make_ws_routes(
        WebSocketRouteBindings(
            hub=hub,
            policy=policy,
            terminals=terminals,
            is_allowed=auth.allowed,
            same_origin=_same_origin,
            user_errors=_USER_ERRORS,
        )
    )

    from xsgent import __version__ as xsgent_version
    from xsgent.app.update_lifecycle import (
        detect_install_info,
        read_maintenance_state,
    )

    async def update_health(request: Request) -> JSONResponse:
        client_host = request.client.host if request.client else ""
        if not (_is_loopback(client_host) or auth.allowed(request)):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
        info = await asyncio.to_thread(detect_install_info)
        maint = await asyncio.to_thread(read_maintenance_state)
        return JSONResponse(
            {
                "ok": True,
                "version": xsgent_version,
                "installMode": info.install_mode,
                "updateSupported": info.update_supported,
                "writable": not maint.active,
                "readOnlyHealth": update_control.health,
                "maintenance": maint.to_dict(),
            }
        )

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        install_asyncio_handler(asyncio.get_running_loop(), echo=False)
        from xsgent.app.audit.scoped_export import cleanup_orphan_audit_temp_dirs

        with contextlib.suppress(OSError):
            await asyncio.to_thread(cleanup_orphan_audit_temp_dirs)
        update_control.start(app)
        try:
            yield
        finally:
            hub.begin_shutdown()
            # Freeze admission before closing resources, then drain independent owners.
            errors = await asyncio.gather(
                update_control.close(),
                asyncio.to_thread(evaluation.close),
                office_pdfs.aclose(),
                terminals.aclose(),
                hub.aclose(),
                return_exceptions=True,
            )
            for error in errors:
                if isinstance(error, BaseException):
                    raise error

    static_assets = DynamicStaticFiles(STATIC_DIR)

    async def web_assets_version(request: Request) -> JSONResponse:
        client_host = request.client.host if request.client else ""
        if not (_is_loopback(client_host) or auth.allowed(request)):
            return JSONResponse({"ok": False, "error": "forbidden"}, status_code=403)
        _, source, rev = await asyncio.to_thread(static_assets.current_info)
        return JSONResponse({"ok": True, "revision": rev, "source": source})

    return Starlette(
        routes=[
            *auth_routes,
            *file_routes,
            *preset_routes,
            *audit_routes,
            *make_evaluation_routes(
                evaluation, is_allowed=auth.allowed, same_origin=_same_origin,
                read_json_body=_read_json_body,
            ),
            Route(
                "/api/sessions/{session_id}/freeze", session_freeze_route, methods=["GET", "POST"]
            ),
            Route("/api/sessions/{session_id}/unfreeze", session_unfreeze_route, methods=["POST"]),
            Route("/api/update/health", update_health, methods=["GET"]),
            Route("/api/web/assets/version", web_assets_version, methods=["GET"]),
            *ws_routes,
            Mount("/static", static_assets),
        ],
        middleware=[
            Middleware(_IPAccessControl, policy=policy),
            Middleware(_SecurityHeaders),
            Middleware(UpdateAdmission, control=update_control),
        ],
        lifespan=lifespan,
    )


def _umask() -> int:
    current = os.umask(0o022)
    os.umask(current)
    return current


def _listen(host: str, port: int) -> socket.socket:
    """先占住端口再打印地址：端口被占用时给出能看懂的提示，``--port 0`` 也能得到真实端口。"""
    try:
        family, _, _, _, address = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0]
        listener = socket.socket(family, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(address)
        except OSError as exc:
            if exc.errno != errno.EADDRNOTAVAIL or sys.platform != "linux":
                raise
            # 开机时 Tailscale 等网卡可能还没就绪：先占住，地址出现后自动可用
            level = socket.IPPROTO_IPV6 if family == socket.AF_INET6 else socket.IPPROTO_IP
            option = _IPV6_FREEBIND if family == socket.AF_INET6 else _IP_FREEBIND
            listener.setsockopt(level, option, 1)
            listener.bind(address)
            click.echo(f"提示：本机现在没有地址 {host}，等它出现后才能从该地址访问。", err=True)
    except OSError as exc:
        raise click.ClickException(
            f"无法监听 {host}:{port}：{exc.strerror or exc}（可用 --port 换一个端口）"
        ) from exc
    return listener


def _url_host(address: str) -> str:
    if address in ("0.0.0.0", "::"):
        return "localhost"
    return f"[{address}]" if ":" in address else address


def _is_loopback(address: str) -> bool:
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


_DEFAULT_WEB_PORT = 5080
_PYTHON_BIN_RE = re.compile(r"^(?:python|pypy)(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)
_XSGENT_BIN_NAMES = frozenset({"xsgent", "xsgent.exe"})
_WEB_VALUE_OPTIONS = frozenset({"--host", "--cwd", "--tls-cert", "--tls-key"})
_PYTHON_NO_ARG_FLAGS = frozenset(
    {"-B", "-E", "-I", "-O", "-OO", "-P", "-S", "-b", "-bb", "-d", "-i", "-q", "-s", "-u", "-v"}
)
_PYTHON_ARG_FLAGS = frozenset({"-W", "-X"})


def _pid_file_path(port: int) -> Path:
    """Web 服务 PID 文件路径：``~/.xsgent/run/web-<port>.pid``。"""
    return xsgent_home() / "run" / f"web-{port}.pid"


def _write_pid_file(port: int, hosts: Sequence[str]) -> Path | None:
    """以 0600 权限原子写入 PID 文件；失败时仅记录告警，不阻断服务启动。"""
    path = _pid_file_path(port)
    payload = {
        "pid": os.getpid(),
        "port": port,
        "hosts": list(hosts),
        "started_at": datetime.now(UTC).isoformat(),
    }
    data = (json.dumps(payload, ensure_ascii=False) + "\n").encode()
    temp: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".web-{port}.pid.")
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.chmod(temp, 0o600)
        os.replace(temp, path)
        temp = None
        return path
    except OSError as exc:
        _log.warning("写入 Web PID 文件失败 %s：%s", path, exc)
        return None
    finally:
        if temp is not None:
            with contextlib.suppress(OSError):
                Path(temp).unlink(missing_ok=True)


def _read_pid_file(path: Path) -> dict[str, Any] | None:
    """安全读取 PID 文件内容；文件不存在或损坏时返回 None。"""
    try:
        raw = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _remove_pid_file(path: Path, *, expected_pid: int | None = None) -> None:
    """仅当 PID 文件记录的 pid 与 expected_pid（默认为当前进程）一致时删除它。"""
    target_pid = os.getpid() if expected_pid is None else expected_pid
    data = _read_pid_file(path)
    if data is None or data.get("pid") != target_pid:
        return
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def _pid_is_zombie(pid: int) -> bool:
    if sys.platform != "linux":
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text("utf-8", errors="replace")
    except OSError:
        return False
    right_paren = stat.rfind(")")
    if right_paren == -1:
        return False
    fields = stat[right_paren + 2 :].split()
    return bool(fields) and fields[0] == "Z"


def _pid_alive(pid: int) -> bool:
    """判断 PID 是否仍存活（Linux 下将已退出的僵尸进程视为不存活）。"""
    if pid <= 0 or _pid_is_zombie(pid):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _cmdline_for_pid(pid: int) -> list[str] | None:
    """读取指定 PID 的命令行参数列表；非 Linux 或不可读时返回 None。"""
    if sys.platform != "linux" or pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    stripped = raw.rstrip(b"\0")
    if not stripped:
        return None
    return [part.decode("utf-8", "replace") for part in stripped.split(b"\0")]


def _iter_proc_pids() -> list[int]:
    """Linux 下枚举当前用户拥有的其他进程 PID；其他平台返回空列表。"""
    if sys.platform != "linux":
        return []
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    my_uid = os.getuid()
    self_pid = os.getpid()
    pids: list[int] = []
    try:
        entries = list(proc.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid <= 0 or pid == self_pid:
            continue
        try:
            if entry.stat().st_uid != my_uid:
                continue
        except OSError:
            continue
        pids.append(pid)
    pids.sort()
    return pids


def _parse_web_port(args: Sequence[str], *, default: int = _DEFAULT_WEB_PORT) -> int | None:
    """从 ``xsgent web`` 子命令参数中解析端口；``--help`` 或非法端口返回 None。"""
    port = default
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in ("-h", "--help"):
            return None
        if arg == "--":
            break
        if arg == "--port":
            if index + 1 >= len(args):
                return None
            try:
                port = int(args[index + 1])
            except ValueError:
                return None
            index += 2
            continue
        if arg.startswith("--port="):
            try:
                port = int(arg.partition("=")[2])
            except ValueError:
                return None
            index += 1
            continue
        if arg in _WEB_VALUE_OPTIONS:
            index += 2
            continue
        index += 1
    return port


def _is_xsgent_web_cmdline(argv: Sequence[str], port: int) -> bool:
    """严格判定命令行是否为监听指定端口的 ``xsgent web`` 服务进程。"""
    if not argv or port <= 0:
        return False
    exe_name = os.path.basename(argv[0]).lower()
    sub_args: Sequence[str] | None = None

    if exe_name in _XSGENT_BIN_NAMES:
        if len(argv) >= 2 and argv[1] == "web":
            sub_args = argv[2:]
    elif _PYTHON_BIN_RE.match(exe_name):
        index = 1
        while index < len(argv):
            token = argv[index]
            if token == "-m":
                if (
                    index + 2 < len(argv)
                    and argv[index + 1] in ("xsgent", "xsgent.cli", "xsgent.__main__")
                    and argv[index + 2] == "web"
                ):
                    sub_args = argv[index + 3 :]
                break
            if token in ("-c", "--"):
                break
            if token in _PYTHON_ARG_FLAGS:
                index += 2
                continue
            if token in _PYTHON_NO_ARG_FLAGS:
                index += 1
                continue
            if token.startswith(("-W", "-X")) and len(token) > 2:
                index += 1
                continue
            if token.startswith("-"):
                return False
            if (
                os.path.basename(token).lower() in _XSGENT_BIN_NAMES
                and index + 1 < len(argv)
                and argv[index + 1] == "web"
            ):
                sub_args = argv[index + 2 :]
            break

    if sub_args is None:
        return False
    return _parse_web_port(sub_args) == port


def find_stale_web_pids(port: int) -> list[int]:
    """查找占用指定端口的旧 ``xsgent web`` 进程 PID（排除当前进程）。

    先核对 PID 文件，再在 Linux 下扫描同 UID 的 ``/proc/<pid>/cmdline`` 覆盖升级前启动的
    无 PID 文件旧进程；所有候选 PID 都必须通过命令行复核以防 PID 复用误杀。
    """
    if port <= 0:
        return []
    self_pid = os.getpid()
    found: list[int] = []
    seen: set[int] = set()

    def _consider(pid: int) -> None:
        if pid <= 0 or pid == self_pid or pid in seen:
            return
        if not _pid_alive(pid):
            return
        argv = _cmdline_for_pid(pid)
        if argv is None or not _is_xsgent_web_cmdline(argv, port):
            return
        seen.add(pid)
        found.append(pid)

    data = _read_pid_file(_pid_file_path(port))
    if data is not None:
        raw_pid = data.get("pid")
        if isinstance(raw_pid, int) and not isinstance(raw_pid, bool):
            _consider(raw_pid)

    for pid in _iter_proc_pids():
        _consider(pid)

    return found


def stop_stale_web_processes(
    port: int,
    *,
    timeout: float = 5.0,
    pids: Sequence[int] | None = None,
) -> list[int]:
    """安全停止占用指定端口的旧 ``xsgent web`` 进程，返回实际被终止的 PID 列表。

    先发送 SIGTERM 并每 0.1s 轮询是否退出；超过 ``timeout`` 仍存活的再发送 SIGKILL
    并短等回收。
    """
    self_pid = os.getpid()
    candidates = find_stale_web_pids(port) if pids is None else list(dict.fromkeys(pids))
    signaled: list[int] = []
    remaining: set[int] = set()

    for pid in candidates:
        if pid <= 0 or pid == self_pid or not _pid_alive(pid):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except OSError as exc:
            _log.warning("向旧 xsgent web 进程 %d 发送 SIGTERM 失败：%s", pid, exc)
            continue
        signaled.append(pid)
        remaining.add(pid)

    if not signaled:
        return []

    pid_text = ", ".join(map(str, signaled))
    _log.info("已向端口 %d 的旧 xsgent web 进程发送 SIGTERM：%s", port, pid_text)
    click.echo(f"正在停止占用端口 {port} 的旧 xsgent web 进程：{pid_text}…", err=True)

    terminated: set[int] = set()
    deadline = time.monotonic() + max(0.0, timeout)
    while remaining:
        exited = [pid for pid in remaining if not _pid_alive(pid)]
        for pid in exited:
            remaining.discard(pid)
            terminated.add(pid)
        if not remaining or time.monotonic() >= deadline:
            break
        time.sleep(0.1)

    if remaining:
        kill_sig = getattr(signal, "SIGKILL", signal.SIGTERM)
        force_list = sorted(remaining)
        force_text = ", ".join(map(str, force_list))
        _log.warning("旧 xsgent web 进程超时未退出，发送 SIGKILL：%s", force_text)
        click.echo(f"旧进程超时未退出，正在强制终止：{force_text}…", err=True)
        for pid in list(remaining):
            try:
                os.kill(pid, kill_sig)
            except ProcessLookupError:
                remaining.discard(pid)
                terminated.add(pid)
            except OSError as exc:
                _log.warning("向旧 xsgent web 进程 %d 发送 SIGKILL 失败：%s", pid, exc)
        kill_deadline = time.monotonic() + 1.0
        while remaining:
            exited = [pid for pid in remaining if not _pid_alive(pid)]
            for pid in exited:
                remaining.discard(pid)
                terminated.add(pid)
            if not remaining or time.monotonic() >= kill_deadline:
                break
            time.sleep(0.1)

    stopped = [pid for pid in signaled if pid in terminated]
    if stopped:
        pid_path = _pid_file_path(port)
        for pid in stopped:
            _remove_pid_file(pid_path, expected_pid=pid)
        stopped_text = ", ".join(map(str, stopped))
        _log.info("已停止端口 %d 的旧 xsgent web 进程：%s", port, stopped_text)
        click.echo(f"已清理旧的 xsgent web 进程：{stopped_text}", err=True)
    if remaining:
        left_text = ", ".join(map(str, sorted(remaining)))
        _log.warning("以下旧 xsgent web 进程仍未退出：%s", left_text)
        click.echo(f"警告：以下旧进程仍未退出：{left_text}", err=True)
    return stopped


def _close_listeners(listeners: Sequence[socket.socket]) -> None:
    for listener in listeners:
        with contextlib.suppress(OSError):
            listener.close()


def _bind_listeners(
    hosts: Sequence[str],
    port: int,
    *,
    replace_existing: bool,
) -> tuple[list[socket.socket], int]:
    """绑定全部监听地址；遇到端口占用时给出可操作提示，或按需清理旧服务后重试一次。"""
    unique_hosts = list(dict.fromkeys(hosts))
    for attempt in range(2):
        listeners: list[socket.socket] = []
        current_port = port
        try:
            for host in unique_hosts:
                listener = _listen(host, current_port)
                listeners.append(listener)
                current_port = listeners[0].getsockname()[1]  # --port 0 时各地址使用同一个端口
            return listeners, current_port
        except click.ClickException as exc:
            _close_listeners(listeners)
            cause = exc.__cause__
            if not (isinstance(cause, OSError) and cause.errno == errno.EADDRINUSE):
                raise
            stale_pids = find_stale_web_pids(current_port) if current_port > 0 else []
            if not stale_pids:
                raise
            pid_text = " ".join(map(str, stale_pids))
            if not replace_existing:
                raise click.ClickException(
                    f"端口 {current_port} 已被旧的 xsgent web 进程占用（PID：{pid_text}）。"
                    f"可先执行 kill {pid_text}，或加 --replace 自动清理并接管。"
                ) from cause
            if attempt > 0:
                raise click.ClickException(
                    f"清理旧 xsgent web 进程（PID：{pid_text}）后端口 {current_port} 仍被占用，"
                    f"无法接管：{cause.strerror or cause}（可用 --port 换一个端口）"
                ) from cause
            click.echo(
                f"检测到旧的 xsgent web 进程占用端口 {current_port}（PID：{pid_text}），"
                "正在清理并接管…",
                err=True,
            )
            stop_stale_web_processes(current_port, pids=stale_pids)
    raise AssertionError("unreachable")


def _restart_argv() -> tuple[str, list[str]]:
    """构造原地重启当前 Web 进程的可执行文件与参数列表。"""
    if getattr(sys, "frozen", False):
        return sys.executable, [sys.executable, *sys.argv[1:]]
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0 and not os.path.exists(argv0):
        resolved = shutil.which(argv0)
        if resolved:
            argv0 = resolved
    if argv0 and os.path.exists(argv0):
        return sys.executable, [sys.executable, argv0, *sys.argv[1:]]
    return sys.executable, [sys.executable, "-m", "xsgent", *sys.argv[1:]]


def serve(
    settings: Settings,
    root: Path,
    *,
    hosts: Sequence[str],
    port: int,
    open_browser: bool,
    tls: tuple[str, str] | None = None,
    replace_existing: bool = False,
) -> None:
    """启动服务并一直运行到 Ctrl+C / SIGTERM；支持从网页设置触发优雅重启。"""
    suppress_open = bool(os.environ.pop("XSGENT_WEB_NO_OPEN", ""))
    restart_port_raw = os.environ.pop("XSGENT_WEB_RESTART_PORT", "")
    initial_port = port
    if port == 0 and restart_port_raw.isdigit():
        port = int(restart_port_raw)
    should_open = open_browser and not suppress_open
    current_settings = settings
    current_hosts = list(hosts)
    current_port = port

    while True:
        desktop_instance = os.environ.get("XSGENT_DESKTOP_INSTANCE")
        listeners, bound_port = _bind_listeners(
            current_hosts, current_port, replace_existing=replace_existing
        )
        bound = [listener.getsockname()[0] for listener in listeners]
        pid_file: Path | None = None
        restart_requested = False
        try:
            pid_file = _write_pid_file(bound_port, bound)
            token = load_token()
            hub = Hub(
                settings=current_settings,
                root=root,
                store=SessionStore(),
                provider=select_sandbox_provider(),
                extensions=ExtensionRuntime.create(current_settings, root),
            )
            hub.runtime_bind_hosts = tuple(bound)
            hub.runtime_port = bound_port
            hub.network_policy = WebNetworkPolicy()
            server_ref: list[uvicorn.Server] = []

            def request_restart(_ref: list[uvicorn.Server] = server_ref) -> None:
                nonlocal restart_requested
                if restart_requested:
                    return
                restart_requested = True
                if not _ref:
                    return
                srv = _ref[0]
                try:
                    loop = asyncio.get_running_loop()
                    loop.call_later(0.15, setattr, srv, "should_exit", True)
                except RuntimeError:
                    srv.should_exit = True

            hub.request_restart = request_restart
            urls = [
                f"{'https' if tls else 'http'}://{_url_host(name)}:{bound_port}/" for name in bound
            ]
            if sys.stdout.isatty():
                shown = [f"{url}?ticket={create_pairing_ticket(token)}" for url in urls]
                hint = (
                    "配对链接 5 分钟内单次有效。也可在登录页输入 "
                    f"{xsgent_home() / 'web-token'} 文件中的令牌。按 Ctrl+C 停止。"
                )
            else:  # 作为服务运行时输出会进系统日志，不能带上令牌
                shown = urls
                hint = f"登录令牌在 {xsgent_home() / 'web-token'}"
            click.echo("\n".join(["xSgent Web：", *shown, f"工作目录：{root}", hint]))
            if not all(map(_is_loopback, bound)) and tls is None:
                click.echo(
                    "提示：正在监听非本机地址且没有启用 HTTPS，令牌与终端内容会明文传输；"
                    "请只在可信网络（如 Tailscale）中使用，或加 --tls-cert / --tls-key。",
                    err=True,
                )
            _log.info("Web 启动 %s 端口=%d root=%s", bound, bound_port, root)
            if should_open and (os.name == "nt" or os.environ.get("DISPLAY") or _is_macos()):
                with contextlib.suppress(webbrowser.Error):
                    webbrowser.open(f"{urls[0]}?ticket={create_pairing_ticket(token)}")
            app = create_app(hub, token)
            config = uvicorn.Config(
                app,
                proxy_headers=False,
                log_level="warning",
                access_log=False,  # 访问日志会带上地址里的令牌
                ws="websockets-sansio",
                ws_max_size=16 * 1024 * 1024,
                timeout_graceful_shutdown=30,
                ssl_certfile=tls[0] if tls else None,
                ssl_keyfile=tls[1] if tls else None,
            )
            server = uvicorn.Server(config)
            server_ref.append(server)
            if hasattr(app, "state"):
                app.state.on_shutdown = lambda _srv=server: setattr(_srv, "should_exit", True)
            with contextlib.suppress(KeyboardInterrupt):  # Ctrl+C 是正常的停止方式，已完成收尾
                server.run(sockets=listeners)
        finally:
            _close_listeners(listeners)
            if pid_file is not None:
                _remove_pid_file(pid_file)

        if not restart_requested:
            break
        _log.info("Web 服务正在重启…")
        click.echo("正在重启 xSgent Web 服务…", err=True)
        with contextlib.suppress(OSError):
            sys.stdout.flush()
            sys.stderr.flush()
        if desktop_instance:
            os.environ["XSGENT_DESKTOP_INSTANCE"] = desktop_instance
        if os.name != "nt":
            os.environ["XSGENT_WEB_NO_OPEN"] = "1"
            if initial_port == 0:
                os.environ["XSGENT_WEB_RESTART_PORT"] = str(bound_port)
            exe, argv = _restart_argv()
            try:
                os.execv(exe, argv)
            except OSError as exc:
                _log.warning("os.execv 重启失败，回退进程内重启：%s", exc)
        # Windows 或 execv 不可用时：在当前进程内重新加载配置与监听地址并重启
        from xsgent.config import ConfigError, load_settings
        from xsgent.web.network import load_web_network_config

        with contextlib.suppress(ConfigError):
            current_settings = load_settings(require_model=False)
        current_hosts = list(
            load_web_network_config().effective_bind_hosts(ensure_loopback=bool(desktop_instance))
        )
        current_port = bound_port
        should_open = False
        time.sleep(0.15)


def _is_macos() -> bool:
    return sys.platform == "darwin"
