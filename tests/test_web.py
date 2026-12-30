"""Web 界面：在本机随机端口起真实服务，用 HTTP 与 WebSocket 客户端验证。"""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import io
import json
import os
import sys
import zipfile
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

import click
import pytest
import uvicorn
from pydantic import SecretStr
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from xsgent import model_catalog
from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.ask import AskOption, AskOutcome, AskRequest, AskResponse
from xsgent.agent.ask_tool import ASK_TOOL_NAME, format_ask_result
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import Session, SessionStore
from xsgent.app import downloads
from xsgent.app import providers as provider_service
from xsgent.app.pairing import create_pairing_ticket
from xsgent.app.providers import ProviderTest
from xsgent.config import ProviderConfig, Settings, xsgent_home
from xsgent.llm import TokenUsage, ToolCall
from xsgent.remote import active as remote_active
from xsgent.status import StatusPhase
from xsgent.web import hub as hub_module
from xsgent.web.hub import Client, Hub
from xsgent.web.server import _listen, create_app, load_token
from xsgent.web.transcript import tool_item

TOKEN = "t" * 40


class Browser:
    """一个已登录的浏览器：发操作、收事件。"""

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

    async def until(self, wanted: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
        """返回第一个满足条件的事件（含之前收到、还没取走的），并丢掉它之前的。"""
        while True:
            while self.events:
                event = self.events.pop(0)
                if wanted(event):
                    return event
            self.events.append(await self._receive())

    async def finished(self) -> dict[str, Any]:
        event = await self.until(lambda e: e["type"] == "meta" and not e["meta"]["running"])
        return event["meta"]


class Site:
    def __init__(self, hub: Hub, port: int, root: Path) -> None:
        self.hub = hub
        self.port = port
        self.root = root
        self.cookie = ""

    def request(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        signed_in: bool = True,
        origin: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        headers = {"cookie": self.cookie} if signed_in else {}
        if origin is not None:
            headers["origin"] = origin
        if extra_headers is not None:
            headers.update(extra_headers)
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, body=body, headers=headers)
            response = connection.getresponse()
            return (
                response.status,
                {k.lower(): v for k, v in response.getheaders()},
                response.read(),
            )
        finally:
            connection.close()

    async def http(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, str], bytes]:
        return await asyncio.to_thread(self.request, *args, **kwargs)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def socket(self, path: str, *, cookie: str | None = None, origin: str | None = None) -> connect:
        return connect(
            f"ws://127.0.0.1:{self.port}{path}",
            origin=origin or self.origin,  # type: ignore[arg-type]
            additional_headers={"cookie": self.cookie if cookie is None else cookie},
            proxy=None,
        )

    @contextlib.asynccontextmanager
    async def browser(self) -> AsyncIterator[Browser]:
        async with self.socket("/ws") as socket:
            yield Browser(socket)


@pytest.fixture
async def site(tmp_path: Path) -> AsyncIterator[Site]:
    root = tmp_path / "work"
    root.mkdir()
    settings = Settings(
        api_key=SecretStr("secret-key"), base_url="http://test.example/v1", model="test-model"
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
    result = Site(hub, listener.getsockname()[1], root)
    status, headers, _ = await result.http(
        "GET", f"/?ticket={create_pairing_ticket(TOKEN)}", signed_in=False
    )
    assert status == 303 and headers["location"] == "/"
    result.cookie = headers["set-cookie"].split(";")[0]
    try:
        yield result
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)
        remote_active.set_active(None)


def _turn(*, gate: asyncio.Event | None = None, tool: str = "") -> Any:
    """假回合：可选地等 gate，执行一次工具（带审批），再流式输出一段回答。"""

    async def fake(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        responders: Any = None,
        **_: Any,
    ) -> None:
        del settings, registry
        session.append_message({"role": "user", "content": question})
        renderer.start_status()
        if gate is not None:
            await gate.wait()
        if tool:
            call = ToolCall("c1", tool, json.dumps({"path": "a.txt", "content": "x\n"}))
            renderer.tool_call(call)
            request = ApprovalRequest(
                request_id="apr_1",
                session_id=session.id,
                tool_name=tool,
                call_id="c1",
                reason="要写文件",
                display_reason="要写文件",
                requested_mode=SandboxMode.DANGER_FULL_ACCESS,
            )
            outcome = await responders[0](request)
            allowed = outcome is ApprovalOutcome.ALLOWED_ONCE
            renderer.tool_result(call, "已写入" if allowed else "错误：审批被拒绝")
        renderer.text("回答：")
        renderer.text(question)
        session.append_message({"role": "assistant", "content": f"回答：{question}"})
        renderer.usage(TokenUsage(2, 3, 5), TokenUsage(2, 3, 5))
        renderer.finish()

    return fake


# ---- 认证 -------------------------------------------------------------------------


async def test_everything_needs_the_token(site: Site) -> None:
    """没有令牌时只能看到登录页；令牌换成 HttpOnly Cookie 并从地址里去掉。"""
    status, headers, body = await site.http("GET", "/", signed_in=False)
    assert status == 401 and "访问令牌" in body.decode()
    assert "frame-ancestors 'none'" in headers["content-security-policy"]
    assert (await site.http("GET", "/?token=wrong", signed_in=False))[0] == 401
    assert (await site.http("GET", "/?token=" + quote("错"), signed_in=False))[0] == 401
    assert (await site.http("GET", "/api/download?path=a", signed_in=False))[0] == 401
    assert (await site.http("POST", "/login", body=b"token=wrong", signed_in=False))[0] == 401
    status, headers, _ = await site.http(
        "POST", "/login", body=f"token={TOKEN}".encode(), signed_in=False
    )
    assert status == 303
    assert "httponly" in headers["set-cookie"].lower() and TOKEN not in headers["set-cookie"]
    assert (await site.http("GET", "/"))[0] == 200


@pytest.mark.parametrize("path", ["/ws", "/ws/terminal?target=", "/ws/speech"])
async def test_websockets_reject_other_origins_and_strangers(site: Site, path: str) -> None:
    """同主机其他端口上的页面会带上 Cookie，必须靠 Origin 拒绝。"""
    for options in ({"cookie": ""}, {"origin": f"http://127.0.0.1:{site.port + 1}"}):
        with pytest.raises((InvalidStatus, ConnectionClosed)):
            async with site.socket(path, **options) as socket:
                await socket.recv()


def test_token_file_is_private_and_stable() -> None:
    token = load_token()
    path = xsgent_home() / "web-token"
    assert load_token() == token and len(token) >= 32
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(sys.platform != "linux", reason="IP_FREEBIND 只在 Linux 上有")
def test_listens_before_the_address_exists(capsys: pytest.CaptureFixture[str]) -> None:
    """开机时 Tailscale 地址还没就绪也能启动，但要说明；端口被占用仍然报错。"""
    _listen("192.0.2.1", 0).close()
    assert "192.0.2.1" in capsys.readouterr().err
    with _listen("127.0.0.1", 0) as taken:
        taken.listen()
        with pytest.raises(click.ClickException, match="无法监听"):
            _listen("127.0.0.1", taken.getsockname()[1])


# ---- 会话与回合 --------------------------------------------------------------------


async def test_turn_streams_and_replays(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """回答逐块推送；重新打开时拿到完整快照，API key 不会发给浏览器。"""
    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn())
    async with site.browser() as browser:
        opened = await browser.call("session.open", session="")
        session = opened["meta"]["id"]
        await browser.call("input", session=session, text="你好")
        delta = await browser.until(lambda e: e["type"] == "delta")
        assert delta["text"] == "你好"
        meta = await browser.finished()
        assert meta["state"] == "done"
        settings = await browser.call("settings.get")
        assert "secret-key" not in json.dumps([settings, opened, browser.events])
    async with site.browser() as browser:
        items = (await browser.call("session.open", session=session))["items"]
        assert [(i["kind"], i["text"]) for i in items if i["kind"] in ("user", "assistant")] == [
            ("user", "你好"),
            ("assistant", "回答：你好"),
        ]


@pytest.mark.parametrize(
    ("outcome", "status"), [("once", "success"), ("reject", "error"), ("??", "error")]
)
async def test_approval_waits_across_reconnects(
    site: Site, monkeypatch: pytest.MonkeyPatch, outcome: str, status: str
) -> None:
    """关掉网页后审批继续挂起，重新打开还能看到完整内容；不认识的答复按拒绝处理。"""
    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn(tool="write_file"))
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=session, text="写文件")
        await browser.until(lambda e: e["type"] == "approval")
    async with site.browser() as browser:
        snapshot = await browser.call("session.open", session=session)
        [approval] = snapshot["approvals"]
        assert approval["tool"] == "write_file" and "a.txt" in approval["arguments"]
        assert approval["change"]["newFile"] and approval["mode"] == "danger-full-access"
        await browser.call("approve", session=session, approval="apr_1", outcome=outcome)
        done = await browser.until(
            lambda e: e["type"] == "item" and e["item"].get("status") in ("success", "error")
        )
        assert done["item"]["status"] == status
        await browser.finished()
        details = await browser.call("item", session=session, item=done["item"]["id"])
        assert "a.txt" in details["arguments"]
        again = await browser.reply("approve", session=session, approval="apr_1", outcome="once")
        assert "已经处理" in again["error"]


async def test_interrupt_and_queue(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """运行中提交斜杠命令会排队；中断保留排队为暂停态，可清空或恢复发送并让会话恢复可用。"""
    gate = asyncio.Event()
    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn(gate=gate))
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=session, text="慢任务")
        await browser.call("input", session=session, text="/help")
        assert site.hub.views[session].queue
        await browser.call("interrupt", session=session)
        meta = await browser.until(lambda e: e["type"] == "meta" and not e["meta"]["running"])
        assert (
            meta["meta"]["state"] == "cancelled"
            and meta["meta"]["queued"] == 1
            and meta["meta"]["queuePaused"] is True
        )
        await browser.call("queue.clear", session=session)
        cleared = await browser.until(lambda e: e["type"] == "meta" and not e["meta"]["queued"])
        assert cleared["meta"]["queuePaused"] is False
        assert not site.hub.views[session].queue
        assert not site.hub.views[session].queue_paused
        # 任务还没真正开始就被取消，也要能恢复
        view = site.hub.views[session]
        site.hub._start_input(view, "立刻取消")
        assert view.task is not None
        view.task.cancel()
        await browser.finished()
        assert not view.running
        gate.set()
        await browser.call("input", session=session, text="再来")
        assert (await browser.finished())["state"] == "done"


async def test_permission_update_cas_and_session_binding(site: Site) -> None:
    """Popover writes take effect now, reject stale controls, and never queue a relaxation."""
    async with site.browser() as first, site.browser() as second:
        snap = await first.call("session.open", session="")
        sid = snap["meta"]["id"]
        other = (await second.call("session.new", cwd=str(site.root)))["meta"]["id"]
        assert sid != other
        expected = {
            "expectedPreset": "workspace-write",
            "expectedLabel": "workspace-write",
            "expectedStrict": False,
            "expectedNetwork": "deny",
        }
        unauthorized = await first.reply(
            "permission.update", session=other, action="danger-full-access", **expected
        )
        assert "error" in unauthorized
        view = site.hub.views[sid]
        await first.call("permission.update", session=sid, action="strict-on", **expected)
        assert view.session.permission.strict_isolation
        assert not view.queue
        stale = await first.reply(
            "permission.update", session=sid, action="danger-full-access", **expected
        )
        assert "权限已变化" in stale["error"]
        expected["expectedStrict"] = True
        expected["expectedLabel"] = view.session.permission.describe()
        blocked = await first.reply(
            "permission.update", session=sid, action="danger-full-access", **expected
        )
        assert "严格隔离" in blocked["error"]
        await first.call("permission.update", session=sid, action="network-allow", **expected)
        expected["expectedNetwork"] = "allow"
        expected["expectedLabel"] = view.session.permission.describe()
        assert view.session.permission.network_mode == "allow"
        await first.call("permission.update", session=sid, action="network-deny", **expected)
        expected["expectedNetwork"] = "deny"
        expected["expectedLabel"] = view.session.permission.describe()
        view.session.add_approval_rule("test-approval-rule")
        result = await first.call("permission.update", session=sid, action="forget-all", **expected)
        assert result["removed"] == 1
        assert not view.session.approval_rules
        assert not view.queue
        assert site.hub.views[other].session.permission.preset_name == "workspace-write"


async def test_permission_update_running_view_is_not_queued(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    gate = asyncio.Event()
    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn(gate=gate))
    async with site.browser() as browser:
        sid = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=sid, text="慢任务")
        view = site.hub.views[sid]
        try:
            assert view.running
            await browser.call(
                "permission.update", session=sid, action="strict-on",
                expectedPreset="workspace-write", expectedLabel="workspace-write",
                expectedStrict=False, expectedNetwork="deny",
            )
            assert view.session.permission.strict_isolation
            assert not view.queue
            assert "strict-on" in view.permission_note
        finally:
            gate.set()
        await browser.finished()


async def test_permission_switch_applies_during_a_running_turn(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """运行中切换权限立即生效并告知模型，不排队到回合结束；告知内容不会变成新的提问。"""
    gate = asyncio.Event()
    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn(gate=gate))
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=session, text="慢任务")
        await browser.call("input", session=session, text="/permission danger-full-access")
        view = site.hub.views[session]
        assert view.running and not view.queue
        assert view.session.permission.preset_name == "danger-full-access"
        notes = site.hub._take_interjections(view)
        assert len(notes) == 1 and "danger-full-access" in notes[0]
        assert site.hub._take_interjections(view) == []  # 只告诉模型一次
        await browser.call("permission.cycle", session=session)  # 快捷键同样立即生效
        assert view.session.permission.preset_name == "workspace-write"
        gate.set()
        await browser.finished()
        assert not view.queue and not view.permission_note


async def test_permission_switch_notes_active_readonly_and_synced_children(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """运行中切换权限时提示活跃只读分支保持 read-only 及已同步分支，不报已完成历史分支。"""
    from xsgent.agent.permissions import ApprovalPolicy, PermissionState, SandboxMode
    from xsgent.agent.session import create_child_session

    gate = asyncio.Event()
    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn(gate=gate))
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=session, text="慢任务")
        view = site.hub.views[session]
        parent = view.session

        normal = create_child_session(parent, label="phase1-delta")
        active_ro = create_child_session(
            parent, label="verify-active", sandbox_cap=SandboxMode.READ_ONLY
        )
        done_ro = create_child_session(
            parent, label="verify-done", sandbox_cap=SandboxMode.READ_ONLY
        )
        for child, status in (
            (normal, "running"),
            (active_ro, "running"),
            (done_ro, "completed"),
        ):
            parent.subagent_sessions[child.id] = child
            parent.subagents[child.id] = {
                "child_id": child.id,
                "label": child.label,
                "status": status,
            }

        await browser.call("input", session=session, text="/permission danger-full-access")

        assert normal.permission == PermissionState.from_preset("danger-full-access")
        assert active_ro.permission == PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK)
        asides = [
            str(item.data.get("text", ""))
            for item in view.renderer.items
            if item.kind == "system"
        ]
        assert any("phase1-delta" in text and "verify-active" in text for text in asides)
        assert all("verify-done" not in text for text in asides)
        assert any("read-only" in text and "按次审批" in text for text in asides)
        gate.set()
        await browser.finished()


async def test_interjection_does_not_split_the_answer(site: Site) -> None:
    """流式输出途中的插话提示不能把一段回答切成两块，否则 Markdown 会断开。"""
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        renderer = site.hub.views[session].renderer
        renderer.text("| a |\n")
        renderer.aside("插话：再快点")
        renderer.text("|---|")
        answers = [item for item in renderer.items if item.kind == "assistant"]
        assert [item.data["text"] for item in answers] == ["| a |\n|---|"]


async def test_staged_messages_and_direct_inject(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """运行中发送普通消息默认放入暂存区（不自动插话），本轮正常结束后自动按序提交；
    显式直接插入或点击 ↑ 才插入当前回合；中断或失败保留暂存内容不自动发送。"""
    gates: dict[str, asyncio.Event] = {
        "第一轮": asyncio.Event(),
        "自动一": asyncio.Event(),
        "自动二": asyncio.Event(),
        "出错轮": asyncio.Event(),
        "中断轮": asyncio.Event(),
    }
    seen: list[str] = []

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        text = args[1]
        seen.append(text)
        gate = gates.get(text)
        if gate is not None:
            await gate.wait()
        if text == "出错轮":
            raise RuntimeError("boom")

    monkeypatch.setattr(hub_module, "_run_agent_turn", fake_turn)
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=session, text="第一轮")
        # 默认不传 mode 或 mode="stage"：进暂存区，不进 interjections / queue
        staged = await browser.call("input", session=session, text="暂存一")
        assert "staged" in staged
        view = site.hub.views[session]
        assert len(view.staged) == 1 and not view.interjections and not view.queue
        badge = view.badge()
        assert badge is not None and "暂存 1" in badge["text"]

        # 再暂存两条并测直接插入、放回编辑与删除
        await browser.call("input", session=session, text="自动一", mode="stage")
        await browser.call("input", session=session, text="自动二", mode="stage")
        await browser.call("input", session=session, text="立刻插话", mode="inject")
        assert len(view.staged) == 3
        assert list(view.interjections) == ["立刻插话"]

        taken = await browser.call("staged.take", session=session, id=view.staged[0].id)
        assert taken == {"text": "暂存一"}
        assert [item.text for item in view.staged] == ["自动一", "自动二"]

        await browser.call("input", session=session, text="要删的")
        await browser.call("staged.remove", session=session, id=view.staged[-1].id)
        assert [item.text for item in view.staged] == ["自动一", "自动二"]

        # 第一轮正常结束：先执行未送达的插话，再按顺序自动提交「自动一」「自动二」
        gates["第一轮"].set()
        gates["自动一"].set()
        gates["自动二"].set()
        await browser.until(
            lambda e: e["type"] == "meta"
            and not e["meta"]["running"]
            and not e["meta"]["staged"]
            and not e["meta"]["queued"]
        )
        assert seen == ["第一轮", "立刻插话", "自动一", "自动二"]

        # 回合出错时保留暂存内容，不盲目继续提交
        await browser.call("input", session=session, text="出错轮")
        await browser.call("input", session=session, text="出错保留")
        browser.events.clear()
        gates["出错轮"].set()
        meta_fail = await browser.until(lambda e: e["type"] == "meta" and not e["meta"]["running"])
        assert meta_fail["meta"]["state"] == "failed"
        assert [item["text"] for item in meta_fail["meta"]["staged"]] == ["出错保留"]
        await browser.call("staged.remove", session=session, id=view.staged[0].id)

        # 手动中断时保留暂存内容，空闲点击 ↑ 手动作为新回合发送
        await browser.call("input", session=session, text="中断轮")
        await browser.call("input", session=session, text="中断保留")
        browser.events.clear()
        await browser.call("interrupt", session=session)
        meta_cancel = await browser.until(
            lambda e: e["type"] == "meta" and not e["meta"]["running"]
        )
        assert meta_cancel["meta"]["state"] == "cancelled"
        assert [item["text"] for item in meta_cancel["meta"]["staged"]] == ["中断保留"]
        assert view.badge() == {"kind": "staged", "text": "暂存 1"}

        res = await browser.call("staged.inject", session=session, id=view.staged[0].id)
        assert res == {"mode": "started"}
        await browser.finished()
        assert not view.staged and seen[-1] == "中断保留"


async def test_new_session_skill_completion(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "skill-home"
    monkeypatch.setenv("XSGENT_HOME", str(home))
    for name in ("grill-me", "grilling"):
        path = home / "skills" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"---\nname: {name}\ndescription: 追问\n---\n正文", encoding="utf-8")
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        items = await browser.call("complete", session=session, line="/gr")
        assert [item["value"] for item in items] == ["/grill-me", "/grilling"]
        assert all(item["text"] == "追问" for item in items)


async def test_slash_commands_in_browser(site: Site) -> None:
    """命令输出进对话；/clear 切到新会话；/ssh 交给界面；/exit 不会停掉服务。"""
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=session, text="/help")
        shown = await browser.until(lambda e: e["type"] == "item")
        assert shown["item"]["kind"] == "system"
        await browser.finished()
        assert (await browser.call("input", session=session, text="/ssh me@box")) == {
            "ui": "ssh",
            "target": "me@box",
        }
        assert "error" in await browser.reply(
            "input", session=session, text="/ssh -oProxyCommand=x"
        )
        assert (await browser.call("input", session=session, text="/remote a@b"))["form"][
            "user"
        ] == "a"
        assert await browser.call("input", session=session, text="/exit") == {}
        assert await browser.call("input", session=session, text="/config") == {"ui": "config"}
        assert await browser.call("input", session=session, text="/settings") == {"ui": "config"}
        assert await browser.call("input", session=session, text="/theme") == {
            "ui": "theme",
            "name": "",
        }
        assert await browser.call("input", session=session, text="/theme dark") == {
            "ui": "theme",
            "name": "dark",
        }
        assert await browser.call("input", session=session, text="/theme 深色") == {
            "ui": "theme",
            "name": "深色",
        }
        assert await browser.call("input", session=session, text="/theme 荧光绿") == {}
        assert await browser.call("input", session=session, text="/copy") == {}
        names = [i["value"] for i in await browser.call("complete", session=session, line="/s")]
        assert any(name.startswith("/ssh") for name in names)
        await browser.call("input", session=session, text="/clear")
        switched = await browser.until(lambda e: e["type"] == "switch")
        assert switched["snapshot"]["meta"]["id"] != session


async def test_name_command_applies_to_new_sessions(site: Site) -> None:
    """/name 保存全局默认，浏览器里之后新建的会话直接采用。"""
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=session, text="/name user MGter")
        await browser.finished()
        assert site.hub.settings.user_name == "MGter"
        assert site.hub._create(site.root).user_name == "MGter"


async def test_sessions_rename_archive_fork(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn())
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        for text in ("第一问", "第二问"):
            await browser.call("input", session=session, text=text)
            await browser.finished()
        items = (await browser.call("session.open", session=session))["items"]
        second = [i for i in items if i["kind"] == "user"][1]
        fork = await browser.call("session.fork", session=session, item=second["id"])
        assert fork["draft"] == "第二问" and fork["meta"]["id"] != session
        kept = [i["text"] for i in fork["items"] if i["kind"] in ("user", "assistant")]
        assert kept == ["第一问", "回答：第一问"]
        await browser.call("session.rename", session=session, title="新名字")
        await browser.call("session.archive", session=session, archived=True)
        rows = {row["id"]: row for row in await browser.call("sessions.list")}
        assert rows[session]["title"] == "新名字" and rows[session]["archived"]
        assert (await browser.call("session.open", session=session))["meta"]["archived"]
        blocked = await browser.reply("input", session=session, text="继续")
        assert "已归档" in blocked["error"]
        await browser.call("session.archive", session=session, archived=False)
        assert not (await browser.call("session.open", session=session))["meta"]["archived"]
        await browser.call("input", session=session, text="恢复后继续")
        await browser.finished()


async def test_sessions_list_hides_temp_workspaces(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """当前工作区不在临时目录时，/tmp 下的会话不出现在 sessions.list 里。"""
    monkeypatch.setattr(hub_module, "is_temp_workspace", lambda _cwd: False)
    async with site.browser() as browser:
        temp_session = (await browser.call("session.open", session=""))["meta"]["id"]
        rows = await browser.call("sessions.list")
        assert temp_session not in {row["id"] for row in rows}


async def test_reopen_picks_up_messages_written_by_the_tui(site: Site) -> None:
    """TUI 往同一个会话写过内容后，网页重新打开要读到新历史，而不是接着旧副本。"""
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        SessionStore().load(session).append_message({"role": "user", "content": "来自 TUI"})
        items = (await browser.call("session.open", session=session))["items"]
        assert any(item.get("text") == "来自 TUI" for item in items)
        # 说明是谁改了什么
        assert any("别处有更新" in str(item.get("text")) for item in items)


async def test_subagent_progress_and_details(site: Site) -> None:
    """子代理状态变化自动推送；详情按版本号增量获取。"""
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        parent = site.hub.views[session].session
        child = site.hub.store.create(site.root)
        child.append_message({"role": "user", "content": "看看测试"})
        parent.subagent_sessions[child.id] = child
        parent.subagents[child.id] = {"status": "running", "label": "调研", "description": "看测试"}
        event = await browser.until(lambda e: e["type"] == "subagents")
        assert event["rows"][0]["label"] == "调研" and event["rows"][0]["status"] == "running"
        detail = await browser.call("subagent", session=session, child=child.id)
        assert detail["items"][0]["text"] == "看看测试"
        seen = detail["version"]
        same = await browser.call("subagent", session=session, child=child.id, seen=seen)
        assert same == {"version": seen}
        child.append_message({"role": "assistant", "content": "看完了"})
        fresh = await browser.call("subagent", session=session, child=child.id, seen=seen)
        assert fresh["items"][-1]["text"] == "看完了"


async def test_slow_client_is_dropped_not_buffered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hub_module, "_MAX_CLIENT_QUEUE", 3)
    client = Client()
    for index in range(20):
        client.send({"type": "toast", "text": str(index)})
    assert client.queue.qsize() == 1 and client.queue.get_nowait() is None


# ---- 文件 -------------------------------------------------------------------------


async def test_files_stay_inside_workspace(site: Site, tmp_path: Path) -> None:
    """浏览、读取、下载、上传都不能越出工作区，软链接也不行。"""
    (tmp_path / "secret.txt").write_text("secret")
    (site.root / "link").symlink_to(tmp_path / "secret.txt")
    (site.root / "out").symlink_to(tmp_path)
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        for path in ("../secret.txt", str(tmp_path / "secret.txt"), "link", "out/secret.txt"):
            assert "error" in await browser.reply("files.read", session=session, path=path)
            query = urlencode({"session": session, "path": path})
            assert (await site.http("GET", f"/api/download?{query}"))[0] == 400
        assert "error" in await browser.reply("files.list", session=session, path="out")
        for folder, name in (("..", "x"), ("out", "x"), ("", "../x"), ("", "..")):
            query = urlencode({"session": session, "path": folder, "name": name})
            status, _, _ = await site.http(
                "POST", f"/api/upload?{query}", body=b"x", origin=site.origin
            )
            assert status == 400
    assert not (tmp_path / "x").exists()


async def test_edit_upload_and_download(site: Site) -> None:
    """编辑保留 CRLF 并拒绝覆盖别人改过的文件；上传同名文件要先确认。"""
    target = site.root / "a.txt"
    target.write_bytes(b"one\r\ntwo\r\n")
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        file = await browser.call("files.read", session=session, path="a.txt")
        saved = await browser.call(
            "files.write", session=session, path="a.txt", text="one\n2\n", stamp=file["stamp"]
        )
        assert target.read_bytes() == b"one\r\n2\r\n"
        target.write_text("agent")
        os.utime(target, ns=(1, 1))
        stale = await browser.reply(
            "files.write", session=session, path="a.txt", text="x", stamp=saved["stamp"]
        )
        assert "被修改过" in stale["error"] and target.read_text() == "agent"

        url = "/api/upload?" + urlencode({"session": session, "path": "", "name": "a.txt"})
        assert (await site.http("POST", url, body=b"new"))[0] == 401  # 没有 Origin
        assert (await site.http("POST", url, body=b"new", origin=site.origin))[0] == 409
        status, _, _ = await site.http(
            "POST", url + "&overwrite=1", body=b"new", origin=site.origin
        )
        assert status == 200 and target.read_bytes() == b"new"
        query = urlencode({"session": session, "path": "a.txt"})
        status, headers, body = await site.http("GET", f"/api/download?{query}")
        assert body == b"new" and headers["content-disposition"].startswith("attachment")
        assert [p.name for p in site.root.iterdir()] == ["a.txt"]


async def test_folder_downloads_as_zip(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """目录打成 zip 下载：保留空目录，不含 .git 与软链接；空目录、太大的目录先报原因。"""
    docs = site.root / "docs"
    (docs / "sub").mkdir(parents=True)
    (docs / "a.md").write_text("# a\n")
    (docs / "sub" / "b.txt").write_text("b" * 1000)
    (docs / "sub" / "中文.txt").write_text("你好")
    (docs / "empty").mkdir()
    (docs / ".git").mkdir()
    (docs / ".git" / "HEAD").write_text("ref")
    (tmp_path / "secret.txt").write_text("secret")
    (docs / "leak").symlink_to(tmp_path / "secret.txt")
    (docs / "outside").symlink_to(tmp_path)
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        info = await browser.call("files.inspect", session=session, path="docs")
        assert info == {
            "path": "docs",
            "name": "docs.zip",
            "folder": True,
            "size": 1010,
            "files": 3,
        }
        query = urlencode({"session": session, "path": "docs"})
        status, headers, body = await site.http("GET", f"/api/download?{query}")
        assert status == 200 and headers["content-type"] == "application/zip"
        assert headers["content-disposition"] == "attachment; filename*=utf-8''docs.zip"
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            assert archive.testzip() is None
            assert sorted(archive.namelist()) == [
                "docs/a.md",
                "docs/empty/",
                "docs/sub/b.txt",
                "docs/sub/中文.txt",
            ]
            assert archive.read("docs/sub/b.txt") == b"b" * 1000
            assert archive.read("docs/sub/中文.txt").decode() == "你好"

        file = await browser.call("files.inspect", session=session, path="docs/a.md")
        assert file == {"path": "docs/a.md", "name": "a.md", "folder": False, "size": 4, "files": 1}
        empty = await browser.reply("files.inspect", session=session, path="docs/empty")
        assert "空的" in empty["error"]
        for path in ("docs/leak", "docs/outside", "../secret.txt", "docs/nope"):
            assert "error" in await browser.reply("files.inspect", session=session, path=path)
            query = urlencode({"session": session, "path": path})
            assert (await site.http("GET", f"/api/download?{query}"))[0] == 400

        monkeypatch.setattr(downloads, "MAX_FOLDER_FILES", 2)
        big = await browser.reply("files.inspect", session=session, path="docs")
        assert "目录太大" in big["error"]
        query = urlencode({"session": session, "path": "docs"})
        assert (await site.http("GET", f"/api/download?{query}"))[0] == 400


async def test_mentioned_paths_resolve_only_inside_workspace(site: Site, tmp_path: Path) -> None:
    """对话里提到的路径：认行号后缀、引号、绝对路径；不存在的、工作区外的、网址都不认。"""
    (site.root / "src").mkdir()
    (site.root / "src" / "main.c").write_text("int main;\n")
    (site.root / "Makefile").write_text("all:\n")
    (tmp_path / "secret.txt").write_text("secret")
    (site.root / "leak").symlink_to(tmp_path / "secret.txt")
    absolute = str(site.root / "src" / "main.c")
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        found = await browser.call(
            "files.locate",
            session=session,
            paths=[
                "src/main.c:12",
                "`src`",
                "./src/main.c。",
                "Makefile",
                absolute,
                "src/main.c#L3-L9",
                "nope.c",
                "leak",
                "../secret.txt",
                str(tmp_path / "secret.txt"),
                "https://example.com/src/main.c",
                ".",
                "--flag",
                12,
            ],
        )
        main = {"path": "src/main.c", "folder": False, "size": 10}
        assert found == {
            "src/main.c:12": main,
            "`src`": {"path": "src", "folder": True, "size": 0},
            "./src/main.c。": main,
            "Makefile": {"path": "Makefile", "folder": False, "size": 5},
            absolute: main,
            "src/main.c#L3-L9": main,
        }
        assert "error" in await browser.reply("files.locate", session=session, paths="src")


async def test_download_command_hands_the_path_to_the_browser(site: Site) -> None:
    """/download <路径|序号> 交给浏览器去下载；不带参数时列出对话里提到的文件。"""
    (site.root / "a.txt").write_text("x")
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        reply = await browser.call("input", session=session, text="/download a.txt")
        assert reply == {"ui": "download", "path": "a.txt"}
        assert await browser.call("input", session=session, text="/download") == {}
        note = await browser.until(lambda e: e["type"] == "item" and e["item"]["kind"] == "system")
        assert "还没有提到" in note["item"]["text"]
        site.hub.views[session].session.append_message(
            {"role": "assistant", "content": "见 `a.txt`"}
        )
        reply = await browser.call("input", session=session, text="/download 1")
        assert reply == {"ui": "download", "path": "a.txt"}


async def test_file_tool_items_carry_their_path(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """读写单个文件的工具条目带上路径，浏览器据此给这一行配下载按钮；回放时也有。"""
    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn(tool="write_file"))
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=session, text="写")
        started = await browser.until(lambda e: e["type"] == "item" and e["item"]["kind"] == "tool")
        assert started["item"]["file"] == "a.txt"
        approval = await browser.until(lambda e: e["type"] == "approval")
        await browser.call(
            "approve", session=session, approval=approval["approval"]["id"], outcome="once"
        )
        await browser.finished()
    shell = ToolCall("c2", "run_command", json.dumps({"command": "ls", "path": "a.txt"}))
    assert "file" not in tool_item("x", shell, status="").payload()
    broken = ToolCall("c3", "read_file", "{not json")
    assert "file" not in tool_item("x", broken, status="").payload()


# ---- 设置 -------------------------------------------------------------------------


async def test_settings_round_trip_and_validation(site: Site) -> None:
    """有一处不合法就什么都不保存；保存后键位推送给所有浏览器。"""
    async with site.browser() as browser:
        await browser.call("session.open", session="")
        data = await browser.call("settings.get")
        assert data["suggestCount"] == 3  # 默认只生成 3 条下一问建议
        data["disabledSkills"] = []
        assert {"name": "gdb", "source": "内置"}.items() <= next(
            item for item in data["skillChoices"] if item["name"] == "gdb"
        ).items()
        broken = {**data, "model": "other", "keys": {**data["keys"], "panel.git": "x"}}
        assert "error" in await browser.reply("settings.save", **broken)
        assert site.hub.settings.model == "test-model"
        bad_count = {**data, "model": "other", "suggestCount": 9}
        assert "error" in await browser.reply("settings.save", **bad_count)
        assert site.hub.settings.suggest_count == 3
        good = {
            **data,
            "model": "other",
            "soul": "简洁",
            "suggestCount": 4,
            "keys": {**data["keys"], "panel.git": "f9"},
        }
        await browser.call("settings.save", **good)
        saved = await browser.call("settings.get")
        assert (saved["model"], saved["soul"].strip()) == ("other", "简洁")
        assert saved["suggestCount"] == 4
        assert saved["keys"]["panel.git"] == "f9"


async def test_model_providers_save_test_and_never_leak_keys(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模型来源：保存后进设置与模型列表，密钥不回传、留空即沿用；“测试”用表单里还没保存的值。"""
    seen: list[tuple[str, str, str | None]] = []

    async def fake_test(
        settings: Settings, provider: ProviderConfig, model: str | None = None
    ) -> ProviderTest:
        seen.append((provider.id, provider.api, model))
        return ProviderTest(True, "连通正常", ("✓ 模型列表：2 个",), 2, 120, model)

    monkeypatch.setattr(provider_service, "test_provider", fake_test)
    form = {
        "id": "relay",
        "name": "中转",
        "api": "anthropic",
        "baseUrl": "https://relay.test",
        "apiKey": "sk-relay-0123456789abcdef",
        "models": "c-1\nc-2",
    }
    async with site.browser() as browser:
        await browser.call("session.open", session="")
        data = await browser.call("settings.get")
        data["disabledSkills"] = []
        assert [row["id"] for row in data["providers"]] == ["default"]
        assert [kind["id"] for kind in data["apiKinds"]][:2] == ["openai-chat", "openai-responses"]

        result = await browser.call("providers.test", provider=form, model="c-1")
        assert result["ok"] and result["steps"] == ["✓ 模型列表：2 个"]
        await browser.call("providers.test", provider={"id": "default", "api": "gemini"})
        assert seen == [("relay", "anthropic", "c-1"), ("default", "gemini", None)]

        bad = {**data, "providers": [{"id": "Bad Id"}], "reasoningEffort": "high"}
        assert "不合法" in (await browser.reply("settings.save", **bad))["error"]
        assert site.hub.settings.reasoning_effort is None  # 有一处不合法就什么都不保存

        await browser.call(
            "settings.save", **{**data, "providers": [form], "reasoningEffort": "high"}
        )
        saved = await browser.call("settings.get")
        relay = saved["providers"][1]
        assert (relay["id"], relay["hasKey"], relay["keyPreview"]) == ("relay", True, "sk-re…cdef")
        assert "0123456789" not in json.dumps(saved)
        assert "中转/c-1" in saved["models"] and saved["reasoningEffort"] == "high"

        relay["baseUrl"] = "https://moved.test"  # 界面把行原样交回、密钥留空：沿用保存的
        await browser.call("settings.save", **{**saved, "disabledSkills": [], "providers": [relay]})
        (kept,) = site.hub.settings.providers
        assert kept.base_url == "https://moved.test" and kept.api_key is not None
        assert kept.api_key.get_secret_value() == "sk-relay-0123456789abcdef"


async def test_provider_editor_contract_keeps_config_sources_readonly(site: Site) -> None:
    """设置页拿到的 config 来源标为只读；保存时只交回界面管理的来源，config 来源保持不变。"""
    filed = ProviderConfig(
        id="filed",
        name="配置文件里的",
        base_url="https://filed.test/v1",
        api_key=SecretStr("sk-filed-0123456789"),
        source="config",
    )
    site.hub.base = site.hub.base.model_copy(update={"providers": (filed,)})
    site.hub.settings = site.hub.settings.model_copy(update={"providers": (filed,)})
    async with site.browser() as browser:
        await browser.call("session.open", session="")
        data = await browser.call("settings.get")
        rows = data["providers"]
        assert [(row["id"], row["source"], row["readonly"]) for row in rows] == [
            ("default", "config", True),
            ("filed", "config", True),
        ]
        assert rows[0]["hasKey"] and rows[0]["keyPreview"]
        assert rows[1]["hasKey"] and rows[1]["keyPreview"] == "sk-fi…6789"
        assert data["reasoningEffort"] == "auto"
        assert data["efforts"][0] == "auto" and {"off", "high", "max"} <= set(data["efforts"])
        assert [kind["id"] for kind in data["apiKinds"]][:2] == ["openai-chat", "openai-responses"]

        # 界面只提交界面管理的来源（字段与 providerForms 一致）；config 来源不传
        form = {
            "id": "relay",
            "name": "中转",
            "api": "gemini",
            "baseUrl": "https://relay.test/v1",
            "apiKey": "sk-relay-0123456789",
            "apiKeyEnv": "",
            "models": ["g-1", "g-2"],
            "maxOutputTokens": 4096,
            "enabled": True,
        }
        await browser.call(
            "settings.save",
            **{
                **data,
                "api": "anthropic",
                "baseUrl": "https://default.test/v1",
                "providers": [form],
                "reasoningEffort": "high",
            },
        )
        saved = await browser.call("settings.get")
        assert [(row["id"], row["source"], row["readonly"]) for row in saved["providers"]] == [
            ("default", "config", True),
            ("filed", "config", True),
            ("relay", "ui", False),
        ]
        filed_row = saved["providers"][1]
        assert (filed_row["baseUrl"], filed_row["hasKey"]) == ("https://filed.test/v1", True)
        assert (saved["api"], saved["baseUrl"], saved["reasoningEffort"]) == (
            "anthropic",
            "https://default.test/v1",
            "high",
        )
        assert [p.id for p in site.hub.settings.providers] == ["filed", "relay"]


async def test_provider_models_uses_unsaved_form_values(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """“获取模型”与“测试”用表单当前值（未保存、未启用的来源也能测），后端错误原样带回。"""
    seen: list[ProviderConfig] = []

    async def listing(settings: Settings, provider: ProviderConfig) -> list[str]:
        del settings
        seen.append(provider)
        return ["m-a", "m-b"]

    monkeypatch.setattr(model_catalog, "fetch_provider_models", listing)
    async with site.browser() as browser:
        await browser.call("session.open", session="")
        reply = await browser.call(
            "providers.models",
            provider={
                "id": "draft",
                "name": "草稿",
                "api": "anthropic",
                "baseUrl": "https://draft.test/v1",
                "apiKey": "sk-draft-0123456789",
                "apiKeyEnv": "",
                "models": "x\ny",
                "maxOutputTokens": 2048,
                "enabled": False,
            },
        )
        assert reply == {"models": ["m-a", "m-b"]}
        draft = seen[0]
        assert (draft.id, draft.api, draft.base_url, draft.models) == (
            "draft",
            "anthropic",
            "https://draft.test/v1",
            ("x", "y"),
        )
        assert (
            draft.api_key is not None and draft.api_key.get_secret_value() == "sk-draft-0123456789"
        )
        await browser.call(
            "providers.models",
            provider={"id": "default", "api": "gemini", "baseUrl": "https://g.test/v1/"},
        )
        assert (seen[1].id, seen[1].api, seen[1].base_url) == (
            "default",
            "gemini",
            "https://g.test/v1",
        )

        bad = await browser.reply("providers.models", provider={"id": "Bad Id"})
        assert "不合法" in bad["error"]
        bad_default = await browser.reply(
            "providers.models", provider={"id": "default", "api": "gemini", "baseUrl": ""}
        )
        assert "API 地址" in bad_default["error"]


async def test_meta_network_status_matches_strict_execution_gate(site: Site) -> None:
    from xsgent.agent.sandbox_linux import BwrapProvider, SandboxCapabilities

    site.hub._provider = BwrapProvider(
        capabilities=SandboxCapabilities(
            fs_write="verified",
            fs_read="unavailable",
            network="verified",
        )
    )
    async with site.browser() as browser:
        opened = await browser.call("session.open", session="")
        session_id = opened["meta"]["id"]
        compat = opened["meta"]["permission"]
        assert compat["requestedNetwork"] == "deny"
        assert compat["effectiveNetwork"] == "not-enforced"
        view = site.hub.views[session_id]
        view.session.set_permission("strict-on")
        strict = site.hub._meta(view)["permission"]
        assert strict["strict"] is True
        assert strict["requestedNetwork"] == "deny"
        assert strict["effectiveNetwork"] == "unavailable"
        view.session.set_permission("network-allow")
        assert site.hub._meta(view)["permission"]["effectiveNetwork"] == "unavailable"


async def test_meta_model_includes_effective_reasoning_effort(site: Site) -> None:
    """Web 模型按钮显示的模型名带当前生效的思考强度档位；auto 不带后缀，且 /effort 补全带说明。"""
    site.hub.settings = site.hub.settings.model_copy(update={"reasoning_effort": "high"})
    async with site.browser() as browser:
        hello = await browser.call("hello")
        assert hello.get("assetVersion")
        opened = await browser.call("session.open", session="")
        session_id = opened["meta"]["id"]
        assert opened["meta"]["model"] == "test-model · high"
        assert opened["meta"]["effort"]["current"] == "high"
        items = await browser.call("complete", session=session_id, line="/effort ")
        high_item = next(item for item in items if item["label"] == "high")
        assert "（当前）" in high_item["text"]
        site.hub.settings = site.hub.settings.model_copy(update={"reasoning_effort": None})
        opened = await browser.call("session.open", session="")
        assert opened["meta"]["model"] == "test-model"
        assert opened["meta"]["effort"]["current"] == "auto"


# ---- 终端 -------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="终端需要 POSIX PTY")
async def test_terminal_survives_page_reload(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """网页断开后 shell 继续运行，重新连接能看到之前的输出并接着用。"""
    monkeypatch.setenv("SHELL", "/bin/sh")
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        path = "/ws/terminal?" + urlencode({"session": session, "columns": 90, "lines": 20})

        async def read_until(socket: ClientConnection, text: str) -> str:
            seen = ""
            while text not in seen:
                data = await asyncio.wait_for(socket.recv(), 10)
                seen += data.decode(errors="replace") if isinstance(data, bytes) else ""
            return seen

        async with site.socket(path) as socket:
            hello = json.loads(await socket.recv())
            assert hello["replay"] is False
            await socket.send(b"X=kept; echo mark-$((40+2)); pwd; stty size\n")
            assert str(site.root) in await read_until(socket, "20 90")
        async with site.socket(path) as socket:
            assert json.loads(await socket.recv())["replay"] is True
            await read_until(socket, "mark-42")
            await socket.send(json.dumps({"resize": [100, 30]}))
            await socket.send(b"echo $X-$((1+1)); stty size\n")
            assert "kept-2" in await read_until(socket, "30 100")
            await socket.send(b"exit 3\n")
            while isinstance(data := await asyncio.wait_for(socket.recv(), 10), bytes):
                pass
            assert json.loads(data) == {"exit": 3}


async def test_terminal_can_be_closed_and_reopened(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """“重新打开”：浏览器要求结束 shell，之后同一个面板连上的是全新的 shell。"""
    monkeypatch.setenv("SHELL", "/bin/sh")
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        query = {"session": session, "slot": "s1", "columns": 80, "lines": 24}
        path = "/ws/terminal?" + urlencode(query)
        async with site.socket(path) as socket:
            assert json.loads(await socket.recv())["replay"] is False
            await socket.send(b"X=old; sleep 600\n")
            await socket.send(json.dumps({"close": True}))
            while isinstance(data := await asyncio.wait_for(socket.recv(), 10), bytes):
                pass
            assert "exit" in json.loads(data)
        async with site.socket(path) as socket:
            assert json.loads(await socket.recv())["replay"] is False  # 新的 shell，没有历史
            await socket.send(b"echo fresh-${X:-none}\n")
            seen = ""
            while "fresh-none" not in seen:
                data = await asyncio.wait_for(socket.recv(), 10)
                seen += data.decode(errors="replace") if isinstance(data, bytes) else ""


async def test_blank_session_is_deleted_when_switching_away(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """新开的会话一句话没说就切走：会话被删掉，不留在列表里；说过话的保留。"""
    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn())
    async with site.browser() as browser:
        used = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=used, text="第一问")
        await browser.finished()
        blank = (await browser.call("session.new", session=used))["meta"]["id"]
        # 页面上没有别的面板再看 blank：带上 leave，服务端停止推送并删掉空白会话
        await browser.call("session.open", session=used, leave=blank)
        ids = {row["id"] for row in await browser.call("sessions.list")}
        assert used in ids and blank not in ids
        assert blank not in site.hub.views


async def test_one_page_watches_several_sessions(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """一个页面分成多个对话面板：同时收到几个会话的事件；关掉最后一个看某会话的面板就不再推送。"""
    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn())
    async with site.browser() as browser:
        first = (await browser.call("session.open", session=""))["meta"]["id"]
        second = (await browser.call("session.new", session=first))["meta"]["id"]
        assert first != second
        for session in (first, second):
            await browser.call("input", session=session, text=f"问 {session[-4:]}")
            delta = await browser.until(
                lambda e, s=session: e["type"] == "delta" and e["session"] == s
            )
            assert delta["text"] == f"问 {session[-4:]}"
        await browser.call("session.close", session=second)
        await browser.call("input", session=second, text="没人看")
        await browser.call("input", session=first, text="还在看")
        await browser.until(lambda e: e["type"] == "delta" and e["text"] == "还在看")
        assert not any(e.get("session") == second and e["type"] == "delta" for e in browser.events)
        assert second in site.hub.views  # 说过话的会话保留，只是不再推给这个页面


async def test_file_changes_are_sent_expanded(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    """改文件的工具条目直接带上增删，浏览器不用再点开取详情。"""
    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn(tool="write_file"))
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=session, text="写")
        approval = await browser.until(lambda e: e["type"] == "approval")
        await browser.call(
            "approve", session=session, approval=approval["approval"]["id"], outcome="once"
        )
        event = await browser.until(
            lambda e: e["type"] == "item" and e["item"].get("status") == "success"
        )
        change = event["item"]["change"]
        assert change["newFile"] and change["added"] == 1 and "+x" in change["lines"]


async def test_create_folder_then_open_session_in_it(site: Site) -> None:
    """会话栏“新建目录…”：在父目录下建目录并在其中开会话；非法名字和重名报错。"""
    async with site.browser() as browser:
        await browser.call("session.open", session="")
        created = await browser.call("folders.create", parent=str(site.root), name="新项目")
        path = Path(created["path"])
        assert path == site.root.resolve() / "新项目" and path.is_dir()
        snapshot = await browser.call("session.new", cwd=str(path))
        assert snapshot["meta"]["id"] in site.hub.views
        for bad in ("", "..", "a/b"):
            with pytest.raises(Exception, match="目录名不合法"):
                await browser.call("folders.create", parent=str(site.root), name=bad)
        with pytest.raises(Exception, match="已存在"):
            await browser.call("folders.create", parent=str(site.root), name="新项目")


async def test_folder_browser_reports_platform_separator(site: Site) -> None:
    """目录选择器：浏览结果带平台分隔符，前端在 Windows 用反斜杠而不是混用正斜杠。"""
    async with site.browser() as browser:
        listing = await browser.call("folders", path=str(site.root))
        assert listing["path"] == str(site.root.resolve())
        assert listing["parent"] == str(site.root.resolve().parent)
        assert listing["folders"] == []
        assert listing["sep"] == os.sep
        drives = listing["drives"]
        assert isinstance(drives, list)
        if os.name == "nt":
            # Windows 清空输入时可选磁盘：返回本机盘符根
            assert drives and all(d.endswith(":\\") for d in drives)
        else:
            # POSIX 没有“磁盘”概念，不列磁盘
            assert drives == []


async def test_external_write_is_pushed_to_open_browser(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """浏览器开着会话、什么都不做：别处写入后，后台检查会主动推新快照并说明是谁改的。"""
    monkeypatch.setattr(hub_module, "_EXTERNAL_POLL_SECONDS", 0.05)
    site.hub._spawn(site.hub._watch_external(), "external-test")  # pyright: ignore[reportPrivateUsage]
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        SessionStore().load(session).append_message({"role": "user", "content": "来自命令行"})
        event = await browser.until(lambda e: e["type"] == "switch")
        texts = [str(item.get("text")) for item in event["snapshot"]["items"]]
        assert "来自命令行" in texts
        assert any("别处有更新" in text for text in texts)


async def test_metrics_rpc_snapshot_and_live_push(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Web 端会话快照与 metrics RPC 返回完整用量/tok/s/缓存结构，并在用量更新时主动推送。"""
    from xsgent.llm import TokenUsage

    async def fake_turn(
        settings: Any,
        question: str,
        registry: Any,
        session: Any,
        renderer: Any,
        **_kwargs: Any,
    ) -> str:
        del settings, question, registry
        session.record_usage(
            TokenUsage(
                prompt_tokens=2000,
                completion_tokens=200,
                total_tokens=2200,
                cached_tokens=1600,
                reasoning_tokens=40,
            ),
            duration_ms=2500,
            ttft_ms=500,
            generation_ms=2000,
            model="test-model",
        )
        renderer.usage(session.usage, session.usage)
        return "完成"

    monkeypatch.setattr(hub_module, "_run_agent_turn", fake_turn)
    async with site.browser() as browser:
        snap = await browser.call("session.open", session="")
        session = snap["meta"]["id"]
        assert "metrics" in snap and "metrics" in snap["meta"]

        await browser.call("input", session=session, text="测统计")
        pushed = await browser.until(
            lambda e: e["type"] == "metrics" and e["metrics"]["usage"]["total"] == 2200
        )
        assert pushed["metrics"]["cache"]["hitRate"] == 0.8
        assert pushed["metrics"]["speed"]["latestTokPerSec"] == 100.0
        assert pushed["metrics"]["speed"]["avgTtftMs"] == 500

        full = await browser.call("metrics", session=session, includeContext=True)
        assert full["usage"]["cached"] == 1600
        assert full["usage"]["uncached"] == 400
        assert len(full["series"]) == 1
        assert any(part["name"].startswith("系统提示词") for part in full["context"]["parts"])


async def test_preview_file_route_and_files_read_kinds(site: Site, tmp_path: Path) -> None:
    """/api/file 校验越界并设置安全 CSP；files.read 按扩展名返回查看器类型与压缩包清单。"""
    import zipfile

    (tmp_path / "outside.pdf").write_bytes(b"%PDF-1.4 outside")
    (site.root / "escape.pdf").symlink_to(tmp_path / "outside.pdf")
    (site.root / "report.pdf").write_bytes(b"%PDF-1.4 sample")
    (site.root / "book.xlsx").write_bytes(b"PK\x03\x04\x00fake-xlsx")
    (site.root / "note.docx").write_bytes(b"PK\x03\x04\x00fake-docx")
    (site.root / "data.csv").write_text("name,score\nAlice,95\n", "utf-8")
    (site.root / "page.html").write_text("<h1>Hi</h1><script>alert(1)</script>", "utf-8")
    (site.root / "icon.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", "utf-8")
    (site.root / "raw.bin").write_bytes(b"\x00\x01\x02")
    with zipfile.ZipFile(site.root / "pack.zip", "w") as zf:
        zf.writestr("a.txt", b"abc")

    assert (await site.http("GET", "/api/file?path=report.pdf", signed_in=False))[0] == 401
    assert (await site.http("GET", "/api/office-pdf?path=note.docx", signed_in=False))[0] == 401

    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]

        bad_q = urlencode({"session": session, "path": "escape.pdf"})
        assert (await site.http("GET", f"/api/file?{bad_q}"))[0] == 400

        pdf_q = urlencode({"session": session, "path": "report.pdf"})
        status, headers, body = await site.http("GET", f"/api/file?{pdf_q}")
        assert status == 200 and body == b"%PDF-1.4 sample"
        assert headers["content-type"] == "application/pdf"
        assert headers["content-disposition"].startswith("inline;")
        assert "frame-ancestors 'self'" in headers["content-security-policy"]
        assert "frame-ancestors 'none'" not in headers["content-security-policy"]

        # Range 请求支持音视频与大文件拖动
        status, headers, body = await site.http(
            "GET", f"/api/file?{pdf_q}", extra_headers={"Range": "bytes=0-3"}
        )
        assert status == 206 and body == b"%PDF"

        for fname in ("page.html", "icon.svg"):
            q = urlencode({"session": session, "path": fname})
            status, headers, _ = await site.http("GET", f"/api/file?{q}")
            assert status == 200 and "sandbox" in headers["content-security-policy"]

        xlsx_q = urlencode({"session": session, "path": "book.xlsx"})
        status, headers, _ = await site.http("GET", f"/api/file?{xlsx_q}")
        assert status == 200 and headers["content-disposition"].startswith("attachment;")

        xlsx_meta = await browser.call("files.read", session=session, path="book.xlsx")
        assert xlsx_meta["kind"] == "spreadsheet" and not xlsx_meta["editable"]

        docx_meta = await browser.call("files.read", session=session, path="note.docx")
        assert docx_meta["kind"] == "docx" and not docx_meta["editable"]

        csv_meta = await browser.call("files.read", session=session, path="data.csv")
        assert csv_meta["kind"] == "csv" and csv_meta["editable"] and "Alice" in csv_meta["text"]

        zip_meta = await browser.call("files.read", session=session, path="pack.zip")
        assert zip_meta["kind"] == "archive"
        assert zip_meta["archive"]["entries"][0]["name"] == "a.txt"

        bin_meta = await browser.call("files.read", session=session, path="raw.bin")
        assert bin_meta["kind"] == "message" and "二进制" in bin_meta["text"]

        # 非 Office 文件拒绝服务端转换
        (site.root / "note.txt").write_text("hi")
        bad_lo = urlencode({"session": session, "path": "note.txt"})
        assert (await site.http("GET", f"/api/office-pdf?{bad_lo}"))[0] == 400


async def test_workspaces_reorder_persists_and_broadcasts(site: Site) -> None:
    """Web 拖动调整项目顺序：写入全局顺序、广播给所有连接、保留隐藏项目并拒绝非法参数。"""
    async with site.browser() as browser:
        hello = await browser.call("hello")
        assert hello["workspaceOrder"] == []
        saved = await browser.call("workspaces.reorder", order=["/p/a", "/p/b", "/p/c"])
        assert saved == ["/p/a", "/p/b", "/p/c"]
        event = await browser.until(lambda e: e["type"] == "workspaceOrder")
        assert event["order"] == ["/p/a", "/p/b", "/p/c"]
        # 只重排可见子集 [c, a] 时，隐藏项 b 留在原位
        saved2 = await browser.call("workspaces.reorder", order=["/p/c", "/p/a"])
        assert saved2 == ["/p/c", "/p/b", "/p/a"]
        hello2 = await browser.call("hello")
        assert hello2["workspaceOrder"] == ["/p/c", "/p/b", "/p/a"]
        for bad in ("/p/a", [123], [""]):
            reply = await browser.reply("workspaces.reorder", order=bad)
            assert "无效的工作区顺序" in reply["error"]


async def test_session_feedback_persists_toggles_and_replays(site: Site) -> None:
    """Web 回答点赞/点踩：写入会话日志、广播条目更新、支持切换与取消、重开会话可恢复。"""
    session = site.hub.store.create(site.root)
    session.append_message({"role": "user", "content": "问题 1"})
    session.append_message({"role": "assistant", "content": "中间播报"})
    session.append_message({"role": "assistant", "content": "最终回答 1"})
    session.append_message({"role": "user", "content": "问题 2"})
    session.append_message({"role": "assistant", "content": "最终回答 2"})

    async with site.browser() as browser:
        await browser.call("hello")
        snap = await browser.call("session.open", session=session.id)
        assistants = [it for it in snap["items"] if it["kind"] == "assistant"]
        assert len(assistants) == 3
        # 仅每轮最后一条回答标记为可评价
        assert not assistants[0].get("ratable")
        assert assistants[1].get("ratable") is True
        assert assistants[2].get("ratable") is True

        first_final = assistants[1]["id"]
        second_final = assistants[2]["id"]

        res = await browser.call(
            "session.feedback", session=session.id, item=first_final, rating="up"
        )
        assert res == {"item": first_final, "rating": "up"}
        ev = await browser.until(
            lambda e: e["type"] == "item" and e["item"]["id"] == first_final
        )
        assert ev["item"]["feedback"] == "up"

        # 切到点踩，再取消评价
        await browser.call("session.feedback", session=session.id, item=second_final, rating="down")
        await browser.call("session.feedback", session=session.id, item=first_final, rating="down")
        await browser.call("session.feedback", session=session.id, item=first_final, rating="")

        reloaded = site.hub.store.load(session.id)
        assert reloaded.feedback == {4: "down"}

        # 重新打开会话应恢复已保存的评价状态
        snap2 = await browser.call("session.open", session=session.id)
        by_id = {it["id"]: it for it in snap2["items"]}
        assert "feedback" not in by_id[first_final]
        assert by_id[second_final]["feedback"] == "down"

        # 拒绝非法评分与对用户消息评分
        user_item = next(it["id"] for it in snap2["items"] if it["kind"] == "user")
        bad_role = await browser.reply(
            "session.feedback", session=session.id, item=user_item, rating="up"
        )
        assert "只能对助手" in bad_role["error"]
        bad_val = await browser.reply(
            "session.feedback", session=session.id, item=second_final, rating="star"
        )
        assert "不合法" in bad_val["error"]


async def test_audit_compare_and_multi_archetype_routes(site: Site) -> None:
    """/api/audit/compare 校验鉴权与参数、返回脱敏 Cohort 对比；/api/audit/multi 支持 archetype。"""

    def seed(day: str, ver: str, sha: str, edited: bool, secret: str = "") -> str:
        s = site.hub.store.create(site.root)
        p = site.hub.store.path_for(s.id)
        rows = [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line]
        rows[0]["created_at"] = f"{day}T10:00:00+00:00"
        rows[0]["xsgent_version"] = ver
        rows[0]["harness_git_sha"] = sha
        if secret:
            rows[0]["title"] = f"leak {secret}"
        p.write_text("\n".join(json.dumps(x) for x in rows) + "\n", encoding="utf-8")
        with p.open("a", encoding="utf-8") as fh:
            if edited:
                fh.write(
                    json.dumps(
                        {
                            "type": "tool/executed",
                            "turn_id": "t1",
                            "tool": "edit_file",
                            "status": "ok",
                            "target_paths": ["src/a.py"],
                            "edit": {"added_lines": 3, "removed_lines": 1},
                        }
                    )
                    + "\n"
                )
            else:
                fh.write(
                    json.dumps(
                        {
                            "type": "tool/executed",
                            "turn_id": "t1",
                            "tool": "read_file",
                            "status": "ok",
                            "target_paths": ["src/a.py"],
                        }
                    )
                    + "\n"
                )
            fh.write(
                json.dumps(
                    {
                        "type": "turn/completed",
                        "turn_id": "t1",
                        "status": "completed",
                        "timing_ms": {"wall": 1000, "active": 1000, "approval_wait": 0},
                    }
                )
                + "\n"
            )
        return s.id

    seed("2026-12-01", "0.1.0", "111aaaa", edited=True, secret="sk-WEBSECRET9999999999")
    seed("2026-12-20", "0.2.0", "222bbbb", edited=True)
    seed("2026-12-21", "0.2.0", "222bbbb", edited=False)

    # 未登录返回 401
    status, _, _ = await site.http(
        "GET", "/api/audit/compare?split_date=2026-12-15", signed_in=False
    )
    assert status == 401

    # 缺少切片参数返回 400
    status, _, body = await site.http("GET", "/api/audit/compare")
    assert status == 400 and "切片参数" in body.decode("utf-8")

    # 非法日期返回 400
    status, _, body = await site.http("GET", "/api/audit/compare?split_date=not-a-date")
    assert status == 400 and "YYYY-MM-DD" in body.decode("utf-8")

    # 正常 Cohort 对比 + 默认脱敏（即使传 redact=none 也回落 standard）
    status, _, body = await site.http(
        "GET", "/api/audit/compare?split_date=2026-12-15&archetype=single_file_edit&redact=none"
    )
    assert status == 200
    text = body.decode("utf-8")
    assert "sk-WEBSECRET9999999999" not in text
    data = json.loads(text)
    assert data["mode"] == "split_date"
    assert data["before_count"] == 1 and data["after_count"] == 1
    assert data["redaction"]["profile"] == "standard"

    # /api/audit/multi?archetype=...
    status, _, body = await site.http("GET", "/api/audit/multi?since=all&archetype=qa_research")
    assert status == 200
    multi = json.loads(body.decode("utf-8"))
    assert multi["scope"]["archetype"] == "qa_research"
    assert multi["scope"]["session_count"] == 1


# ---- 交互式提问（设计 0019） ----------------------------------------------------


def _ask_web_turn(
    responses: list[AskResponse],
    *,
    gate: asyncio.Event | None = None,
) -> Any:
    """假回合：发起一次 ask_user 提问，记录结果并渲染提问工具行。"""

    async def fake(
        settings: Settings,
        question: str,
        registry: Any,
        session: Session,
        renderer: Any,
        *,
        ask_responders: Any = None,
        **_: Any,
    ) -> None:
        del settings, registry
        assert ask_responders is not None and len(ask_responders) == 1
        session.append_message({"role": "user", "content": question})
        renderer.start_status()
        if gate is not None:
            await gate.wait()
        call = ToolCall(
            id="ask_web_1",
            name=ASK_TOOL_NAME,
            arguments=json.dumps(
                {
                    "header": "配置存储",
                    "question": "要把配置存储换成哪种方案？",
                    "options": [
                        {"label": "沿用 JSON", "description": "改动最小", "recommended": True},
                        {"label": "迁移 SQLite", "description": "支持并发写"},
                        {"label": "拆分成目录", "description": "便于共享"},
                    ],
                },
                ensure_ascii=False,
            ),
        )
        request = AskRequest(
            request_id="ask_1",
            session_id=session.id,
            call_id=call.id,
            header="配置存储",
            question="要把配置存储换成哪种方案？",
            options=(
                AskOption("o1", "沿用 JSON", "改动最小", recommended=True),
                AskOption("o2", "迁移 SQLite", "支持并发写"),
                AskOption("o3", "拆分成目录", "便于共享"),
            ),
        )
        renderer.tool_call(call)
        renderer.status(StatusPhase.AWAITING_USER, ASK_TOOL_NAME)
        response = await ask_responders[0](request)
        responses.append(response)
        result = format_ask_result(request, response)
        renderer.tool_result(call, result)
        renderer.text("继续处理")
        session.append_message({"role": "assistant", "content": "继续处理"})
        renderer.finish()

    return fake


@pytest.mark.parametrize(
    ("rpc_args", "expected", "expected_summary"),
    [
        (
            {"outcome": "answer", "option": "o1"},
            AskResponse(AskOutcome.ANSWERED, option_id="o1"),
            "已选择：沿用 JSON（推荐）",
        ),
        (
            {"outcome": "custom", "text": "  用 TOML  "},
            AskResponse(AskOutcome.CUSTOM, text="用 TOML"),
            "自定义：用 TOML",
        ),
        (
            {"outcome": "skip"},
            AskResponse(AskOutcome.SKIPPED),
            "已跳过",
        ),
    ],
)
async def test_ask_user_waits_across_reconnects_and_responds(
    site: Site,
    monkeypatch: pytest.MonkeyPatch,
    rpc_args: dict[str, Any],
    expected: AskResponse,
    expected_summary: str,
) -> None:
    """断线重连后提问仍挂起，快照含 asks、live_payload 为 question，回答/非法/重复应答均正确。"""
    responses: list[AskResponse] = []
    monkeypatch.setattr(hub_module, "_run_agent_turn", _ask_web_turn(responses))
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=session, text="帮我选方案")
        ev = await browser.until(lambda e: e["type"] == "ask")
        assert ev["ask"]["id"] == "ask_1"
        assert ev["ask"]["options"][0]["recommended"] is True

    # 断开后重新打开会话，快照与状态均反映等待回答
    async with site.browser() as browser:
        snapshot = await browser.call("session.open", session=session)
        [ask] = snapshot["asks"]
        assert ask["id"] == "ask_1" and ask["header"] == "配置存储"
        view = site.hub.views[session]
        assert view.badge() == {"kind": "question", "text": "待回答"}
        live = view.live_payload()
        assert live["state"] == "question" and live["phaseKind"] == "awaiting_user"

        # 非法选项与空自定义被拒绝，不消耗挂起提问
        bad_opt = await browser.reply(
            "ask.respond", session=session, ask="ask_1", outcome="answer", option="o9"
        )
        assert "不符合" in bad_opt["error"]
        bad_custom = await browser.reply(
            "ask.respond", session=session, ask="ask_1", outcome="custom", text="   "
        )
        assert "不符合" in bad_custom["error"]

        # 合法回答让回合继续并广播 ask.done
        await browser.call("ask.respond", session=session, ask="ask_1", **rpc_args)
        await browser.until(lambda e: e["type"] == "ask.done" and e["id"] == "ask_1")
        done_item = await browser.until(
            lambda e: e["type"] == "item"
            and e["item"].get("name") == ASK_TOOL_NAME
            and e["item"].get("status") == "success"
        )
        assert done_item["item"]["summary"] == expected_summary
        await browser.finished()
        assert responses == [expected]

        # 展开详情返回结构化 ask 视图且不暴露原始 JSON arguments
        details = await browser.call("item", session=session, item=done_item["item"]["id"])
        assert details["format"] == "ask"
        assert details["question"] == "要把配置存储换成哪种方案？"
        assert "arguments" not in details
        if expected.outcome is AskOutcome.ANSWERED:
            assert details["selectedLabel"] == "沿用 JSON"

        # 重复提交报错
        again = await browser.reply(
            "ask.respond", session=session, ask="ask_1", outcome="skip"
        )
        assert "已经处理" in again["error"]


async def test_ask_user_interrupt_broadcasts_done_and_clears_pending(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """等待回答时中断回合：撤下 pending、广播 ask.done，重开会话不再残留旧弹窗。"""
    responses: list[AskResponse] = []
    monkeypatch.setattr(hub_module, "_run_agent_turn", _ask_web_turn(responses))
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=session, text="要中断")
        await browser.until(lambda e: e["type"] == "ask")
        await browser.call("interrupt", session=session)
        await browser.until(lambda e: e["type"] == "ask.done" and e["id"] == "ask_1")
        await browser.finished()
        snap = await browser.call("session.open", session=session)
        assert snap["asks"] == []
        assert not site.hub.views[session].asks


async def test_background_ask_waits_until_session_opened(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """后台会话发起提问时不阻塞别的会话，列表显示待回答角标，切回后快照带 asks。"""
    responses: list[AskResponse] = []
    gate = asyncio.Event()
    monkeypatch.setattr(hub_module, "_run_agent_turn", _ask_web_turn(responses, gate=gate))
    async with site.browser() as browser:
        first = (await browser.call("session.open", session=""))["meta"]["id"]
        await browser.call("input", session=first, text="后台提问")
        second = (await browser.call("session.new", leave=first))["meta"]["id"]
        assert second != first
        gate.set()
        await browser.until(lambda e: e["type"] == "toast" and "等待回答" in e["text"])
        rows = await browser.call("sessions.list")
        first_row = next(r for r in rows if r["id"] == first)
        assert first_row["badge"] == {"kind": "question", "text": "待回答"}

        snap = await browser.call("session.open", session=first)
        assert len(snap["asks"]) == 1 and snap["asks"][0]["id"] == "ask_1"
        await browser.call("ask.respond", session=first, ask="ask_1", outcome="answer", option="o2")
        await browser.finished()
        assert responses == [AskResponse(AskOutcome.ANSWERED, option_id="o2")]



async def test_speech_ws_real_route_auth_setup_close_and_disconnect(
    site: Site, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from xsgent.app.sources import DOUBAO_REALTIME_WSS_URL, validate_speech_sources
    from xsgent.config import save_speech_sources_store
    from xsgent.web import speech_bridge
    from xsgent.web.routes import ws as ws_routes

    key = "fake-only-speech-secret"
    save_speech_sources_store(validate_speech_sources({
        "enabled": True, "defaultSourceId": "sp", "sources": [
            {"id": "sp", "name": "mock", "apiKey": key},
        ],
    }))
    async with site.browser() as browser:
        sid = (await browser.call("session.open", session=""))["meta"]["id"]

    upstream_calls: list[str] = []
    entered, exited = asyncio.Event(), asyncio.Event()
    send_audio: list[dict[str, Any]] = []

    @contextlib.asynccontextmanager
    async def upstream(endpoint: str, api_key: str, **_: Any):
        assert endpoint == DOUBAO_REALTIME_WSS_URL and api_key == key
        upstream_calls.append(endpoint)
        if len(upstream_calls) == 2:
            try:
                entered.set()
                await asyncio.Event().wait()
                yield None
            finally:
                exited.set()
            return
        events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        events.put_nowait({"type": "session.created"})

        class FakeVendor:
            async def send(self, message: str) -> None:
                payload = json.loads(message)
                send_audio.append(payload)
                if payload["type"] == "session.close":
                    events.put_nowait({
                        "type": "conversation.item.input_audio_transcription.completed",
                        "item_id": "item-1", "transcript": "mock transcript",
                    })
                    events.put_nowait({"type": "session.closed"})

            async def recv(self) -> str:
                return json.dumps(await events.get())

        yield FakeVendor()

    monkeypatch.setattr(speech_bridge, "connect_speech_upstream", upstream)
    monkeypatch.setattr(ws_routes, "_SPEECH_START_TIMEOUT_SECONDS", 0.075)

    # Malformed first frame and idle handshake cannot connect the vendor.
    async with site.socket("/ws/speech") as sock:
        await sock.send(b"wrong first frame")
        error = json.loads(await sock.recv())
        assert error["code"] == "INVALID_START_FRAME"
    async with site.socket("/ws/speech") as sock:
        error = json.loads(await asyncio.wait_for(sock.recv(), 1))
        assert error["code"] == "START_TIMEOUT"
    assert not upstream_calls
    monkeypatch.setattr(ws_routes, "_SPEECH_START_TIMEOUT_SECONDS", 2.0)

    def start(rid: str) -> str:
        return json.dumps({"type": "start", "session": sid, "recordingId": rid})

    async with site.socket("/ws/speech") as sock:
        await sock.send(start("recording-1"))
        ready = json.loads(await asyncio.wait_for(sock.recv(), 1))
        assert ready == {"type": "ready", "recordingId": "recording-1"}
        await sock.send(b"\x00" * 16)
        await sock.send(json.dumps({"type": "stop", "recordingId": "recording-1"}))
        final = json.loads(await asyncio.wait_for(sock.recv(), 1))
        closed = json.loads(await asyncio.wait_for(sock.recv(), 1))
        assert final["text"] == "mock transcript"
        assert closed["reason"] == "completed" and closed["finalText"] == "mock transcript"
        assert key not in json.dumps([ready, final, closed])

    # A real browser websocket disconnect while vendor __aenter__ is waiting
    # cancels that upstream immediately; a new session can enter the same slot.
    async with site.socket("/ws/speech") as sock:
        await sock.send(start("recording-2"))
        await asyncio.wait_for(entered.wait(), 1)
    await asyncio.wait_for(exited.wait(), 1)
    async with site.socket("/ws/speech") as sock:
        await sock.send(start("recording-3"))
        assert json.loads(await asyncio.wait_for(sock.recv(), 1))["type"] == "ready"
        await sock.send(json.dumps({"type": "cancel", "recordingId": "recording-3"}))
        assert json.loads(await asyncio.wait_for(sock.recv(), 1))["reason"] == "cancelled"
    assert len(upstream_calls) == 3
    assert sum(row["type"] == "input_audio_buffer.append" for row in send_audio) == 1

async def test_suggestions_discard_late_responses_after_toggle_switch_and_input(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real WebSocket turn and toggle paths, with fake provider ignoring cancellation."""
    import xsgent.agent.suggest as suggest_module

    monkeypatch.setattr(hub_module, "_run_agent_turn", _turn())
    started: asyncio.Queue[tuple[asyncio.Event, asyncio.Event]] = asyncio.Queue()

    async def delayed(_settings: Settings, _session: Session) -> list[str]:
        release, finished = asyncio.Event(), asyncio.Event()
        await started.put((release, finished))
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        finally:
            finished.set()
        return ["old response"]

    monkeypatch.setattr(suggest_module, "suggest_followups", delayed)

    async def release_and_check(
        browser: Any, session: str, release: asyncio.Event, finished: asyncio.Event
    ) -> None:
        release.set()
        await asyncio.wait_for(finished.wait(), 3)
        snapshot = await browser.call("session.open", session=session)
        assert snapshot["meta"]["suggestions"] == []

    async with site.browser() as browser:
        session = (await browser.call("session.new"))["meta"]["id"]
        await browser.call("session.suggest", session=session, enabled=True)
        await browser.call("input", session=session, text="first")
        release, finished = await asyncio.wait_for(started.get(), 3)
        await browser.call("session.suggest", session=session, enabled=False)
        await release_and_check(browser, session, release, finished)
        await browser.call("input", session=session, text="disabled")
        await browser.finished()
        assert started.empty()

        await browser.call("session.suggest", session=session, enabled=True)
        await browser.call("input", session=session, text="switch")
        release, finished = await asyncio.wait_for(started.get(), 3)
        await browser.call("session.new", leave=session)
        await release_and_check(browser, session, release, finished)

        await browser.call("input", session=session, text="before replacement")
        release, finished = await asyncio.wait_for(started.get(), 3)
        await browser.call("input", session=session, text="replacement")
        newest_release, newest_finished = await asyncio.wait_for(started.get(), 3)
        await release_and_check(browser, session, release, finished)
        assert site.hub.views[session].suggest_task is not None
        newest_release.set()
        await asyncio.wait_for(newest_finished.wait(), 3)
        snapshot = await browser.call("session.open", session=session)
        assert snapshot["meta"]["suggestions"] == ["old response"]


@pytest.mark.parametrize("archived", [False, True])
async def test_delete_session_confirmed_rpc(site: Site, archived: bool) -> None:
    session = site.hub.store.create(site.root)
    session.set_title("待删除会话")
    session.set_archived(archived)
    async with site.browser() as browser, site.browser() as other:
        await browser.call("session.open", session=session.id)
        await other.call("session.open", session=session.id)
        assert "error" in await browser.reply("session.delete", session=session.id)
        assert "error" in await browser.reply("session.delete", session=session.id, confirmed=False)
        assert "error" in await browser.reply(
            "session.delete", session=session.id, confirmed="true"
        )
        with site.hub.store.acquire_lease(session):
            assert "error" in await browser.reply(
                "session.delete", session=session.id, confirmed=True
            )
        assert site.hub.store.exists(session.id)
        queued = site.hub.inbox.enqueue(session.id, text="pending")
        assert "error" in await browser.reply("session.delete", session=session.id, confirmed=True)
        assert not site.hub.store.is_deleted(session.id)
        site.hub.inbox.remove(session.id, queued.id)
        assert await browser.call("session.delete", session=session.id, confirmed=True) == {
            "ok": True
        }
        closed = await other.until(lambda e: e.get("type") == "closed" and e.get("deleted") is True)
        assert closed["session"] == session.id
        assert not site.hub.store.exists(session.id)
        assert "error" in await other.reply("session.open", session=session.id)
        assert session.id not in {row["id"] for row in await browser.call("sessions.list")}
