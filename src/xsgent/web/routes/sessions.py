"""会话冻结/解冻 HTTP 路由分组（0035 PR4：最小绑定、统一鉴权与来源校验）。"""

from __future__ import annotations

import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response


@dataclass(frozen=True)
class SessionRouteBindings:
    """会话控制路由所需的最小单应用实例绑定（不携带全局可变状态或原始 token）。"""

    is_allowed: Callable[[Request], bool]
    same_origin: Callable[[Request], bool]
    resolve_session_id: Callable[[str], str]
    read_json_body: Callable[[Request], Awaitable[dict[str, Any]]]


def make_session_route_handlers(
    bindings: SessionRouteBindings,
) -> tuple[Callable[[Request], Awaitable[Response]], Callable[[Request], Awaitable[Response]]]:
    """返回 (session_freeze_route, session_unfreeze_route) 两个无闭包泄漏的处理函数。"""

    async def session_freeze_route(request: Request) -> Response:
        """查询或暂停指定会话的执行进程（Session Freezing）。"""
        if not bindings.is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

        sid = bindings.resolve_session_id(str(request.path_params.get("session_id") or ""))
        if request.method == "GET":
            return JSONResponse(DEFAULT_FREEZE_REGISTRY.snapshot(sid))
        if not bindings.same_origin(request):
            return JSONResponse({"error": "非法来源"}, status_code=403)
        reason = ""
        with contextlib.suppress(Exception):
            body = await bindings.read_json_body(request)
            reason = str(body.get("reason") or "")
        return JSONResponse(DEFAULT_FREEZE_REGISTRY.freeze(sid, reason=reason))

    async def session_unfreeze_route(request: Request) -> Response:
        """恢复已暂停的会话进程。"""
        if not bindings.is_allowed(request) or not bindings.same_origin(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

        sid = bindings.resolve_session_id(str(request.path_params.get("session_id") or ""))
        return JSONResponse(DEFAULT_FREEZE_REGISTRY.unfreeze(sid))

    return session_freeze_route, session_unfreeze_route
