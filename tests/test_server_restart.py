"""Web 设置页重启服务能力测试。"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.session import SessionStore
from xsgent.config import Settings
from xsgent.web import server as web_server
from xsgent.web.hub import Client, Hub
from xsgent.web.hub_types import HubError


def _dummy_settings() -> Settings:
    return Settings(api_key=SecretStr("test-key"), model="test-model", base_url="http://127.0.0.1:9/v1")


def _make_hub(tmp_path: Path) -> Hub:
    return Hub(
        settings=_dummy_settings(),
        root=tmp_path,
        store=SessionStore(directory=tmp_path / "sessions"),
    )


@pytest.mark.asyncio
async def test_settings_get_exposes_server_control(tmp_path: Path) -> None:
    hub = _make_hub(tmp_path)
    client = Client()

    payload_no_hook = await hub.handle(client, "settings.get", {})
    assert payload_no_hook["serverControl"] == {"canRestart": False, "runningSessions": 0}

    hub.request_restart = lambda: None
    payload_with_hook = await hub.handle(client, "settings.get", {})
    assert payload_with_hook["serverControl"] == {"canRestart": True, "runningSessions": 0}


@pytest.mark.asyncio
async def test_server_restart_without_hook_raises(tmp_path: Path) -> None:
    hub = _make_hub(tmp_path)
    client = Client()
    with pytest.raises(HubError, match="不支持从网页重启服务"):
        await hub.handle(client, "server.restart", {})


@pytest.mark.asyncio
async def test_server_restart_invokes_callback_and_reports_running(tmp_path: Path) -> None:
    hub = _make_hub(tmp_path)
    client = Client()
    called: list[bool] = []
    hub.request_restart = lambda: called.append(True)
    hub.views["s1"] = SimpleNamespace(running=True)  # type: ignore[assignment]
    hub.views["s2"] = SimpleNamespace(running=False)  # type: ignore[assignment]

    res = await hub.handle(client, "server.restart", {})
    assert called == [True]
    assert res == {"restarting": True, "runningSessions": 1}


def test_restart_argv_variants(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = tmp_path / "xsgent"
    script.write_text("#!/usr/bin/env python3\n", encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "argv", [str(script), "web", "--port", "5080"])
    exe, argv = web_server._restart_argv()
    assert exe == sys.executable
    assert argv == [sys.executable, str(script), "web", "--port", "5080"]

    monkeypatch.setattr(sys, "argv", ["/nonexistent/xsgent-missing-bin", "web"])
    exe, argv = web_server._restart_argv()
    assert exe == sys.executable
    assert argv == [sys.executable, "-m", "xsgent", "web"]

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "argv", ["xsgent-desktop", "serve", "--port", "5080"])
    exe, argv = web_server._restart_argv()
    assert exe == sys.executable
    assert argv == [sys.executable, "serve", "--port", "5080"]


def test_serve_triggers_execv_after_restart_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """触发 hub.request_restart 后，serve() 先关闭监听与清理 PID，再调用 os.execv 重启。"""
    if os.name == "nt":
        pytest.skip("os.execv 分支仅在 POSIX 执行")

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    captured: dict[str, Any] = {}

    class _FakeServer:
        def __init__(self, config: Any) -> None:
            self.config = config
            self.should_exit = False

        def run(self, sockets: list[Any] | None = None) -> None:
            del sockets
            captured["hub"].request_restart()
            assert self.should_exit is True

    orig_create_app = web_server.create_app

    def _spy_create_app(hub: Hub, token: str, **kwargs: Any) -> Any:
        captured["hub"] = hub
        return orig_create_app(hub, token, **kwargs)

    class _ExecIntercepted(BaseException):
        pass

    def _fake_execv(exe: str, argv: list[str]) -> None:
        captured["execv"] = (exe, argv)
        captured["no_open_env"] = os.environ.get("XSGENT_WEB_NO_OPEN")
        captured["restart_port_env"] = os.environ.get("XSGENT_WEB_RESTART_PORT")
        raise _ExecIntercepted()

    monkeypatch.setattr(web_server, "create_app", _spy_create_app)
    monkeypatch.setattr(web_server.uvicorn, "Server", _FakeServer)
    monkeypatch.setattr(os, "execv", _fake_execv)

    with pytest.raises(_ExecIntercepted):
        web_server.serve(
            _dummy_settings(),
            tmp_path,
            hosts=("127.0.0.1",),
            port=0,
            open_browser=False,
        )

    assert "execv" in captured
    assert captured["no_open_env"] == "1"
    assert captured["restart_port_env"] == str(captured["hub"].runtime_port)
    # 清理测试中写入的环境变量
    os.environ.pop("XSGENT_WEB_NO_OPEN", None)
    os.environ.pop("XSGENT_WEB_RESTART_PORT", None)
