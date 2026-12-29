"""Web 前端真实无头浏览器（Playwright）E2E 冒烟测试套件。

当环境未安装 `playwright` 或 Chromium 浏览器二进制时自动跳过，不阻塞纯 Python 单元测试；
在已安装 Playwright 的本地或 CI 环境中可直接启动真实 `xsgent web` 实例验证 DOM、
WebSocket 连接、零控制台报错与会话内嵌卡片挂载槽。
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path

import pytest
import uvicorn

_REQUIRE_E2E = os.environ.get("XSGENT_E2E_REQUIRE", "").strip().lower() in ("1", "true", "yes")
if _REQUIRE_E2E:
    import playwright.sync_api as playwright_sync  # type: ignore[import-not-found]
else:
    playwright_sync = pytest.importorskip("playwright.sync_api")

from xsgent.agent.session import SessionStore  # noqa: E402
from xsgent.config import Settings  # noqa: E402
from xsgent.web.hub import Hub  # noqa: E402
from xsgent.web.server import create_app  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_web_e2e_smoke_loads_with_zero_console_errors(tmp_path: Path) -> None:
    port = _free_port()
    settings = Settings(api_key="test-key")  # type: ignore[arg-type]
    store = SessionStore(tmp_path / "sessions")
    hub = Hub(settings=settings, root=tmp_path, store=store)
    token = "e2e-smoke-token"
    app = create_app(hub, token)

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)

    console_errors: list[str] = []
    page_errors: list[str] = []
    hello_responses: list[dict[str, object]] = []

    def record_frame(frame: str | bytes) -> None:
        try:
            payload = json.loads(frame)
        except (ValueError, TypeError):
            return
        if not isinstance(payload, dict) or "re" not in payload:
            return
        data = payload.get("data")
        if isinstance(data, dict) and "keys" in data and "version" in data:
            hello_responses.append(data)

    try:
        assert server.started, "Web E2E 本地服务未启动"
        with playwright_sync.sync_playwright() as p:
            try:
                browser = p.chromium.launch(headless=True)
            except Exception as exc:
                if _REQUIRE_E2E:
                    raise AssertionError(f"CI 强制 E2E 模式下 Chromium 不可用：{exc}") from exc
                pytest.skip(f"Chromium 浏览器不可用：{exc}")
            page = browser.new_page()
            page.on(
                "console",
                lambda msg: console_errors.append(msg.text) if msg.type == "error" else None,
            )
            page.on("pageerror", lambda exc: page_errors.append(str(exc)))
            page.on(
                "websocket",
                lambda ws: ws.on("framereceived", record_frame) if ws.url.endswith("/ws") else None,
            )
            response = page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle")
            # GET / delivers login; /login is POST only.
            assert response is not None and response.status == 401
            page.locator('input[name="token"]').fill(token)
            # The unauthenticated document intentionally returns 401.
            console_errors[:] = [
                msg for msg in console_errors
                if not ("Failed to load resource" in msg and "401" in msg)
            ]
            page.get_by_role("button", name="登录").click()
            page.wait_for_url(f"http://127.0.0.1:{port}/")
            page.wait_for_load_state("networkidle")
            deadline = time.monotonic() + 10.0
            while not hello_responses and time.monotonic() < deadline:
                page.wait_for_timeout(50)
            assert hello_responses, "WebSocket 未收到真实 hello RPC 响应"
            assert page.locator(".session-prompt-dock").count() >= 1
            assert console_errors == []
            assert page_errors == []
            browser.close()
    finally:
        server.should_exit = True
        thread.join(timeout=5)
