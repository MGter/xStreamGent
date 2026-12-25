"""Web 对话控制项测试：运行过程/最终总结标记，以及下一问建议的会话级与全局开关。"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from pydantic import SecretStr
from websockets.asyncio.client import ClientConnection, connect

from xsgent.agent.session import SessionStore
from xsgent.app.preferences import (
    load_hidden_workspaces,
    load_known_workspaces,
    load_tui_settings,
    merge_known_workspaces,
    set_workspace_hidden,
)
from xsgent.config import Settings
from xsgent.llm import TokenUsage, ToolCall
from xsgent.remote import active as remote_active
from xsgent.web.hub import Hub
from xsgent.web.server import _listen, create_app
from xsgent.web.transcript import WebRenderer

TOKEN = "c" * 40


class Browser:
    """轻量 WebSocket 测试客户端。"""

    def __init__(self, socket: ClientConnection) -> None:
        self._socket = socket
        self._next = 0
        self.events: list[dict[str, Any]] = []

    async def _receive(self) -> dict[str, Any]:
        return json.loads(await asyncio.wait_for(self._socket.recv(), 10))

    async def call(self, op: str, **args: Any) -> Any:
        reply = await self.reply(op, **args)
        assert "error" not in reply, reply
        return reply["data"]

    async def reply(self, op: str, **args: Any) -> dict[str, Any]:
        self._next += 1
        await self._socket.send(json.dumps({"id": self._next, "op": op, "args": args}))
        while True:
            message = await self._receive()
            if message.get("re") == self._next:
                return message
            self.events.append(message)


class Site:
    def __init__(self, hub: Hub, port: int, root: Path, settings: Settings) -> None:
        self.hub = hub
        self.port = port
        self.root = root
        self.settings = settings
        self.cookie = ""

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def login(self) -> None:
        def _do() -> str:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            try:
                conn.request("GET", f"/?token={TOKEN}")
                resp = conn.getresponse()
                assert resp.status == 303
                resp.read()
                headers = {k.lower(): v for k, v in resp.getheaders()}
                return headers["set-cookie"].split(";")[0]
            finally:
                conn.close()

        self.cookie = await asyncio.to_thread(_do)

    @contextlib.asynccontextmanager
    async def browser(self) -> AsyncIterator[Browser]:
        async with connect(
            f"ws://127.0.0.1:{self.port}/ws",
            origin=self.origin,  # type: ignore[arg-type]
            additional_headers={"cookie": self.cookie},
            proxy=None,
        ) as socket:
            yield Browser(socket)


@pytest.fixture
async def site(tmp_path: Path) -> AsyncIterator[Site]:
    root = tmp_path / "work"
    root.mkdir()
    settings = Settings(
        api_key=SecretStr("secret-key"),
        base_url="http://test.example/v1",
        model="test-model",
        suggest_next=True,
    )
    hub = Hub(settings=settings, root=root, store=SessionStore())
    listener = _listen("127.0.0.1", 0)
    config = uvicorn.Config(
        create_app(hub, TOKEN), log_level="warning", ws="websockets-sansio", access_log=False
    )
    server = uvicorn.Server(config)
    server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve(sockets=[listener]))
    while not server.started:
        await asyncio.sleep(0.01)
    result = Site(hub, listener.getsockname()[1], root, settings)
    await result.login()
    try:
        yield result
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)
        remote_active.set_active(None)


def test_renderer_marks_step_usage_and_final_summary() -> None:
    """多步回合中：step_usage 标 stepUsage，中间 usage 标 intermediate，最终标 final。"""
    session = SessionStore().create(cwd=Path("."))
    events: list[dict[str, Any]] = []
    renderer = WebRenderer(session, events.append)
    renderer.set_context(model="test-model", permission="workspace-write")

    renderer.start_status()
    renderer.user("采集 CPU 和 GPU 占用")
    renderer.text("我先采集数据。")
    u1 = TokenUsage(prompt_tokens=1000, completion_tokens=100, total_tokens=1100, cached_tokens=800)
    renderer.step_usage(u1, 1.2)
    renderer.usage(u1, u1)
    call = ToolCall(id="t1", name="run_command", arguments='{"command":"echo ok"}')
    renderer.tool_call(call)
    renderer.tool_result(call, "退出码：0\nok")

    renderer.text("采集完成。")
    u2 = TokenUsage(prompt_tokens=1200, completion_tokens=150, total_tokens=1350, cached_tokens=900)
    total = TokenUsage(
        prompt_tokens=2200, completion_tokens=250, total_tokens=2450, cached_tokens=1700
    )
    renderer.step_usage(u2, 0.9)
    renderer.usage(u2, total)
    renderer.finish(completed=True)

    step_usages = [it for it in renderer.items if it.kind == "system" and it.data.get("stepUsage")]
    assert len(step_usages) == 2
    assert all(it.data["text"].startswith("耗时 ") for it in step_usages)
    assert step_usages[0].data["elapsedSec"] == 1.2
    assert step_usages[0].data["totalTokens"] == 1100
    assert step_usages[0].data["cachedTokens"] == 800
    assert step_usages[0].data["promptTokens"] == 1000
    assert step_usages[1].data["elapsedSec"] == 0.9
    assert step_usages[1].data["totalTokens"] == 1350
    assert step_usages[1].data["cachedTokens"] == 900

    usages = [it for it in renderer.items if it.kind == "usage"]
    assert len(usages) == 2
    assert usages[0].data.get("intermediate") is True
    assert not usages[0].data.get("final")
    assert usages[0].data["totalTokens"] == 1100
    assert usages[1].data.get("final") is True
    assert not usages[1].data.get("intermediate")
    assert usages[1].data["totalTokens"] == 1350


def test_renderer_cancel_message_is_not_step_usage() -> None:
    """取消提示不会被标记为 stepUsage，避免在只看对话模式下被隐藏。"""
    session = SessionStore().create(cwd=Path("."))
    renderer = WebRenderer(session, lambda _e: None)
    renderer.start_status()
    renderer.user("hello")
    msg = renderer.cancel_message()
    renderer.info(msg)
    info_items = [it for it in renderer.items if it.kind == "system"]
    assert info_items
    assert not info_items[-1].data.get("stepUsage")


def test_session_suggest_next_persists_across_reload() -> None:
    """Session.set_suggest_next 写入 session/suggest 事件并在重载后恢复。"""
    store = SessionStore()
    session = store.create(cwd=Path("."))
    assert session.suggest_next is None
    assert session.set_suggest_next(False) is True
    assert session.set_suggest_next(False) is False

    reloaded = store.load(session.id)
    assert reloaded.suggest_next is False

    assert reloaded.set_suggest_next(True) is True
    assert store.load(session.id).suggest_next is True

    assert reloaded.set_suggest_next(None) is True
    assert store.load(session.id).suggest_next is None


async def test_web_suggest_session_and_global_toggles(site: Site) -> None:
    """Web session.suggest 支持本会话覆盖、跟随全局与永久全局切换。"""
    async with site.browser() as browser:
        snap1 = await browser.call("session.new", cwd=str(site.root))
        s1 = snap1["meta"]["id"]
        assert snap1["meta"]["suggest"] == {"enabled": True, "global": True, "override": None}

        snap2 = await browser.call("session.new", cwd=str(site.root))
        s2 = snap2["meta"]["id"]

        # 仅关闭 s1，不影响 s2 和全局
        res1 = await browser.call("session.suggest", session=s1, scope="session", enabled=False)
        assert res1["suggest"] == {"enabled": False, "global": True, "override": False}
        assert site.hub.settings.suggest_next is True

        open2 = await browser.call("session.open", session=s2)
        assert open2["meta"]["suggest"] == {"enabled": True, "global": True, "override": None}

        # 为 s2 显式开启后，永久关闭全局：s2 仍保持开启，全局持久化为 False
        await browser.call("session.suggest", session=s2, scope="session", enabled=True)
        res_global = await browser.call(
            "session.suggest", session=s1, scope="global", enabled=False
        )
        assert res_global["suggest"] == {"enabled": False, "global": False, "override": False}
        assert site.hub.settings.suggest_next is False
        assert load_tui_settings(site.settings).suggest_next is False

        open2_after = await browser.call("session.open", session=s2)
        assert open2_after["meta"]["suggest"] == {
            "enabled": True,
            "global": False,
            "override": True,
        }

        # 恢复 s1 跟随全局（此时全局为 False）
        res_reset = await browser.call("session.suggest", session=s1, scope="session", enabled=None)
        assert res_reset["suggest"] == {"enabled": False, "global": False, "override": None}

        # 永久重新开启全局
        res_on = await browser.call("session.suggest", session=s1, scope="global", enabled=True)
        assert res_on["suggest"] == {"enabled": True, "global": True, "override": None}
        assert load_tui_settings(site.settings).suggest_next is True


def test_preferences_known_and_hidden_workspaces() -> None:
    """known/hidden workspaces 持久化、去重与幂等切换。"""
    entries, changed = merge_known_workspaces(
        [
            {"workspace": "/tmp/proj-a", "place": "/tmp/proj-a", "remote": None},
            {"workspace": "/tmp/proj-a", "place": "/tmp/proj-a", "remote": None},
            {"workspace": "ssh:/opt/proj-b", "place": "/opt/proj-b", "remote": "ssh"},
            {"workspace": "", "place": "ignored", "remote": None},
        ]
    )
    assert changed is True
    assert len(entries) == 2
    assert load_known_workspaces() == entries

    # 再次合并相同内容不会触发变更
    _, changed_again = merge_known_workspaces(entries)
    assert changed_again is False

    # 隐藏 / 重复隐藏 / 恢复 / 重复恢复
    hidden, h_changed = set_workspace_hidden("/tmp/proj-a", True)
    assert h_changed is True
    assert "/tmp/proj-a" in hidden
    assert load_hidden_workspaces() == {"/tmp/proj-a"}

    _, h_dup = set_workspace_hidden("/tmp/proj-a", True)
    assert h_dup is False

    hidden_after, u_changed = set_workspace_hidden("/tmp/proj-a", False)
    assert u_changed is True
    assert "/tmp/proj-a" not in hidden_after
    assert load_hidden_workspaces() == set()

    _, u_dup = set_workspace_hidden("/tmp/proj-a", False)
    assert u_dup is False


async def test_web_workspaces_hide_auto_unhide_and_live_payload(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证 workspaces.hide、hello 字段、自动复现与 sessions.list 的 live 字段。"""
    monkeypatch.setattr("xsgent.agent.session.is_temp_workspace", lambda _path: False)
    monkeypatch.setattr("xsgent.web.hub.is_temp_workspace", lambda _path: False)
    async with site.browser() as browser:
        hello = await browser.call("hello")
        assert "knownWorkspaces" in hello
        assert "hiddenWorkspaces" in hello

        snap = await browser.call("session.new", cwd=str(site.root))
        sid = snap["meta"]["id"]
        ws_key = str(site.root.resolve())
        hello_after_create = await browser.call("hello")
        assert any(item["workspace"] == ws_key for item in hello_after_create["knownWorkspaces"])

        # sessions.list 返回当前已打开会话的 live 快照
        rows = await browser.call("sessions.list")
        row = next(item for item in rows if item["id"] == sid)
        assert isinstance(row["live"], dict)
        assert row["live"]["state"] in {
            "idle",
            "running",
            "approval",
            "done",
            "failed",
            "cancelled",
        }
        expected_live_keys = {
            "unread",
            "phaseKind",
            "label",
            "detail",
            "staged",
            "queued",
            "runningSubagents",
        }
        assert expected_live_keys <= set(row["live"].keys())

        # 手动隐藏工作区
        hidden_res = await browser.call("workspaces.hide", workspace=ws_key, hidden=True)
        assert ws_key in hidden_res["hidden"]
        hello_after_hide = await browser.call("hello")
        assert ws_key in hello_after_hide["hiddenWorkspaces"]

        # 1) 在该工作区新建会话会自动取消隐藏
        snap2 = await browser.call("session.new", cwd=str(site.root))
        s2 = snap2["meta"]["id"]
        hello_after_new = await browser.call("hello")
        assert ws_key not in hello_after_new["hiddenWorkspaces"]

        # 2) 再次隐藏后，恢复归档会话会自动取消隐藏
        await browser.call("session.archive", session=s2, archived=True)
        await browser.call("workspaces.hide", workspace=ws_key, hidden=True)
        assert ws_key in (await browser.call("hello"))["hiddenWorkspaces"]
        await browser.call("session.archive", session=s2, archived=False)
        assert ws_key not in (await browser.call("hello"))["hiddenWorkspaces"]

        # 3) 再次隐藏后，向该工作区会话发输入会自动取消隐藏
        await browser.call("workspaces.hide", workspace=ws_key, hidden=True)
        assert ws_key in (await browser.call("hello"))["hiddenWorkspaces"]
        await browser.call("input", session=sid, text="/status")
        assert ws_key not in (await browser.call("hello"))["hiddenWorkspaces"]
