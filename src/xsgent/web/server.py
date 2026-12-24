"""Web 服务：静态页面、令牌登录、WebSocket（操作与事件、终端）、文件上传下载。

安全边界：网页等同于本机 shell，所以除登录页外的一切都要令牌。令牌换成 HttpOnly Cookie；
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
import os
import secrets
import socket
import sys
import tempfile
import webbrowser
from collections.abc import AsyncIterator, Sequence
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

from xsgent.agent.sandbox_linux import select_sandbox_provider
from xsgent.agent.session import SESSION_ID_PATTERN, SessionError, SessionStore
from xsgent.app import downloads
from xsgent.config import Settings, xsgent_home
from xsgent.extensions.runtime import ExtensionRuntime
from xsgent.logs import get_logger, install_asyncio_handler
from xsgent.model_catalog import ModelListError
from xsgent.remote.active import workspace_for
from xsgent.remote.protocol import RemoteError
from xsgent.terminal import TerminalError, TerminalPool, ssh_spec, workspace_spec
from xsgent.web.hub import Client, Hub, HubError, View
from xsgent.web.preview import OfficePdfCache, PreviewError, inline_response_meta

_log = get_logger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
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
<h1>✦ xSgent</h1><p>请输入访问令牌：在启动 <code>xsgent web</code> 的终端里，或
<code>~/.xsgent/web-token</code> 文件中。</p><p class="error">{error}</p>
<input type="password" name="token" aria-label="访问令牌" autocomplete="current-password" autofocus>
<button class="primary">登录</button></form></body></html>"""


def create_app(hub: Hub, token: str) -> Starlette:
    auth = _Auth(token)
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
        if auth.token_ok(request.query_params.get("token", "")):
            return signed_in(request)  # 换成 Cookie 并把令牌从地址栏去掉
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

    def view_for(request: Request) -> View:
        view = hub.views.get(request.query_params.get("session", ""))
        if view is None:
            raise HubError("会话还没打开，请刷新页面")
        return view

    async def download(request: Request) -> Response:
        """单个文件原样发送；目录边打包边发（zip）。能不能下由 ``downloads.plan`` 统一把关。"""
        if not auth.allowed(request):
            return PlainTextResponse("未登录", status_code=401)
        try:
            view = view_for(request)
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
            view = view_for(request)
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
            view = view_for(request)
            if workspace_for(view.root) is not None:
                return JSONResponse(
                    {"error": "远程工作区暂不支持服务端 LibreOffice 转换，请下载后查看"},
                    status_code=501,
                )
            if not office_pdfs.available():
                return JSONResponse(
                    {"error": "本机未安装 LibreOffice，无法服务端转换"},
                    status_code=501,
                )
            plan = await asyncio.to_thread(
                downloads.plan, view.root, request.query_params.get("path", "")
            )
            if plan.folder:
                raise HubError("目录不能转换为 PDF")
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

    async def upload(request: Request) -> Response:
        """请求体就是文件内容；先写临时文件再改名，中途断开不会留下半个文件。"""
        if not auth.allowed(request) or not _same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            view = view_for(request)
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

    def _resolve_audit_session_id(raw_sid: str) -> str:
        sid = raw_sid.strip()
        if not sid:
            raise HubError("缺少 session_id")
        if sid in hub.views:
            return hub.views[sid].session.id
        if not SESSION_ID_PATTERN.fullmatch(sid):
            raise HubError(f"非法的会话 ID：{sid}")
        path = hub.store.path_for(sid)
        if not path.is_file():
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

    async def audit_data(request: Request) -> Response:
        """返回脱敏后的会话审计 JSON（支持任意历史会话，附带统一 view_model）。"""
        if not auth.allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            raw_sid = (
                request.query_params.get("session_id")
                or request.query_params.get("session")
                or ""
            ).strip()
            sid = _resolve_audit_session_id(raw_sid) if raw_sid else view_for(request).session.id
            from xsgent.app.audit import build_audit_view_model, prepare_export_audit

            profile = request.query_params.get("redact", "standard")
            if profile not in ("standard", "strict"):
                profile = "standard"
            audit_doc, _ = await asyncio.to_thread(
                prepare_export_audit,
                hub.store,
                sid,
                profile=profile,  # type: ignore[arg-type]
            )
            audit_doc["view_model"] = build_audit_view_model(audit_doc)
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

            multi = await asyncio.to_thread(_build)
            return JSONResponse(multi)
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
            return JSONResponse(
                {"session_id": sid, "name": name, "dry_run": dry_run, **result}
            )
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

            report = await asyncio.to_thread(_build_compare)
            return JSONResponse(report)
        except _USER_ERRORS as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def audit_export_route(request: Request) -> Response:
        """导出并下载会话审计包（json / html / md / bundle，支持任意历史会话）。"""
        if not auth.allowed(request):
            return PlainTextResponse("未登录", status_code=401)
        try:
            raw_sid = (
                request.query_params.get("session_id")
                or request.query_params.get("session")
                or ""
            ).strip()
            sid = _resolve_audit_session_id(raw_sid) if raw_sid else view_for(request).session.id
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
        client = Client()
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
            view = hub.views.get(socket.query_params.get("session", ""))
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
            Route("/", index),
            Route("/login", login, methods=["POST"]),
            Route("/api/download", download),
            Route("/api/file", preview_file),
            Route("/api/office-pdf", office_pdf),
            Route("/api/upload", upload, methods=["POST"]),
            Route("/api/audit/data", audit_data),
            Route("/api/audit/multi", audit_multi_data),
            Route("/api/audit/compare", audit_compare_data),
            Route("/api/audit/review", audit_review_route, methods=["POST"]),
            Route("/api/audit/to-eval", audit_to_eval_route, methods=["POST"]),
            Route("/api/audit/export", audit_export_route),
            WebSocketRoute("/ws", control),
            WebSocketRoute("/ws/terminal", terminal),
            Mount("/static", StaticFiles(directory=STATIC_DIR)),
        ],
        middleware=[Middleware(_SecurityHeaders)],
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


def serve(
    settings: Settings,
    root: Path,
    *,
    hosts: Sequence[str],
    port: int,
    open_browser: bool,
    tls: tuple[str, str] | None = None,
) -> None:
    """启动服务并一直运行到 Ctrl+C / SIGTERM。"""
    listeners: list[socket.socket] = []
    for host in dict.fromkeys(hosts):
        listeners.append(_listen(host, port))
        port = listeners[0].getsockname()[1]  # --port 0 时各地址使用同一个端口
    bound = [listener.getsockname()[0] for listener in listeners]
    token = load_token()
    hub = Hub(
        settings=settings,
        root=root,
        store=SessionStore(),
        provider=select_sandbox_provider(),
        extensions=ExtensionRuntime.create(settings, root),
    )
    urls = [f"{'https' if tls else 'http'}://{_url_host(name)}:{port}/" for name in bound]
    if sys.stdout.isatty():
        shown = [f"{url}?token={token}" for url in urls]
        hint = "按 Ctrl+C 停止。"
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
    _log.info("Web 启动 %s 端口=%d root=%s", bound, port, root)
    if open_browser and (os.name == "nt" or os.environ.get("DISPLAY") or _is_macos()):
        with contextlib.suppress(webbrowser.Error):
            webbrowser.open(f"{urls[0]}?token={token}")
    config = uvicorn.Config(
        create_app(hub, token),
        log_level="warning",
        access_log=False,  # 访问日志会带上地址里的令牌
        ws="websockets-sansio",
        ws_max_size=16 * 1024 * 1024,
        timeout_graceful_shutdown=3,
        ssl_certfile=tls[0] if tls else None,
        ssl_keyfile=tls[1] if tls else None,
    )
    with contextlib.suppress(KeyboardInterrupt):  # Ctrl+C 是正常的停止方式，已完成收尾
        uvicorn.Server(config).run(sockets=listeners)


def _is_macos() -> bool:
    return sys.platform == "darwin"
