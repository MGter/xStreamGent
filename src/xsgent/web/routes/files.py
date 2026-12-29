"""文件下载、内联预览、Office PDF 转换、头像与上传 HTTP 路由分组（0038 38-R2）。"""

from __future__ import annotations

import asyncio
import os
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)
from starlette.routing import Route

from xsgent import persona
from xsgent.app import downloads
from xsgent.attachments import MAX_EXTERNAL_COPY_BYTES, format_size, save_uploaded_attachment
from xsgent.config import xsgent_home
from xsgent.logs import get_logger
from xsgent.remote.active import workspace_for
from xsgent.web.hub import Hub, HubError, View
from xsgent.web.preview import (
    OFFICE_PDF_SUFFIXES,
    OfficePdfCache,
    PreviewError,
    inline_response_meta,
)

_log = get_logger(__name__)


@dataclass(frozen=True)
class FileRouteBindings:
    """文件与附件 HTTP 路由所需的最小实例绑定。"""

    hub: Hub
    office_pdfs: OfficePdfCache
    new_file_mode: int
    is_allowed: Callable[[Request], bool]
    same_origin: Callable[[Request], bool]
    view_for: Callable[[Request], Awaitable[View]]
    user_errors: tuple[type[BaseException], ...]


def make_file_routes(bindings: FileRouteBindings) -> list[Route]:
    """构建下载、预览、Office 转 PDF、头像与文件/附件上传路由。"""
    hub = bindings.hub
    office_pdfs = bindings.office_pdfs
    new_file_mode = bindings.new_file_mode
    is_allowed = bindings.is_allowed
    same_origin = bindings.same_origin
    view_for = bindings.view_for
    user_errors = bindings.user_errors

    async def download(request: Request) -> Response:
        """单个文件原样发送；目录边打包边发（zip）。能不能下由 ``downloads.plan`` 统一把关。"""
        if not is_allowed(request):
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
        except user_errors as exc:
            return PlainTextResponse(str(exc), status_code=400)
        return Response(data, media_type="application/octet-stream", headers=headers)

    async def preview_file(request: Request) -> Response:
        """供浏览器查看器读取工作区内的单个文件。

        媒体与 PDF 内联返回（FileResponse 原生支持 Range 拖动进度）；SVG 与 HTML 强制
        ``sandbox`` CSP 避免同源脚本执行；其余格式按附件发送，防止浏览器误执行。
        """
        if not is_allowed(request):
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
        except user_errors as exc:
            return PlainTextResponse(str(exc), status_code=400)
        return Response(data, media_type=media_type, headers=headers)

    async def office_pdf(request: Request) -> Response:
        """用本机 LibreOffice 把 Office 文档转为 PDF 后内联返回（带缓存）。"""
        if not is_allowed(request):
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
        except user_errors as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def avatar(request: Request) -> Response:
        """返回用户或助手头像（需要登录 Cookie；URL 带 mtime_ns 版本号可长期缓存）。"""
        if not is_allowed(request):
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
        if not is_allowed(request):
            return PlainTextResponse("未登录", status_code=401)
        try:
            view = await view_for(request)
        except user_errors as exc:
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
        if not is_allowed(request) or not same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        try:
            view = await view_for(request)
            name = request.query_params.get("name", "").strip() or "attachment"
            max_bytes = MAX_EXTERNAL_COPY_BYTES
            buf = bytearray()
            async for chunk in request.stream():
                if len(buf) + len(chunk) > max_bytes:
                    return JSONResponse(
                        {"error": f"文件过大，上限 {format_size(max_bytes)}"},
                        status_code=413,
                    )
                buf.extend(chunk)
            uploads_dir = xsgent_home() / "uploads" / view.session.id
            att = await asyncio.to_thread(
                save_uploaded_attachment, uploads_dir, name, bytes(buf), root=view.root
            )
        except user_errors as exc:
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
        if not is_allowed(request) or not same_origin(request):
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
        except user_errors as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        _log.info("上传文件 %s", target)
        return JSONResponse({"name": name})

    return [
        Route("/api/download", download),
        Route("/api/file", preview_file),
        Route("/api/office-pdf", office_pdf),
        Route("/api/avatar/{role}", avatar),
        Route("/api/chat-upload", chat_upload, methods=["GET", "POST"]),
        Route("/api/upload", upload, methods=["POST"]),
    ]
