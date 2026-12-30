"""登录认证与桌面端生命周期 HTTP 路由分组（0038 38-R2）。"""

from __future__ import annotations

import asyncio
import hmac
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from starlette.requests import HTTPConnection, Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Route

from xsgent import __version__
from xsgent.app.pairing import PairingTicketVerifier
from xsgent.app.update_lifecycle import (
    WEB_AUTH_COOKIE_PREFIX,
    web_cookie_name,
    web_cookie_value,
)

_COOKIE = WEB_AUTH_COOKIE_PREFIX


class WebAuth:
    """令牌校验；Cookie 里放令牌的摘要，不直接存令牌本身。"""

    def __init__(self, token: str) -> None:
        self._token = token.encode()
        self.cookie_value = web_cookie_value(token)

    def token_ok(self, candidate: str) -> bool:
        return hmac.compare_digest(candidate.strip().encode(), self._token)

    @staticmethod
    def cookie_name(connection: HTTPConnection) -> str:
        """Cookie 不区分端口：名字带上端口，同一主机上的多个实例互不覆盖。"""
        return web_cookie_name(connection.url.port)

    def allowed(self, connection: HTTPConnection) -> bool:
        value = connection.cookies.get(self.cookie_name(connection), "")
        return hmac.compare_digest(value.encode(), self.cookie_value.encode())




@dataclass(frozen=True)
class AuthRouteBindings:
    """认证与桌面健康检查路由所需的最小实例绑定。"""

    token: str
    auth: WebAuth
    tickets: PairingTicketVerifier
    instance: str | None
    static_dir: Path
    login_page: str
    cookie_max_age: int
    is_loopback: Callable[[str], bool]


def make_auth_routes(bindings: AuthRouteBindings) -> list[Route]:
    """构建桌面健康检查、停止控制、首页入口与登录表单路由。"""
    token = bindings.token
    auth = bindings.auth
    tickets = bindings.tickets
    instance = bindings.instance
    static_dir = bindings.static_dir
    login_page = bindings.login_page
    cookie_max_age = bindings.cookie_max_age
    is_loopback = bindings.is_loopback
    challenges: dict[str, float] = {}

    async def desktop_health(request: Request) -> Response:
        if not request.client or not is_loopback(request.client.host) or not token:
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
            or not is_loopback(request.client.host)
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

    def signed_in(request: Request, target: str = "/") -> Response:
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            auth.cookie_name(request),
            auth.cookie_value,
            max_age=cookie_max_age,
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
                login_page.format(error="配对链接已过期或已使用，请重新打开或输入访问令牌"),
                status_code=401,
            )
        if request.query_params.get("token") is not None:
            return HTMLResponse(
                login_page.format(error="已停用地址栏永久令牌，请在下方输入访问令牌"),
                status_code=401,
            )
        if not auth.allowed(request):
            return HTMLResponse(login_page.format(error=""), status_code=401)
        return FileResponse(static_dir / "index.html")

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
        return HTMLResponse(login_page.format(error="令牌不正确"), status_code=401)

    return [
        Route("/api/desktop/health", desktop_health),
        Route("/api/desktop/shutdown", desktop_shutdown, methods=["POST"]),
        Route("/", index),
        Route("/login", login, methods=["POST"]),
    ]
