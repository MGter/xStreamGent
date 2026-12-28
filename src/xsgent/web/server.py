"""Web 服务：静态页面、令牌登录、WebSocket（操作与事件、终端）、文件上传下载。

安全边界：除登录页和本机健康挑战外都需认证。桌面关停使用一次性签名，网页使用 HttpOnly Cookie；
有副作用的入口（WebSocket、POST）另外要求 Origin 与访问地址一致，同主机其他端口上的页面
也不能借用户的 Cookie 操作。
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import errno
import hashlib
import hmac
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
from urllib.parse import quote, urlsplit

import click
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection, Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect

from xsgent import __version__, persona
from xsgent.agent.sandbox_linux import select_sandbox_provider
from xsgent.agent.session import SESSION_ID_PATTERN, SessionError, SessionStore
from xsgent.app import downloads
from xsgent.app.pairing import PairingTicketVerifier, create_pairing_ticket
from xsgent.attachments import MAX_EXTERNAL_COPY_BYTES, format_size, save_uploaded_attachment
from xsgent.config import Settings, xsgent_home
from xsgent.extensions.runtime import ExtensionRuntime
from xsgent.logs import get_logger, install_asyncio_handler
from xsgent.model_catalog import ModelListError
from xsgent.remote.active import workspace_for
from xsgent.remote.protocol import RemoteError
from xsgent.terminal import TerminalError, TerminalPool, ssh_spec, workspace_spec
from xsgent.web.hub import Client, Hub, HubError, View
from xsgent.web.network import WebNetworkPolicy, extract_client_ip
from xsgent.web.preview import (
    OFFICE_PDF_SUFFIXES,
    OfficePdfCache,
    PreviewError,
    inline_response_meta,
)
from xsgent.web.read_cache import (
    sessions_dir_fingerprint,
    single_session_fingerprint,
)

_log = get_logger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
# Windows 注册表常缺少 .mjs 映射，guess_type 会退回 text/plain，浏览器对 ES 模块做严格
# MIME 校验会直接拒绝加载，导致整页脚本不执行；这里显式登记（与平台无关，覆盖坏配置）。
mimetypes.add_type("text/javascript", ".mjs")
_IP_FREEBIND, _IPV6_FREEBIND = 15, 78  # linux/in.h、in6.h；标准库没有导出
_COOKIE = "xsgent_web"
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


class _Auth:
    """令牌校验；Cookie 里放令牌的摘要，不直接存令牌本身。"""

    def __init__(self, token: str) -> None:
        self._token = token.encode()
        self.cookie_value = hashlib.sha256(b"xsgent-web:" + self._token).hexdigest()

    def token_ok(self, candidate: str) -> bool:
        return hmac.compare_digest(candidate.strip().encode(), self._token)

    @staticmethod
    def cookie_name(connection: HTTPConnection) -> str:
        """Cookie 不区分端口：名字带上端口，同一主机上的多个实例互不覆盖。"""
        return f"{_COOKIE}_{connection.url.port or 'default'}"

    def allowed(self, connection: HTTPConnection) -> bool:
        value = connection.cookies.get(self.cookie_name(connection), "")
        return hmac.compare_digest(value.encode(), self.cookie_value.encode())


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
    auth = _Auth(token)
    tickets = PairingTicketVerifier(token)
    instance = os.environ.pop("XSGENT_DESKTOP_INSTANCE", None)
    challenges: dict[str, float] = {}

    async def desktop_health(request: Request) -> Response:
        if not request.client or not _is_loopback(request.client.host) or not token:
            return Response(status_code=403)
        nonce = request.query_params.get("nonce", "")
        if not 8 <= len(nonce) <= 128:
            return Response(status_code=400)
        # 桌面探测绑定真实监听端口，拒绝其他端口转发挑战来冒充服务。
        if nonce.startswith("port-") and (
            not request.scope.get("server")
            or not nonce.startswith(f"port-{request.scope['server'][1]}-")
        ):
            return Response(status_code=403)
        proof = hmac.new(token.encode(), f"xsgent-health:{nonce}".encode(), "sha256")
        # 停止挑战由本进程签发，重启后自动失效，限制未消费挑战数。
        challenge = secrets.token_hex(24)
        if len(challenges) >= 256:
            challenges.pop(next(iter(challenges)))
        challenges[challenge] = time.monotonic() + 10
        return JSONResponse(
            {
                "service": "xsgent",
                "pid": os.getpid(),
                "nonce": nonce,
                "proof": proof.hexdigest(),
                "version": __version__,
                "challenge": challenge,
                "instance": instance,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def desktop_shutdown(request: Request) -> Response:
        if (
            not request.client
            or not _is_loopback(request.client.host)
            or "origin" in request.headers
        ):
            return Response(status_code=403)
        nonce = request.headers.get("x-xsgent-shutdown-nonce", "")
        proof = request.headers.get("x-xsgent-shutdown-proof", "")
        if challenges.get(nonce, 0) <= time.monotonic():
            return Response(status_code=403)
        expected = hmac.new(token.encode(), f"xsgent-shutdown:{nonce}".encode(), "sha256")
        if not hmac.compare_digest(expected.hexdigest().encode(), proof.encode()):
            return Response(status_code=403)
        del challenges[nonce]
        callback = getattr(request.app.state, "on_shutdown", None)
        if not callable(callback):
            return Response(status_code=501)
        callback()
        return JSONResponse({"ok": True})

    terminals = TerminalPool()
    office_pdfs = OfficePdfCache()
    new_file_mode = 0o666 & ~_umask()

    def signed_in(request: Request, target: str = "/") -> Response:
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            auth.cookie_name(request),
            auth.cookie_value,
            max_age=_COOKIE_MAX_AGE,
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
        )
        return response

    async def index(request: Request) -> Response:
        ticket = request.query_params.get("ticket")
        if ticket is not None:
            if tickets.verify_and_consume(ticket):
                return signed_in(request)  # 换成 Cookie 并把短期票据从地址栏去掉
            return HTMLResponse(
                _LOGIN_PAGE.format(error="配对链接已过期或已使用，请重新打开或输入访问令牌"),
                status_code=401,
            )
        if request.query_params.get("token") is not None:
            return HTMLResponse(
                _LOGIN_PAGE.format(error="已停用地址栏永久令牌，请在下方输入访问令牌"),
                status_code=401,
            )
        if not auth.allowed(request):
            return HTMLResponse(_LOGIN_PAGE.format(error=""), status_code=401)
        return FileResponse(STATIC_DIR / "index.html")

    async def login(request: Request) -> Response:
        # 登录表单只有一个短字段：限制长度并自己解析，不需要引入表单依赖
        from urllib.parse import parse_qs

        body = b""
        async for chunk in request.stream():
            body += chunk
            if len(body) > 4096:
                return PlainTextResponse("请求过大", status_code=413)
        if auth.token_ok(parse_qs(body.decode("utf-8", "replace")).get("token", [""])[0]):
            return signed_in(request)
        await asyncio.sleep(0.5)
        return HTMLResponse(_LOGIN_PAGE.format(error="令牌不正确"), status_code=401)

    async def view_for(request: Request) -> View:
        view = await hub.get_view(request.query_params.get("session", ""))
        if view is None:
            raise HubError("会话还没打开，请刷新页面")
        return view

    async def download(request: Request) -> Response:
        """单个文件原样发送；目录边打包边发（zip）。能不能下由 ``downloads.plan`` 统一把关。"""
        if not auth.allowed(request):
            return PlainTextResponse("未登录", status_code=401)
        try:
            view = await view_for(request)
            plan = await asyncio.to_thread(
                downloads.plan, view.root, request.query_params.get("path", "")
            )
            disposition = f"attachment; filename*=utf-8''{quote(plan.name, safe='')}"
            headers = {"content-disposition": disposition}
            if plan.folder:
                return StreamingResponse(
                    downloads.zip_chunks(plan.entries),
                    media_type="application/zip",
                    headers=headers,
                )
            workspace = workspace_for(view.root)
            if workspace is None:
                return FileResponse(
                    plan.path, filename=plan.name, media_type="application/octet-stream"
                )
            data = await asyncio.to_thread(workspace.read_bytes, plan.path, plan.size)
        except _USER_ERRORS as exc:
            return PlainTextResponse(str(exc), status_code=400)
        return Response(data, media_type="application/octet-stream", headers=headers)

    async def preview_file(request: Request) -> Response:
        """供浏览器查看器读取工作区内的单个文件。

        媒体与 PDF 内联返回（FileResponse 原生支持 Range 拖动进度）；SVG 与 HTML 强制
        ``sandbox`` CSP 避免同源脚本执行；其余格式按附件发送，防止浏览器误执行。
        """
        if not auth.allowed(request):
            return PlainTextResponse("未登录", status_code=401)
        try:
            view = await view_for(request)
            plan = await asyncio.to_thread(
                downloads.plan, view.root, request.query_params.get("path", "")
            )
            if plan.folder:
                raise HubError("目录不能内联预览")
            media_type, inline, csp = inline_response_meta(plan.path)
            kind = "inline" if inline else "attachment"
            headers = {
                "content-disposition": f"{kind}; filename*=utf-8''{quote(plan.name, safe='')}",
            }
            if csp is not None:
                headers["content-security-policy"] = csp
            workspace = workspace_for(view.root)
            if workspace is None:
                return FileResponse(
                    plan.path,
                    media_type=media_type,
                    headers=headers,
                )
            data = await asyncio.to_thread(workspace.read_bytes, plan.path, plan.size)
        except _USER_ERRORS as exc:
            return PlainTextResponse(str(exc), status_code=400)
        return Response(data, media_type=media_type, headers=headers)

    async def office_pdf(request: Request) -> Response:
        """用本机 LibreOffice 把 Office 文档转为 PDF 后内联返回（带缓存）。"""
        if not auth.allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            view = await view_for(request)
            if workspace_for(view.root) is not None:
                return JSONResponse(
                    {"error": "远程工作区暂不支持服务端 LibreOffice 转换，请下载后查看"},
                    status_code=501,
                )
            plan = await asyncio.to_thread(
                downloads.plan, view.root, request.query_params.get("path", "")
            )
            if plan.folder:
                raise HubError("目录不能转换为 PDF")
            if plan.path.suffix.lower() not in OFFICE_PDF_SUFFIXES:
                raise PreviewError("此文件类型不支持服务端 PDF 转换")
            if not office_pdfs.available():
                return JSONResponse(
                    {"error": "本机未安装 LibreOffice，无法服务端转换"},
                    status_code=501,
                )
            stat = await asyncio.to_thread(plan.path.stat)
            pdf_path = await office_pdfs.convert(plan.path, stat.st_mtime_ns, stat.st_size)
            pdf_name = f"{plan.path.stem}.pdf"
            headers = {
                "content-disposition": f"inline; filename*=utf-8''{quote(pdf_name, safe='')}",
                "content-security-policy": "frame-ancestors 'self'; object-src 'self'",
            }
            return FileResponse(pdf_path, media_type="application/pdf", headers=headers)
        except PreviewError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except _USER_ERRORS as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def avatar(request: Request) -> Response:
        """返回用户或助手头像（需要登录 Cookie；URL 带 mtime_ns 版本号可长期缓存）。"""
        if not auth.allowed(request):
            return PlainTextResponse("未登录", status_code=401)
        role = request.path_params.get("role", "")
        if role not in persona.AVATAR_ROLES:
            return PlainTextResponse("头像不存在", status_code=404)
        found = await asyncio.to_thread(persona.avatar_file, role)
        if found is None:
            return PlainTextResponse("头像不存在", status_code=404)
        path, media_type = found
        try:
            data = await asyncio.to_thread(path.read_bytes)
        except OSError:
            return PlainTextResponse("头像不存在", status_code=404)
        return Response(
            content=data,
            media_type=media_type,
            headers={"Cache-Control": "private, max-age=31536000, immutable"},
        )

    async def chat_upload_download(request: Request) -> Response:
        """下载当前会话已上传的对话附件（严格校验会话与文件名，防止路径穿越）。"""
        if not auth.allowed(request):
            return PlainTextResponse("未登录", status_code=401)
        try:
            view = await view_for(request)
        except _USER_ERRORS as exc:
            return PlainTextResponse(str(exc), status_code=400)
        name = request.query_params.get("name", "").strip()
        if (
            not name
            or "/" in name
            or "\\" in name
            or ".." in name
            or "\x00" in name
            or Path(name).name != name
        ):
            return PlainTextResponse("文件名不合法", status_code=400)
        uploads_dir = (xsgent_home() / "uploads" / view.session.id).resolve()
        target = (uploads_dir / name).resolve()
        if target.parent != uploads_dir or not target.is_file():
            return PlainTextResponse("附件不存在", status_code=404)
        disposition = f"attachment; filename*=utf-8''{quote(target.name, safe='')}"
        return FileResponse(
            target,
            headers={"content-disposition": disposition},
        )

    async def chat_upload(request: Request) -> Response:
        """接收（POST）或下载（GET）当前会话的对话附件。"""
        if request.method == "GET":
            return await chat_upload_download(request)
        if not auth.allowed(request) or not _same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            view = await view_for(request)
            name = request.query_params.get("name", "").strip() or "attachment"
            buf = bytearray()
            async for chunk in request.stream():
                if len(buf) + len(chunk) > MAX_EXTERNAL_COPY_BYTES:
                    return JSONResponse(
                        {"error": f"文件过大，上限 {format_size(MAX_EXTERNAL_COPY_BYTES)}"},
                        status_code=413,
                    )
                buf.extend(chunk)
            uploads_dir = xsgent_home() / "uploads" / view.session.id
            att = await asyncio.to_thread(
                save_uploaded_attachment, uploads_dir, name, bytes(buf), root=view.root
            )
        except _USER_ERRORS as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse(
            {
                "kind": att.kind,
                "name": att.name,
                "uploadName": att.upload_name,
                "mediaType": att.media_type,
                "size": att.size,
                "summary": att.summary(),
                "inlineText": att.text_content is not None,
                "dataUrl": att.data_url if att.kind == "image" else None,
            }
        )

    async def upload(request: Request) -> Response:
        """请求体就是文件内容；先写临时文件再改名，中途断开不会留下半个文件。"""
        if not auth.allowed(request) or not _same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            view = await view_for(request)
            if workspace_for(view.root) is not None:
                raise HubError("远程工作区暂不支持上传，请用 scp")
            folder = hub._path(view, dict(request.query_params))
            name = request.query_params.get("name", "")
            if not name or name in (".", "..") or "/" in name or "\0" in name:
                raise HubError("文件名不合法")
            if not folder.resolve(strict=True).is_relative_to(view.root) or not folder.is_dir():
                raise HubError("目录超出工作区")
            target = folder / name
            if os.path.lexists(target) and request.query_params.get("overwrite") != "1":
                return JSONResponse({"error": f"{name} 已存在", "exists": True}, status_code=409)
            if os.path.lexists(target) and (target.is_symlink() or not target.is_file()):
                raise HubError(f"{name} 不是普通文件，不能覆盖")
            mode = target.stat().st_mode & 0o777 if target.exists() else new_file_mode
            handle, temp = tempfile.mkstemp(dir=folder, prefix=".xsgent-upload-")
            try:
                with os.fdopen(handle, "wb") as stream:
                    async for chunk in request.stream():
                        await asyncio.to_thread(stream.write, chunk)
                os.chmod(temp, mode)
                os.replace(temp, target)
            finally:
                Path(temp).unlink(missing_ok=True)
        except _USER_ERRORS as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        _log.info("上传文件 %s", target)
        return JSONResponse({"name": name})

    _ALLOWED_REVIEW_VERDICTS = frozenset(
        {"approved", "flagged", "actionable", "resolved", "reopened"}
    )

    audit_cache = hub.read_cache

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

    async def session_freeze_route(request: Request) -> Response:
        """查询或暂停指定会话的执行进程（Session Freezing）。"""
        if not auth.allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

        sid = _resolve_audit_session_id(str(request.path_params.get("session_id") or ""))
        if request.method == "GET":
            return JSONResponse(DEFAULT_FREEZE_REGISTRY.snapshot(sid))
        if not _same_origin(request):
            return JSONResponse({"error": "非法来源"}, status_code=403)
        reason = ""
        with contextlib.suppress(Exception):
            body = await _read_json_body(request)
            reason = str(body.get("reason") or "")
        return JSONResponse(DEFAULT_FREEZE_REGISTRY.freeze(sid, reason=reason))

    async def session_unfreeze_route(request: Request) -> Response:
        """恢复已暂停的会话进程。"""
        if not auth.allowed(request) or not _same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

        sid = _resolve_audit_session_id(str(request.path_params.get("session_id") or ""))
        return JSONResponse(DEFAULT_FREEZE_REGISTRY.unfreeze(sid))

    async def audit_data(request: Request) -> Response:
        """返回脱敏后的会话审计 JSON（支持任意历史会话，附带统一 view_model）。"""
        if not auth.allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            raw_sid = (
                request.query_params.get("session_id") or request.query_params.get("session") or ""
            ).strip()
            sid = (
                _resolve_audit_session_id(raw_sid)
                if raw_sid
                else (await view_for(request)).session.id
            )
            from xsgent.app.audit import build_audit_view_model, prepare_export_audit

            profile = request.query_params.get("redact", "standard")
            if profile not in ("standard", "strict"):
                profile = "standard"
            force_refresh = request.query_params.get("refresh") in ("1", "true")
            fp = single_session_fingerprint(hub.store.directory, sid)

            async def _compute_single() -> dict[str, Any]:
                def _work() -> dict[str, Any]:
                    doc, _ = prepare_export_audit(
                        hub.store,
                        sid,
                        profile=profile,  # type: ignore[arg-type]
                    )
                    doc["view_model"] = build_audit_view_model(doc)
                    return doc

                return await asyncio.to_thread(_work)

            audit_doc = await audit_cache.get_or_compute(
                f"audit:single:{sid}:{profile}",
                fp,
                _compute_single,
                force_refresh=force_refresh,
            )
            return JSONResponse(audit_doc)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except _USER_ERRORS as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_multi_data(request: Request) -> Response:
        """返回脱敏后的跨会话统计与 RSI 趋势 JSON（附带 session_id 与统一 view_model）。"""
        if not auth.allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            from xsgent.app.audit import (
                build_multi_audit_view_model,
                build_multi_session_audit,
                parse_since_days,
                redact_audit_payload,
            )

            since = request.query_params.get("since", "14d")
            days = None if since == "all" else parse_since_days(since)
            archetype = request.query_params.get("archetype") or None
            profile = request.query_params.get("redact", "standard")
            if profile not in ("standard", "strict"):
                profile = "standard"
            include_benign = request.query_params.get("include_benign") in ("1", "true")

            def _build() -> dict[str, Any]:
                raw = build_multi_session_audit(
                    hub.store,
                    since_days=days,
                    archetype=archetype,
                    include_benign_cmds=include_benign,
                )
                cleaned, _ = redact_audit_payload(
                    raw,
                    profile=profile,  # type: ignore[arg-type]
                )
                rows = cleaned.get("sessions")
                if isinstance(rows, list):
                    cleaned["sessions"] = [
                        {**r, "session_id": r.get("session_id") or r.get("id")}
                        if isinstance(r, dict)
                        else r
                        for r in rows
                    ]
                cleaned["view_model"] = build_multi_audit_view_model(cleaned)
                return cleaned

            force_refresh = request.query_params.get("refresh") in ("1", "true")
            fp = sessions_dir_fingerprint(hub.store.directory)
            cache_key = f"audit:multi:{since}:{archetype or ''}:{profile}:{int(include_benign)}"
            multi = await audit_cache.get_or_compute(
                cache_key,
                fp,
                lambda: asyncio.to_thread(_build),
                force_refresh=force_refresh,
            )
            return JSONResponse(multi)
        except _USER_ERRORS as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_choices_data(request: Request) -> Response:
        """返回跨会话用户决策偏好审计（KPI、五视角评分、偏好画像与明细）。"""
        if not auth.allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            from xsgent.agent.choices import build_user_choice_audit
            from xsgent.app.audit import parse_since_days

            since = request.query_params.get("since", "30d")
            session_id = request.query_params.get("session", "").strip()
            days = None if (session_id or since == "all") else parse_since_days(since)
            data = await asyncio.to_thread(
                build_user_choice_audit,
                days=days,
                session_id=session_id or None,
            )
            return JSONResponse(data)
        except _USER_ERRORS as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_traces_data(request: Request) -> Response:
        """返回全链路运行轨迹审计（建议曝光/改写、压缩、截断、推理策略、MCP、恢复、定时任务、远端/沙箱）。"""
        if not auth.allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            from xsgent.agent.choices import load_choice_history
            from xsgent.agent.trace_audit import (
                build_lifecycle_traces_audit,
                load_global_trace,
            )
            from xsgent.app.audit import parse_since_days

            since = request.query_params.get("since", "30d")
            session_id = request.query_params.get("session", "").strip()
            session_only = request.query_params.get("session_only", "").strip().lower() in (
                "1",
                "true",
                "yes",
            )
            days = (
                None
                if (since == "all" or (session_id and session_only))
                else parse_since_days(since)
            )

            def _build() -> dict[str, Any]:
                sess_events = (
                    hub.store.read_events(session_id)
                    if session_id and hub.store.exists(session_id)
                    else []
                )
                if session_id and session_only:
                    scoped_global = [
                        ev
                        for ev in load_global_trace(since_days=None)
                        if str(ev.get("session_id") or "") == session_id
                    ]
                    return build_lifecycle_traces_audit(
                        session_events=sess_events,
                        choice_events=load_choice_history(days=None, session_id=session_id),
                        global_events=scoped_global,
                        since_days=None,
                    )
                return build_lifecycle_traces_audit(
                    session_events=sess_events,
                    choice_events=load_choice_history(days=days),
                    since_days=days,
                )

            data = await asyncio.to_thread(_build)
            return JSONResponse(data)
        except _USER_ERRORS as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_review_route(request: Request) -> Response:
        """记录人工审计结论（独立写入 audit-review.json）。"""
        if not auth.allowed(request) or not _same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await _read_json_body(request)
            sid = _resolve_audit_session_id(str(payload.get("session_id") or ""))
            verdict = str(payload.get("verdict") or "").strip().lower()
            if verdict not in _ALLOWED_REVIEW_VERDICTS:
                allowed = ", ".join(sorted(_ALLOWED_REVIEW_VERDICTS))
                raise HubError(f"非法的 verdict：{verdict or '（空）'}（可选：{allowed}）")
            note = str(payload.get("note") or "")
            raw_tags = payload.get("tags")
            tags = (
                [str(t).strip() for t in raw_tags if str(t).strip()]
                if isinstance(raw_tags, list)
                else []
            )
            linked_commit = str(payload.get("linked_commit") or "").strip() or None
            linked_eval_task = str(payload.get("linked_eval_task") or "").strip() or None

            from xsgent.app.audit import append_review_entry

            review_doc = await asyncio.to_thread(
                append_review_entry,
                hub.store,
                sid,
                verdict=verdict,
                reviewer="human",
                note=note,
                tags=tags,
                linked_commit=linked_commit,
                linked_eval_task=linked_eval_task,
            )
            audit_cache.invalidate_prefix("audit:")
            return JSONResponse({"session_id": sid, "review": review_doc})
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except _USER_ERRORS as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_to_eval_route(request: Request) -> Response:
        """将指定会话（或回合）脱敏转为回归评测任务骨架（支持 dry_run 预审）。"""
        if not auth.allowed(request) or not _same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            payload = await _read_json_body(request)
            sid = _resolve_audit_session_id(str(payload.get("session_id") or ""))
            name = str(payload.get("name") or "").strip() or f"audit-{sid[:12]}"
            turn_id = str(payload.get("turn_id") or "").strip() or None
            dry_run = bool(payload.get("dry_run", False))
            check_command = str(payload.get("check_command") or "").strip() or None
            candidate_root = hub.root / "evals" / "tasks"
            out_root = candidate_root if candidate_root.is_dir() else None

            from xsgent.app.audit import generate_eval_skeleton

            result = await asyncio.to_thread(
                generate_eval_skeleton,
                hub.store,
                sid,
                name=name,
                turn_id=turn_id,
                out_root=out_root,
                dry_run=dry_run,
                check_command=check_command,
            )
            return JSONResponse({"session_id": sid, "name": name, "dry_run": dry_run, **result})
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except _USER_ERRORS as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_compare_data(request: Request) -> Response:
        """返回脱敏后的 Harness Cohort 对比 JSON（设计 0013 §2.4）。"""
        if not auth.allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            from datetime import datetime

            from xsgent.app.audit import (
                build_cohort_comparison,
                parse_since_days,
                redact_audit_payload,
            )

            split_date = (request.query_params.get("split_date") or "").strip() or None
            from_commit = (request.query_params.get("from_commit") or "").strip() or None
            to_commit = (request.query_params.get("to_commit") or "").strip() or None
            from_version = (request.query_params.get("from_version") or "").strip() or None
            to_version = (request.query_params.get("to_version") or "").strip() or None
            since = (request.query_params.get("since") or "").strip() or None
            model = (request.query_params.get("model") or "").strip() or None
            archetype = (request.query_params.get("archetype") or "").strip() or None
            profile = request.query_params.get("redact", "standard")
            if profile not in ("standard", "strict"):
                profile = "standard"

            if not any([split_date, from_commit, to_commit, from_version, to_version]):
                return JSONResponse(
                    {
                        "error": (
                            "缺少切片参数：请提供 split_date、from_commit/to_commit "
                            "或 from_version/to_version 之一"
                        )
                    },
                    status_code=400,
                )
            if split_date is not None:
                try:
                    datetime.strptime(split_date, "%Y-%m-%d")
                except ValueError:
                    return JSONResponse(
                        {"error": f"split_date 格式须为 YYYY-MM-DD：{split_date}"},
                        status_code=400,
                    )

            since_days = (
                None if (since is None or since.lower() == "all") else parse_since_days(since)
            )

            def _build_compare() -> dict[str, Any]:
                raw = build_cohort_comparison(
                    hub.store,
                    split_date=split_date,
                    from_commit=from_commit,
                    to_commit=to_commit,
                    from_version=from_version,
                    to_version=to_version,
                    since_days=since_days,
                    model=model,
                    archetype=archetype,
                )
                cleaned, _ = redact_audit_payload(
                    raw,
                    profile=profile,  # type: ignore[arg-type]
                )
                return cleaned

            force_refresh = request.query_params.get("refresh") in ("1", "true")
            fp = sessions_dir_fingerprint(hub.store.directory)
            compare_key = (
                f"audit:compare:{split_date}:{from_commit}:{to_commit}:"
                f"{from_version}:{to_version}:{since}:{model}:{archetype}:{profile}"
            )
            report = await audit_cache.get_or_compute(
                compare_key,
                fp,
                lambda: asyncio.to_thread(_build_compare),
                force_refresh=force_refresh,
            )
            return JSONResponse(report)
        except _USER_ERRORS as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_export_route(request: Request) -> Response:
        """导出并下载会话审计包（json / html / md / bundle，支持任意历史会话）。"""
        if not auth.allowed(request):
            return PlainTextResponse("未登录", status_code=401)
        try:
            raw_sid = (
                request.query_params.get("session_id") or request.query_params.get("session") or ""
            ).strip()
            sid = (
                _resolve_audit_session_id(raw_sid)
                if raw_sid
                else (await view_for(request)).session.id
            )
            from xsgent.app.audit import default_audit_filename, export_session_audit

            fmt = request.query_params.get("format", "html")
            if fmt not in ("json", "html", "md", "bundle"):
                raise HubError(f"不支持的格式：{fmt}")
            profile = request.query_params.get("redact", "standard")
            if profile not in ("standard", "strict"):
                profile = "standard"
            filename = default_audit_filename(sid, fmt)  # type: ignore[arg-type]
            with tempfile.TemporaryDirectory(prefix="xsgent-audit-") as tmp:
                out_file = Path(tmp) / filename
                await asyncio.to_thread(
                    export_session_audit,
                    hub.store,
                    sid,
                    fmt=fmt,  # type: ignore[arg-type]
                    out_path=out_file,
                    profile=profile,  # type: ignore[arg-type]
                )
                data = out_file.read_bytes()
            media = {
                "json": "application/json; charset=utf-8",
                "html": "text/html; charset=utf-8",
                "md": "text/markdown; charset=utf-8",
                "bundle": "application/gzip",
            }[fmt]
            disposition = f"attachment; filename*=utf-8''{quote(filename, safe='')}"
            return Response(data, media_type=media, headers={"content-disposition": disposition})
        except FileNotFoundError as exc:
            return PlainTextResponse(str(exc), status_code=404)
        except _USER_ERRORS as exc:
            return PlainTextResponse(str(exc), status_code=400)

    async def refuse(socket: WebSocket) -> bool:
        if auth.allowed(socket) and _same_origin(socket):
            return False
        await socket.close(code=4401)
        return True

    async def control(socket: WebSocket) -> None:
        """操作通道：浏览器发 ``{id, op, args}``，服务端回 ``{re: id, …}`` 并推送事件。"""
        if await refuse(socket):
            return
        await socket.accept()
        client = Client(client_ip=extract_client_ip(socket.scope, policy.config))
        hub.clients.add(client)
        running: set[asyncio.Task[None]] = set()

        async def pump() -> None:
            while (event := await client.queue.get()) is not None:
                await socket.send_text(json.dumps(event, ensure_ascii=False))
            await socket.close(code=1013)  # 跟不上：让浏览器重连并重新取快照

        async def run(message: dict[str, Any]) -> None:
            reply: dict[str, Any] = {"re": message.get("id")}
            op, args = str(message.get("op")), message.get("args") or {}
            try:
                if not isinstance(args, dict):
                    raise HubError("参数不合法")
                reply["data"] = await hub.handle(client, op, args)
            except _USER_ERRORS as exc:
                reply["error"] = str(exc) or "操作超时"
                reply["extra"] = exc.extra if isinstance(exc, HubError) else {}
            except Exception as exc:
                _log.exception("操作 %s 失败", op)
                reply["error"] = f"内部错误：{exc!r}，详情见 ~/.xsgent/logs/xsgent.log"
            client.send(reply)

        sender = asyncio.create_task(pump())
        try:
            while True:
                message = json.loads(await socket.receive_text())
                if isinstance(message, dict):
                    task = asyncio.create_task(run(message))
                    running.add(task)
                    task.add_done_callback(running.discard)
        except (WebSocketDisconnect, RuntimeError, ValueError):
            pass
        finally:
            hub.clients.discard(client)
            for task in (sender, *running):
                task.cancel()

    async def terminal(socket: WebSocket) -> None:
        """终端通道：二进制帧是终端输入/输出，文本帧是 ``{resize: [列, 行]}`` 或 ``{close: true}``。

        ``close`` 结束这个 shell（浏览器的“重新打开”），随后同一个 key 连上来的是新的 shell。
        """
        if await refuse(socket):
            return
        await socket.accept()
        reader = None
        sender: asyncio.Task[None] | None = None
        try:
            view = await hub.get_view(socket.query_params.get("session", ""))
            target = socket.query_params.get("target", "")
            if view is None and not target:
                raise HubError("会话还没打开，请刷新页面")
            spec = ssh_spec(target) if target else workspace_spec(view.root)  # type: ignore[union-attr]
            # 每个终端面板一个编号：编号不同各开一个 shell，相同（复制出来的面板）就共用同一个
            slot = socket.query_params.get("slot", "")
            if slot:
                spec = dataclasses.replace(spec, key=f"{spec.key}#{slot[:40]}")
            columns = int(socket.query_params.get("columns", "80"))
            lines = int(socket.query_params.get("lines", "24"))
            session = terminals.get(spec, columns=columns, lines=lines)
            session.resize(columns, lines)
            reader = session.attach()
            # 回放里可能有光标位置等查询：告诉浏览器别再应答一遍，否则应答会变成 shell 的输入
            hello = {"title": spec.title, "replay": reader.replaying}
            await socket.send_text(json.dumps(hello, ensure_ascii=False))
            output = reader

            async def pump() -> None:
                while (data := await output.read()) is not None:
                    await socket.send_bytes(data)
                await socket.send_text(json.dumps({"exit": session.exit_code}))

            sender = asyncio.create_task(pump())
            while True:
                message = await socket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("bytes") is not None:
                    session.write(message["bytes"])
                elif message.get("text"):
                    request = json.loads(message["text"])
                    size = request.get("resize")
                    if isinstance(size, list) and len(size) == 2:
                        session.resize(int(size[0]), int(size[1]))
                    elif request.get("close"):  # 结束这个 shell；浏览器随后按原目标重新打开
                        await session.aclose()
        except (HubError, TerminalError, ValueError) as exc:
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                await socket.send_text(json.dumps({"error": str(exc)}, ensure_ascii=False))
                await socket.close()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            if reader is not None:
                reader.close()
            if sender is not None:
                sender.cancel()

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        del app
        install_asyncio_handler(asyncio.get_running_loop(), echo=False)
        hub.start()
        try:
            yield
        finally:
            office_pdfs.close()
            await terminals.aclose()
            await hub.aclose()

    return Starlette(
        routes=[
            Route("/api/desktop/health", desktop_health),
            Route("/api/desktop/shutdown", desktop_shutdown, methods=["POST"]),
            Route("/", index),
            Route("/login", login, methods=["POST"]),
            Route("/api/download", download),
            Route("/api/file", preview_file),
            Route("/api/office-pdf", office_pdf),
            Route("/api/avatar/{role}", avatar),
            Route("/api/chat-upload", chat_upload, methods=["GET", "POST"]),
            Route("/api/upload", upload, methods=["POST"]),
            Route("/api/audit/data", audit_data),
            Route("/api/audit/multi", audit_multi_data),
            Route("/api/audit/choices", audit_choices_data),
            Route("/api/audit/traces", audit_traces_data),
            Route("/api/audit/compare", audit_compare_data),
            Route("/api/audit/review", audit_review_route, methods=["POST"]),
            Route("/api/audit/to-eval", audit_to_eval_route, methods=["POST"]),
            Route("/api/audit/export", audit_export_route),
            Route(
                "/api/sessions/{session_id}/freeze", session_freeze_route, methods=["GET", "POST"]
            ),
            Route("/api/sessions/{session_id}/unfreeze", session_unfreeze_route, methods=["POST"]),
            WebSocketRoute("/ws", control),
            WebSocketRoute("/ws/terminal", terminal),
            Mount("/static", StaticFiles(directory=STATIC_DIR)),
        ],
        middleware=[Middleware(_IPAccessControl, policy=policy), Middleware(_SecurityHeaders)],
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
                timeout_graceful_shutdown=3,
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
