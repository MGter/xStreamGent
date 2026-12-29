"""外观预设目录与受控头像资产 HTTP 路由分组（0041 41-B）。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

from xsgent.web.presets import load_preset_catalog, read_preset_avatar_asset


@dataclass(frozen=True)
class PresetRouteBindings:
    """外观预设 HTTP 路由所需的最小实例绑定。"""

    is_allowed: Callable[[Request], bool]


def make_preset_routes(bindings: PresetRouteBindings) -> list[Route]:
    """构建只读预设目录与受控头像资产路由。"""
    is_allowed = bindings.is_allowed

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

    return [
        Route("/api/presets", get_presets, methods=["GET"]),
        Route("/api/presets/avatars/{group_id}/{item_id}", get_preset_avatar, methods=["GET"]),
    ]
