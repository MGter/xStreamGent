"""外观预设目录、受控头像资产与导入/导出/删除 HTTP 路由分组（0041 41-B / 41-D）。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from xsgent.web.presets import (
    MAX_IMPORT_ZIP_BYTES,
    MAX_MANIFEST_BYTES,
    PresetError,
    PresetPayloadTooLargeError,
    delete_preset,
    export_preset,
    import_preset_json,
    import_preset_zip,
    load_preset_catalog,
    read_preset_avatar_asset,
)


@dataclass(frozen=True)
class PresetRouteBindings:
    """外观预设 HTTP 路由所需的最小实例绑定。"""

    is_allowed: Callable[[Request], bool]
    same_origin: Callable[[Request], bool]


def _preset_error_response(exc: PresetError) -> JSONResponse:
    payload: dict[str, str] = {
        "error": str(exc)[:500].encode("utf-8", "replace").decode(),
        "code": exc.code,
    }
    if exc.field:
        payload["field"] = exc.field[:120].encode("utf-8", "replace").decode()
    return JSONResponse(payload, status_code=exc.status_code)


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    """按实际流字节计数读取请求体，不信任客户端声明的 Content-Length。"""
    buf = bytearray()
    try:
        async with asyncio.timeout(20):
            async for chunk in request.stream():
                if len(buf) + len(chunk) > max_bytes:
                    raise PresetPayloadTooLargeError(f"请求体超过上限（{max_bytes} 字节）")
                buf.extend(chunk)
    except TimeoutError as exc:
        raise PresetError("上传请求超时", status_code=408, code="upload_timeout") from exc
    return bytes(buf)


def make_preset_routes(bindings: PresetRouteBindings) -> list[Route]:
    """构建预设目录、受控头像资产及导入/导出/删除路由。"""
    is_allowed = bindings.is_allowed
    same_origin = bindings.same_origin
    import_slots = asyncio.Semaphore(2)

    async def get_presets(request: Request) -> Response:
        if not is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        catalog = await asyncio.to_thread(load_preset_catalog)
        return JSONResponse(
            catalog.to_dict(),
            headers={"Cache-Control": "private, no-cache"},
        )

    async def get_preset_avatar(request: Request) -> Response:
        if not is_allowed(request):
            return PlainTextResponse("未登录", status_code=401)
        group_id = str(request.path_params.get("group_id", ""))
        item_id = str(request.path_params.get("item_id", ""))
        found = await asyncio.to_thread(read_preset_avatar_asset, group_id, item_id)
        if found is None:
            return PlainTextResponse("预设头像不存在", status_code=404)
        data, media_type, _origin, revision = found
        requested_v = request.query_params.get("v", "")
        if requested_v and requested_v != revision:
            return PlainTextResponse("预设头像版本已变化，请刷新目录", status_code=404)
        cache_control = (
            "private, max-age=31536000, immutable"
            if requested_v and requested_v == revision
            else "private, no-cache"
        )
        headers = {
            "Cache-Control": cache_control,
            "X-Content-Type-Options": "nosniff",
        }
        if media_type == "image/svg+xml":
            headers["Content-Security-Policy"] = "sandbox"
        return Response(content=data, media_type=media_type, headers=headers)

    async def post_import_preset(request: Request) -> Response:
        if not is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        if not same_origin(request):
            return JSONResponse({"error": "拒绝跨源写入请求"}, status_code=403)

        if import_slots.locked():
            return JSONResponse(
                {"error": "导入任务繁忙，请稍后重试", "code": "busy"}, status_code=429
            )
        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        try:
            async with import_slots:
                if content_type == "application/json":
                    raw = await _read_bounded_body(request, MAX_MANIFEST_BYTES)
                    result = await asyncio.to_thread(import_preset_json, raw)
                elif content_type in ("application/zip", "application/x-zip-compressed"):
                    raw = await _read_bounded_body(request, MAX_IMPORT_ZIP_BYTES)
                    result = await asyncio.to_thread(import_preset_zip, raw)
                else:
                    return JSONResponse(
                        {
                            "error": "仅支持 application/json（皮肤）或 application/zip（预设包）",
                            "code": "unsupported_media_type",
                        },
                        status_code=415,
                    )
        except PresetError as exc:
            return _preset_error_response(exc)
        except OSError:
            return JSONResponse(
                {"error": "预设存储不可用", "code": "storage_error"}, status_code=503
            )

        return JSONResponse(
            {
                "kind": result.kind,
                "id": result.id,
                "revision": result.revision,
            },
            status_code=201,
        )

    async def get_export_preset(request: Request) -> Response:
        if not is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        kind = str(request.path_params.get("kind", ""))
        preset_id = str(request.path_params.get("preset_id", ""))
        try:
            data, media_type, filename = await asyncio.to_thread(export_preset, kind, preset_id)
        except PresetError as exc:
            return _preset_error_response(exc)
        except OSError:
            return JSONResponse(
                {"error": "预设存储不可用", "code": "storage_error"}, status_code=503
            )

        return Response(
            content=data,
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "private, no-cache",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def delete_preset_route(request: Request) -> Response:
        if not is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        if not same_origin(request):
            return JSONResponse({"error": "拒绝跨源删除请求"}, status_code=403)
        kind = str(request.path_params.get("kind", ""))
        preset_id = str(request.path_params.get("preset_id", ""))
        try:
            result = await asyncio.to_thread(delete_preset, kind, preset_id)
        except PresetError as exc:
            return _preset_error_response(exc)
        except OSError:
            return JSONResponse(
                {"error": "预设存储不可用", "code": "storage_error"}, status_code=503
            )

        return JSONResponse(
            {
                "kind": result.kind,
                "id": result.id,
                "revision": result.revision,
            },
            status_code=200,
        )

    return [
        Route("/api/presets", get_presets, methods=["GET"]),
        Route("/api/presets/import", post_import_preset, methods=["POST"]),
        Route("/api/presets/{kind}/{preset_id}/export", get_export_preset, methods=["GET"]),
        Route("/api/presets/avatars/{group_id}/{item_id}", get_preset_avatar, methods=["GET"]),
        Route("/api/presets/{kind}/{preset_id}", delete_preset_route, methods=["DELETE"]),
    ]
