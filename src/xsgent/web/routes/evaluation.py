"""独立评测控制面路由；浏览器只提交固定模式、模型及预算，不接受命令或路径。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from xsgent.app.evaluation import EvaluationControl, EvaluationError
from xsgent.web.hub_types import HubError


def make_evaluation_routes(
    control: EvaluationControl,
    *,
    is_allowed: Callable[[Request], bool],
    same_origin: Callable[[Request], bool],
    read_json_body: Callable[[Request], Awaitable[dict[str, Any]]],
) -> list[Route]:
    async def export_handle(request: Request) -> Response:
        if not is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        job_id = str(request.path_params.get("job_id", ""))
        try:
            filename, payload = await asyncio.to_thread(control.export_job, job_id)
        except EvaluationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except (OSError, ValueError):
            return JSONResponse({"error": "导出评测结果失败"}, status_code=400)
        try:
            body = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
        except (ValueError, TypeError):
            return JSONResponse({"error": "评测结果包含无法导出的计量"}, status_code=400)
        return Response(
            content=body,
            media_type="application/json; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )

    async def handle(request: Request) -> JSONResponse:
        if not is_allowed(request):
            return JSONResponse({"error": "未登录"}, status_code=401)
        if request.method == "GET":
            return JSONResponse(await asyncio.to_thread(control.snapshot))
        if not same_origin(request):
            return JSONResponse({"error": "非法来源"}, status_code=403)
        try:
            data = await read_json_body(request)
            action = request.path_params["action"]
            if action == "start":
                result = await asyncio.to_thread(control.start, data)
            elif action == "pause":
                result = await asyncio.to_thread(control.pause, str(data.get("id", "")))
            elif action == "review":
                result = await asyncio.to_thread(
                    control.review_interrupted, str(data.get("id", "")), data
                )
            elif action == "resume":
                result = await asyncio.to_thread(control.resume, str(data.get("id", "")), data)
            elif action == "delete":
                result = await asyncio.to_thread(control.delete, str(data.get("id", "")), data)
            else:
                return JSONResponse({"error": "未知评测操作"}, status_code=404)
        except EvaluationError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (HubError, OSError, ValueError, OverflowError):
            return JSONResponse({"error": "评测操作失败，请核查本机配置"}, status_code=400)
        return JSONResponse(result)

    return [
        Route("/api/evaluation", handle, methods=["GET"]),
        Route("/api/evaluation/{job_id}/export", export_handle, methods=["GET"]),
        Route("/api/evaluation/{action}", handle, methods=["POST"]),
    ]
