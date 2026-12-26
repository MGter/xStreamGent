"""Web UI 升级后端测试：头像管理、文件上传附件、分会话面板持久化与子代理实时富状态。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import http.client
import json
import struct
import zlib
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest
import uvicorn
from pydantic import SecretStr
from websockets.asyncio.client import ClientConnection, connect

from xsgent import persona
from xsgent.agent.approval import ApprovalRequest
from xsgent.agent.session import Session, SessionStore
from xsgent.app import preferences
from xsgent.app.pairing import create_pairing_ticket
from xsgent.attachments import (
    Attachment,
    attachment_from_dict,
    save_uploaded_attachment,
)
from xsgent.config import Settings, xsgent_home
from xsgent.remote import active as remote_active
from xsgent.status import StatusActivity, StatusPhase
from xsgent.web import hub as hub_module
from xsgent.web.hub import Hub, PendingApproval, QueuedInput, StagedMessage
from xsgent.web.server import _listen, create_app

TOKEN = "u" * 40


def _png_bytes(width: int = 1, height: int = 1) -> bytes:
    """生成最小合法 PNG 字节。"""

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\xff\x00\x00" * width for _ in range(height))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw)) + chunk(
        b"IEND", b""
    )


def _gif_bytes() -> bytes:
    return (
        b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff"
        b"!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
    )


def _jpeg_bytes() -> bytes:
    return b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _webp_bytes() -> bytes:
    return b"RIFF\x1a\x00\x00\x00WEBP" + b"VP8L" + b"\x00" * 16


def _data_url(media_type: str, raw: bytes) -> str:
    return f"data:{media_type};base64,{base64.b64encode(raw).decode('ascii')}"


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

    async def until(self, wanted: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
        while True:
            while self.events:
                event = self.events.pop(0)
                if wanted(event):
                    return event
            self.events.append(await self._receive())


class Site:
    def __init__(self, hub: Hub, port: int, root: Path) -> None:
        self.hub = hub
        self.port = port
        self.root = root
        self.cookie = ""

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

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
    assert status == 303
    result.cookie = headers["set-cookie"].split(";")[0]
    try:
        yield result
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)
        remote_active.set_active(None)


# ---- 1. 头像后端 --------------------------------------------------------------------


def test_persona_avatars_lifecycle_and_validation() -> None:
    """头像按魔数识别格式、替换时清理旧扩展名，并拒绝空文件、超限、非图片和非法角色。"""
    assert persona.avatar_urls() == {"user": None, "agent": None}
    assert persona.avatar_file("user") is None

    png = _png_bytes()
    url_png = persona.save_avatar("user", png)
    assert url_png.startswith("/api/avatar/user?v=")
    found = persona.avatar_file("user")
    assert found is not None and found[0].suffix == ".png" and found[1] == "image/png"

    gif = _gif_bytes()
    url_gif = persona.save_avatar("user", gif, declared_type="image/gif")
    assert url_gif.startswith("/api/avatar/user?v=")
    assert not (persona.avatars_dir() / "user.png").exists()
    found_gif = persona.avatar_file("user")
    assert found_gif is not None and found_gif[0].suffix == ".gif" and found_gif[1] == "image/gif"

    persona.save_avatar("agent", _jpeg_bytes())
    assert persona.avatar_file("agent") is not None
    assert persona.avatar_file("agent")[1] == "image/jpeg"  # type: ignore[index]

    persona.save_avatar("agent", _webp_bytes())
    assert not (persona.avatars_dir() / "agent.jpg").exists()
    found_webp = persona.avatar_file("agent")
    assert found_webp is not None and found_webp[1] == "image/webp"

    with pytest.raises(ValueError, match="非法"):
        persona.avatar_file("admin")
    with pytest.raises(ValueError, match="非法"):
        persona.save_avatar("system", png)
    with pytest.raises(ValueError, match="为空"):
        persona.save_avatar("user", b"")
    with pytest.raises(ValueError, match="过大"):
        persona.save_avatar("user", b"\x89PNG\r\n\x1a\n" + b"0" * persona.MAX_AVATAR_BYTES)
    with pytest.raises(ValueError, match="不支持"):
        persona.save_avatar("user", b"not an image", declared_type="text/plain")

    persona.delete_avatar("user")
    assert persona.avatar_file("user") is None
    assert persona.avatar_urls()["user"] is None
    assert persona.avatar_urls()["agent"] is not None


async def test_avatar_http_and_ws_broadcast(site: Site) -> None:
    """GET /api/avatar/{role} 鉴权与缓存正确；avatar.set/clear 广播给所有已连接客户端。"""
    assert (await site.http("GET", "/api/avatar/user", signed_in=False))[0] == 401
    assert (await site.http("GET", "/api/avatar/user"))[0] == 404
    assert (await site.http("GET", "/api/avatar/unknown"))[0] == 404

    png = _png_bytes(2, 2)
    async with site.browser() as b1, site.browser() as b2:
        hello = await b1.call("hello")
        assert hello["avatars"] == {"user": None, "agent": None}

        res = await b1.call("avatar.set", role="user", dataUrl=_data_url("image/png", png))
        url = res["avatars"]["user"]
        assert url and url.startswith("/api/avatar/user?v=")

        evt = await b2.until(lambda e: e["type"] == "avatars")
        assert evt["avatars"]["user"] == url

        status, headers, body = await site.http("GET", url)
        assert status == 200
        assert body == png
        assert headers["content-type"] == "image/png"
        assert "immutable" in headers["cache-control"]
        assert "max-age=31536000" in headers["cache-control"]

        # 拒绝非法请求
        bad_role = await b1.reply("avatar.set", role="root", dataUrl=_data_url("image/png", png))
        assert "error" in bad_role
        bad_data = await b1.reply("avatar.set", role="agent", dataUrl="not-a-data-url")
        assert "error" in bad_data
        bad_img = await b1.reply("avatar.set", role="agent", dataUrl=_data_url("image/png", b"xyz"))
        assert "error" in bad_img

        cleared = await b2.call("avatar.clear", role="user")
        assert cleared["avatars"]["user"] is None
        evt_set_on_b1 = await b1.until(lambda e: e["type"] == "avatars")
        assert evt_set_on_b1["avatars"]["user"] == url
        evt_clear = await b1.until(lambda e: e["type"] == "avatars")
        assert evt_clear["avatars"]["user"] is None
        assert (await site.http("GET", "/api/avatar/user"))[0] == 404


# ---- 2. Web 文件与图片上传附件 -------------------------------------------------------


def test_uploaded_attachment_helpers_and_security(tmp_path: Path) -> None:
    """上传附件支持同名去重、文本内联、路径遍历拒绝与旧版 image dataUrl 兼容。"""
    uploads = tmp_path / "uploads"
    root = tmp_path / "work"
    root.mkdir()

    a1 = save_uploaded_attachment(uploads, "notes.txt", "你好世界".encode(), root=root)
    a2 = save_uploaded_attachment(uploads, "notes.txt", b"second", root=root)
    assert a1.kind == "file" and a1.upload_name == "notes.txt" and a1.text_content == "你好世界"
    assert a2.upload_name == "notes_2.txt"
    assert a1.payload()["uploadName"] == "notes.txt"

    resolved = attachment_from_dict(
        {"kind": "file", "name": "展示名.txt", "uploadName": "notes.txt"},
        uploads_dir=uploads,
        root=root,
    )
    assert resolved.name == "展示名.txt"
    assert resolved.upload_name == "notes.txt"
    assert resolved.text_content == "你好世界"

    # 必须提供 uploads_dir，且拒绝任何路径穿越
    with pytest.raises(ValueError, match="上传目录"):
        attachment_from_dict({"kind": "file", "uploadName": "notes.txt"})
    for bad in ("", "../secret.txt", "a/b.txt", "a\\b.txt", "a..b.txt", "bad\x00.txt"):
        with pytest.raises(ValueError, match="不合法"):
            attachment_from_dict({"kind": "file", "uploadName": bad}, uploads_dir=uploads)
    with pytest.raises(ValueError, match="找不到"):
        attachment_from_dict({"kind": "file", "uploadName": "missing.txt"}, uploads_dir=uploads)

    # 向后兼容纯 dataUrl 图片
    img_att = attachment_from_dict(
        {"name": "pic.png", "dataUrl": _data_url("image/png", _png_bytes())}
    )
    assert img_att.kind == "image" and img_att.data_url is not None and img_att.upload_name is None


async def test_chat_upload_route_and_input_flow(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """POST /api/chat-upload 鉴权/体积限制与 WS input/staged/queue 完整串联。"""
    async with site.browser() as browser:
        session = (await browser.call("session.open", session=""))["meta"]["id"]
        qs_text = urlencode({"session": session, "name": "hello.py"})

        # 未登录 / 跨源拒绝
        assert (
            await site.http(
                "POST", f"/api/chat-upload?{qs_text}", body=b"print(1)", signed_in=False
            )
        )[0] == 401
        assert (
            await site.http(
                "POST",
                f"/api/chat-upload?{qs_text}",
                body=b"print(1)",
                origin="http://evil.example",
            )
        )[0] == 401

        # 不存在的会话
        assert (
            await site.http(
                "POST",
                "/api/chat-upload?session=nonexistent&name=a.txt",
                body=b"hi",
                origin=site.origin,
            )
        )[0] == 400

        # 上传文本文件
        status, _, body = await site.http(
            "POST", f"/api/chat-upload?{qs_text}", body=b"print(123)\n", origin=site.origin
        )
        assert status == 200
        text_meta = json.loads(body)
        assert text_meta["kind"] == "file"
        assert text_meta["uploadName"] == "hello.py"
        assert text_meta["inlineText"] is True
        assert text_meta["dataUrl"] is None
        assert (xsgent_home() / "uploads" / session / "hello.py").read_bytes() == b"print(123)\n"

        # 上传二进制文件
        qs_bin = urlencode({"session": session, "name": "blob.bin"})
        status, _, body = await site.http(
            "POST", f"/api/chat-upload?{qs_bin}", body=b"\x00\x01\x02\xff", origin=site.origin
        )
        assert status == 200
        bin_meta = json.loads(body)
        assert bin_meta["kind"] == "file" and bin_meta["inlineText"] is False

        # 上传图片文件
        png = _png_bytes(3, 2)
        qs_img = urlencode({"session": session, "name": "shot.png"})
        status, _, body = await site.http(
            "POST", f"/api/chat-upload?{qs_img}", body=png, origin=site.origin
        )
        assert status == 200
        img_meta = json.loads(body)
        assert img_meta["kind"] == "image"
        assert isinstance(img_meta["dataUrl"], str) and img_meta["dataUrl"].startswith(
            "data:image/png;base64,"
        )

        # 超限返回 413（monkeypatch 上限避免测试构造 50MB 请求体）
        monkeypatch.setattr("xsgent.web.server.MAX_EXTERNAL_COPY_BYTES", 10)
        status, _, _ = await site.http(
            "POST", f"/api/chat-upload?{qs_text}", body=b"0123456789ABCDEF", origin=site.origin
        )
        assert status == 413

        # 用上传后的文件 + 图片走暂存区（运行中）与 take/take_all
        gate = asyncio.Event()
        received_attachments: list[Attachment] = []

        async def fake_turn(
            settings: Settings,
            question: str,
            registry: Any,
            sess: Session,
            renderer: Any,
            *,
            attachments: Any = (),
            **_: Any,
        ) -> None:
            del settings, registry
            received_attachments.extend(attachments)
            sess.append_message({"role": "user", "content": question})
            await gate.wait()
            sess.append_message({"role": "assistant", "content": "ok"})
            renderer.text("ok")

        monkeypatch.setattr(hub_module, "_run_agent_turn", fake_turn)
        await browser.call("input", session=session, text="开始")
        await browser.until(lambda e: e["type"] == "meta" and e["meta"]["running"])

        staged_res = await browser.call(
            "input",
            session=session,
            text="顺便看这个",
            mode="stage",
            attachments=[
                {"kind": "file", "name": text_meta["name"], "uploadName": text_meta["uploadName"]},
                {"kind": "image", "name": img_meta["name"], "dataUrl": img_meta["dataUrl"]},
            ],
        )
        staged = staged_res["staged"]
        assert staged["attachmentCount"] == 2
        assert staged["attachmentKinds"] == ["file", "image"]
        assert staged["attachmentNames"] == ["hello.py", "shot.png"]

        taken = await browser.call("staged.take", session=session, id=staged["id"])
        assert [a["kind"] for a in taken["attachments"]] == ["file", "image"]
        assert taken["attachments"][0]["uploadName"] == "hello.py"

        # 排队预览文案区分图片与文件
        queued = QueuedInput(
            "说明",
            (
                Attachment(
                    name="a.py", media_type="text/x-python", kind="file", upload_name="a.py"
                ),
                Attachment(name="b.png", media_type="image/png", kind="image", data_url="data:x"),
            ),
        )
        assert queued.preview() == "说明 [1 张图片 · 1 个文件]"
        assert queued.display_text() == "说明 [1 张图片 · 1 个文件]"

        staged_msg = StagedMessage(id="s1", text="hi", attachments=queued.attachments)
        assert staged_msg.payload()["attachmentKinds"] == ["file", "image"]

        gate.set()
        await browser.until(lambda e: e["type"] == "meta" and not e["meta"]["running"])

        # 直接提交带上传文件的消息
        await browser.call(
            "input",
            session=session,
            text="分析脚本",
            attachments=[
                {"kind": "file", "name": "hello.py", "uploadName": text_meta["uploadName"]}
            ],
        )
        await browser.until(lambda e: e["type"] == "meta" and not e["meta"]["running"])
        assert any(a.kind == "file" and a.upload_name == "hello.py" for a in received_attachments)


# ---- 3. 分会话右侧面板持久化 -------------------------------------------------------


def test_web_panels_persistence_and_pruning(monkeypatch: pytest.MonkeyPatch) -> None:
    """web-panels.json 损坏兜底、原子写入以及按 updatedAt 裁剪超出上限的旧记录。"""
    assert preferences.load_web_panels() == {}
    panel_file = xsgent_home() / "web-panels.json"
    panel_file.write_text("{broken json", encoding="utf-8")
    assert preferences.load_web_panels() == {}

    monkeypatch.setattr(preferences, "WEB_PANELS_LIMIT", 3)
    for i in range(5):
        monkeypatch.setattr(preferences.time, "time", lambda v=float(i + 1): v)
        preferences.save_web_panel(
            f"sess_{i}",
            {"open": bool(i % 2), "layout": {"root": None, "panes": []}},
        )

    loaded = preferences.load_web_panels()
    assert set(loaded.keys()) == {"sess_2", "sess_3", "sess_4"}
    assert loaded["sess_4"]["updatedAt"] == 5.0


async def test_panels_save_and_hello(site: Site) -> None:
    """panels.save 校验参数并落盘，新连接 hello 携带已保存布局。"""
    async with site.browser() as browser:
        layout = {"root": {"type": "pane", "id": "p1"}, "panes": [{"id": "p1", "kind": "files"}]}
        assert (await browser.call("panels.save", session="s1", open=True, layout=layout)) == {
            "ok": True
        }

        assert "error" in await browser.reply("panels.save", session="", open=True, layout=layout)
        assert "error" in await browser.reply(
            "panels.save", session="s1", open="yes", layout=layout
        )
        assert "error" in await browser.reply("panels.save", session="s1", open=True, layout={})

    async with site.browser() as browser:
        hello = await browser.call("hello")
        assert hello["sessionPanels"]["s1"]["open"] is True
        assert hello["sessionPanels"]["s1"]["layout"] == layout


# ---- 4. 子代理实时富状态 -------------------------------------------------------------


async def test_enriched_subagent_rows(site: Site) -> None:
    """_subagent_rows 保留旧字段并补充角色、活动分类、工具统计、流式摘录与蜂群标记。"""
    async with site.browser() as browser:
        session_id = (await browser.call("session.open", session=""))["meta"]["id"]
    view = site.hub.views[session_id]

    child_run = Session(id="child_run", cwd=str(site.root), created_at="2026-01-01T00:00:00Z")
    child_run.messages.extend(
        [
            {"role": "user", "content": "查一下代码"},
            {
                "role": "assistant",
                "content": "我先搜一下",
                "tool_calls": [
                    {
                        "id": "t1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                    },
                    {
                        "id": "t2",
                        "type": "function",
                        "function": {"name": "edit_file", "arguments": '{"path": "b.py"}'},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "t1", "content": "ok"},
            {"role": "tool", "tool_call_id": "t2", "content": "错误：拒绝写入"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "t3",
                        "type": "function",
                        "function": {
                            "name": "run_command",
                            "arguments": '{"command": "uv run pytest tests/test_web.py"}',
                        },
                    }
                ],
            },
        ]
    )
    view.session.subagent_sessions["child_run"] = child_run
    view.session.subagents["child_run"] = {
        "status": "running",
        "label": "coder-1",
        "role": "coder",
        "description": "蜂群成员 @coder",
        "model": "test-model",
        "reasoning_effort": "high",
        "worktree_id": "wt-1",
        "worktree_state": "active",
        "task_id": "task-9",
        "phase": StatusPhase.TOOL_RUNNING,
        "detail": "run_command uv run pytest",
        "stream": (len(child_run.messages), "正在跑测试   输出\n第二行"),
        "usage": {"total_tokens": 420},
        "ts": "2026-01-01T00:00:00Z",
    }

    view.session.subagents["child_done"] = {
        "status": "completed",
        "label": "reader-1",
        "description": "阅读文档",
        "usage": {"total_tokens": 100},
        "duration": 3.45,
        "summary": "已完成文档梳理",
    }

    rows = site.hub._subagent_rows(view)
    by_id = {r["id"]: r for r in rows}

    run_row = by_id["child_run"]
    for key in (
        "id",
        "status",
        "state",
        "label",
        "description",
        "model",
        "effort",
        "worktree_id",
        "worktree_state",
        "task_id",
        "elapsed",
        "tokens",
        "error",
    ):
        assert key in run_row
    assert run_row["role"] == "coder"
    assert run_row["phase"] == "tool_running"
    assert run_row["phaseKind"] == "verifying"
    assert run_row["detail"] == "run_command uv run pytest"
    assert run_row["isSwarm"] is True
    assert run_row["turnCount"] == 2
    assert run_row["toolCount"] == 3
    assert [t["status"] for t in run_row["recentTools"]] == ["success", "error", "running"]
    assert run_row["recentTools"][0]["args"] == "a.py"
    assert run_row["lastOutput"] == "正在跑测试 输出 第二行"
    assert isinstance(run_row["startedAt"], float)

    done_row = by_id["child_done"]
    assert done_row["phaseKind"] == "done"
    assert done_row["duration"] == 3.5
    assert done_row["isSwarm"] is False
    assert done_row["lastOutput"] == "已完成文档梳理"
    assert done_row["elapsed"] is None

    # 连续两次计算已完成子代理行必须完全一致，避免轮询抖动
    rows_again = site.hub._subagent_rows(view)
    assert rows_again == rows
    assert run_row["parentId"] == session_id
    assert run_row["depth"] == 1
    assert done_row["parentId"] == session_id
    assert done_row["depth"] == 1


# ---- 5. v0.5.0：主/子 Agent 树摘要、/api/file SVG/图片内联与前端契约单测 ----------------


async def test_live_payload_subagent_tree_and_watch_signature(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """live_payload() 暴露运行中子代理树字段；_watch_subagents() 忽略纯计时抖动。"""
    import time

    async with site.browser() as browser:
        session_id = (await browser.call("session.open", session=""))["meta"]["id"]
        view = site.hub.views[session_id]

        child_1 = Session(
            id="child_1",
            cwd=str(site.root),
            created_at="2026-01-01T00:00:00Z",
            parent_id=session_id,
            depth=1,
            label="lead-1",
        )
        child_2 = Session(
            id="child_2",
            cwd=str(site.root),
            created_at="2026-01-01T00:00:01Z",
            parent_id="child_1",
            depth=2,
            label="worker-2",
        )
        view.session.subagent_sessions["child_1"] = child_1
        view.session.subagent_sessions["child_2"] = child_2
        now_mono = time.monotonic()
        view.session.subagents["child_1"] = {
            "status": "running",
            "label": "lead-1",
            "description": "拆分模块任务",
            "model": "codex/gpt-6.3-astra",
            "role": "lead",
            "phase": StatusPhase.THINKING,
            "detail": "规划步骤",
            "started_mono": now_mono - 5.2,
        }
        view.session.subagents["child_2"] = {
            "status": "running",
            "label": "worker-2",
            "description": "搜索引用",
            "model": "codex/gpt-6.3-mini",
            "role": "explorer",
            "phase": StatusPhase.TOOL_RUNNING,
            "detail": "grep foo src/",
            "started_mono": now_mono - 2.1,
        }
        view.session.subagents["child_done"] = {
            "status": "completed",
            "label": "done-0",
            "description": "已完成任务",
        }

        live = view.live_payload()
        assert live["runningSubagents"] == 2
        # 与 _subagent_rows 倒序一致（后创建的在前）
        assert [item["id"] for item in live["subagents"]] == ["child_2", "child_1"]
        c2, c1 = live["subagents"]
        assert c2["parentId"] == "child_1"
        assert c2["depth"] == 2
        assert c2["phaseKind"] == "searching"
        assert c2["model"] == "codex/gpt-6.3-mini"
        assert c2["role"] == "explorer"
        assert c2["status"] == "running"
        assert isinstance(c2["elapsed"], float) and c2["elapsed"] >= 2.0
        assert c1["parentId"] == session_id
        assert c1["depth"] == 1
        assert c1["phaseKind"] == "thinking"

        # 确认 _subagent_rows 也返回一致的 parentId 与 depth
        sub_rows = {row["id"]: row for row in site.hub._subagent_rows(view)}
        assert sub_rows["child_2"]["parentId"] == "child_1"
        assert sub_rows["child_2"]["depth"] == 2
        assert sub_rows["child_1"]["parentId"] == session_id
        assert sub_rows["child_1"]["depth"] == 1

        # 加速轮询间隔，验证空闲主会话 + 运行中子代理也会触发 taskStatus 推送
        monkeypatch.setattr(hub_module, "_SUBAGENT_POLL_SECONDS", 0.02)
        watcher = asyncio.create_task(site.hub._watch_subagents())
        try:
            evt1 = await browser.until(lambda e: e["type"] == "taskStatus")
            assert session_id in evt1["tasks"]
            assert [s["id"] for s in evt1["tasks"][session_id]["subagents"]] == [
                "child_2",
                "child_1",
            ]

            # 仅改动 started_mono（模拟时间流逝）不得再次广播 taskStatus
            browser.events.clear()
            view.session.subagents["child_2"]["started_mono"] -= 30.0
            await asyncio.sleep(0.12)
            assert not [e for e in browser.events if e["type"] == "taskStatus"]

            # 改动子代理 detail 必须立即触发新一轮 taskStatus 推送
            view.session.subagents["child_2"]["detail"] = "read_file a.py"
            evt2 = await browser.until(lambda e: e["type"] == "taskStatus")
            assert evt2["tasks"][session_id]["subagents"][0]["detail"] == "read_file a.py"
            assert evt2["tasks"][session_id]["subagents"][0]["phaseKind"] == "reading"
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher


async def test_live_payload_separates_status_label_and_detail(site: Site) -> None:
    """live_payload() 顶部 label 仅保留纯状态，detail 单独放内容字段，避免上下重复。"""
    async with site.browser() as browser:
        session_id = (await browser.call("session.open", session=""))["meta"]["id"]
        view = site.hub.views[session_id]
        dummy_task = asyncio.create_task(asyncio.sleep(10))
        view.task = dummy_task
        try:
            view.renderer.start_status()

            view.renderer.activity(StatusActivity.THINKING, "- Maybe add a summary generation")
            live = view.live_payload()
            assert live["phaseKind"] == "thinking"
            assert live["label"] == "思考中"
            assert live["detail"] == "- Maybe add a summary generation"

            view.renderer.activity(StatusActivity.EXECUTING, "mcp__openviking__search")
            live = view.live_payload()
            assert live["phaseKind"] == "executing"
            assert live["label"] == "执行中"
            assert live["detail"] == "mcp__openviking__search"

            view.renderer.activity(StatusActivity.READING, "src/xsgent/web/hub.py")
            live = view.live_payload()
            assert live["phaseKind"] == "reading"
            assert live["label"] == "读取中"
            assert live["detail"] == "src/xsgent/web/hub.py"

            view.renderer.status(StatusPhase.EVALUATING, "")
            live = view.live_payload()
            assert live["phaseKind"] == "verifying"
            assert live["label"] == "评估目标"
            assert live["detail"] == ""

            pending = PendingApproval(
                request=ApprovalRequest(
                    request_id="apr_1",
                    session_id=session_id,
                    tool_name="write_file",
                    reason="写入文件",
                ),
                payload={"tool": "write_file"},
                future=asyncio.get_running_loop().create_future(),
            )
            view.approvals.append(pending)
            try:
                live = view.live_payload()
                assert live["state"] == "approval"
                assert live["phaseKind"] == "awaiting_approval"
                assert live["label"] == "待审批"
                assert live["detail"] == "write_file"
            finally:
                view.approvals.clear()
        finally:
            view.task = None
            dummy_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dummy_task


async def test_pinned_sessions_preferences_and_hub_rpc(site: Site) -> None:
    """置顶任务：新置顶追加到末尾、支持排序并保留不可见槽位、hello 返回并广播变更。"""
    async with site.browser() as browser:
        s1 = (await browser.call("session.new", cwd=str(site.root)))["meta"]["id"]
        s2 = (await browser.call("session.new", cwd=str(site.root)))["meta"]["id"]
        s3 = (await browser.call("session.new", cwd=str(site.root)))["meta"]["id"]

        hello0 = await browser.call("hello")
        assert hello0["pinnedSessions"] == []

        # 新置顶项依次放到末尾
        res1 = await browser.call("session.pin", session=s1, pinned=True)
        assert res1 == [s1]
        evt1 = await browser.until(lambda e: e["type"] == "pinnedSessions")
        assert evt1["pinned"] == [s1]

        res2 = await browser.call("session.pin", session=s2, pinned=True)
        assert res2 == [s1, s2]
        res3 = await browser.call("session.pin", session=s3, pinned=True)
        assert res3 == [s1, s2, s3]

        # 重复置顶不改变原有顺序
        assert await browser.call("session.pin", session=s1, pinned=True) == [s1, s2, s3]

        # hello 持久化返回
        assert (await browser.call("hello"))["pinnedSessions"] == [s1, s2, s3]

        # 拖动排序：支持仅对当前可见子集（例如归档/搜索隐藏了 s2）重排并保留原槽位
        browser.events.clear()
        reordered = await browser.call("sessions.reorder_pinned", order=[s3, s1])
        assert reordered == [s3, s2, s1]
        evt_reorder = await browser.until(lambda e: e["type"] == "pinnedSessions")
        assert evt_reorder["pinned"] == [s3, s2, s1]

        # 取消置顶
        unpinned = await browser.call("session.pin", session=s2, pinned=False)
        assert unpinned == [s3, s1]

        # 已归档会话不能新增置顶，且空参数报错
        await browser.call("session.archive", session=s2, archived=True)
        err_arch = await browser.reply("session.pin", session=s2, pinned=True)
        assert "error" in err_arch
        assert "归档" in err_arch["error"]


async def test_sessions_list_last_run_ignores_open_and_rename(site: Site) -> None:
    """sessions.list 返回 lastRun：切会话/重命名不改变 lastRun，空白会话为 None。"""
    from datetime import datetime

    async with site.browser() as browser:
        s_old = (await browser.call("session.new", cwd=str(site.root)))["meta"]["id"]
        s_new = (await browser.call("session.new", cwd=str(site.root)))["meta"]["id"]
        s_blank = (await browser.call("session.new", cwd=str(site.root)))["meta"]["id"]

        t_old = "2026-06-01T10:00:00+00:00"
        t_new = "2026-06-01T10:10:00+00:00"
        site.hub.store.append_event(
            s_old,
            {"type": "message", "message": {"role": "user", "content": "old"}, "at": t_old},
        )
        site.hub.store.append_event(
            s_new,
            {"type": "message", "message": {"role": "user", "content": "new"}, "at": t_new},
        )

        # 重命名并多次点击切换打开 s_old 与 s_new，不应改变 lastRun 顺序
        await browser.call("session.rename", session=s_old, title="改名后的旧任务")
        await browser.call("session.open", session=s_old)
        await browser.call("session.open", session=s_new)
        await browser.call("session.open", session=s_old)

        rows = {row["id"]: row for row in await browser.call("sessions.list")}
        assert rows[s_old]["lastRun"] == pytest.approx(datetime.fromisoformat(t_old).timestamp())
        assert rows[s_new]["lastRun"] == pytest.approx(datetime.fromisoformat(t_new).timestamp())
        assert rows[s_new]["lastRun"] > rows[s_old]["lastRun"]
        assert rows[s_blank]["lastRun"] is None

        # 打开原本未读的会话：首次返回 wasUnread=True，再次打开不再携带
        view_new = await site.hub._open(s_new)
        view_new.unread = True
        opened_unread = await browser.call("session.open", session=s_new)
        assert opened_unread.get("wasUnread") is True
        opened_again = await browser.call("session.open", session=s_new)
        assert "wasUnread" not in opened_again

        # 被租约拒绝的 SessionBusyError 不应污染空白会话的 lastRun
        busy_session = site.hub.store.load(s_blank)
        lease = site.hub.store.acquire_lease(busy_session)
        try:
            view_blank = await site.hub._open(s_blank)
            await site.hub._execute_turn(view_blank, "被锁拒绝的消息")
        finally:
            lease.release()
        rows_after_busy = {row["id"]: row for row in await browser.call("sessions.list")}
        assert rows_after_busy[s_blank]["lastRun"] is None


async def test_api_file_inline_image_and_svg_csp(site: Site) -> None:
    """/api/file 内联返回工作区 PNG 与含 <use xlink:href> 的 SVG，并带安全 sandbox CSP。"""
    assets = site.root / "assets"
    assets.mkdir()
    png_data = _png_bytes(4, 3)
    (assets / "demo.png").write_bytes(png_data)
    svg_text = (
        '<svg xmlns="http://www.w3.org/2000/svg" '
        'xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 24 24">'
        '<defs><circle id="dot" cx="12" cy="12" r="8"/></defs>'
        '<use xlink:href="#dot" fill="#6ea8ff"/></svg>'
    )
    (assets / "icon.svg").write_text(svg_text, encoding="utf-8")

    async with site.browser() as browser:
        session_id = (await browser.call("session.open", session=""))["meta"]["id"]

    # PNG 内联响应
    qs_png = urlencode({"session": session_id, "path": "assets/demo.png"})
    status, headers, body = await site.http("GET", f"/api/file?{qs_png}")
    assert status == 200
    assert body == png_data
    assert headers["content-type"] == "image/png"
    assert headers["content-disposition"].startswith("inline;")

    # SVG 内联响应 + sandbox CSP（允许同文档 <use xlink:href="#id"/>）
    qs_svg = urlencode({"session": session_id, "path": "assets/icon.svg"})
    status, headers, body = await site.http("GET", f"/api/file?{qs_svg}")
    assert status == 200
    assert b'xlink:href="#dot"' in body
    assert headers["content-type"] == "image/svg+xml"
    assert headers["content-disposition"].startswith("inline;")
    csp = headers["content-security-policy"]
    assert "sandbox" in csp
    assert "default-src 'none'" in csp
    assert "img-src data:" in csp
    assert "style-src 'unsafe-inline'" in csp
    assert "frame-ancestors 'self'" in csp


def test_frontend_js_parsers_markdown_and_css_contracts() -> None:
    """用 Node 验证 parseSubagentNotice、normalizeLocalImageSrc、localLinkCandidate 与 CSS。"""
    import shutil
    import subprocess

    repo_root = Path(__file__).resolve().parent.parent
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("未安装 node")

    script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";
import path from "node:path";

// 为纯函数测试提供最小浏览器全局桩
globalThis.document = {
  addEventListener() {},
  createElement(tag) {
    return {
      tagName: tag.toUpperCase(),
      className: "",
      dataset: {},
      style: {},
      hidden: false,
      draggable: false,
      innerHTML: "",
      textContent: "",
      children: [],
      attributes: new Map(),
      classList: {
        _set: new Set(),
        add(...xs) { xs.forEach((x) => this._set.add(x)); },
        remove(...xs) { xs.forEach((x) => this._set.delete(x)); },
        toggle(x, force) {
          if (force === undefined) {
            if (this._set.has(x)) { this._set.delete(x); return false; }
            this._set.add(x);
            return true;
          }
          if (force) this._set.add(x); else this._set.delete(x);
          return Boolean(force);
        },
        contains(x) { return this._set.has(x); },
      },
      setAttribute(k, v) { this.attributes.set(k, String(v)); },
      getAttribute(k) { return this.attributes.get(k) ?? null; },
      removeAttribute(k) { this.attributes.delete(k); },
      append(...nodes) { this.children.push(...nodes); },
      replaceChildren(...nodes) { this.children = [...nodes]; },
      after(...nodes) { this._after = nodes; },
      closest() { return null; },
      contains() { return false; },
      matches() { return false; },
      showPopover() { this._popoverOpen = true; },
      hidePopover() { this._popoverOpen = false; },
      focus() {},
      remove() {},
      getBoundingClientRect() { return { left: 20, top: 20, bottom: 50, right: 80 }; },
      offsetWidth: 160,
      offsetHeight: 80,
      querySelector() { return null; },
      querySelectorAll() { return []; },
      addEventListener() {},
    };
  },
  body: { children: [], append(...nodes) { this.children.push(...nodes); } },
  createElementNS(_ns, tag) {
    return this.createElement(tag);
  },
  querySelector() { return null; },
  querySelectorAll() { return []; },
};
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.innerWidth = 1280;
globalThis.innerHeight = 800;
globalThis.localStorage = { getItem() { return null; }, setItem() {}, removeItem() {} };
globalThis.location = { protocol: "http:", host: "127.0.0.1:8000" };

const jsDir = path.resolve("src/xsgent/web/static/js");
const util = await import(pathToFileURL(path.join(jsDir, "util.js")).href);
const viewer = await import(pathToFileURL(path.join(jsDir, "viewer.js")).href);
const chat = await import(pathToFileURL(path.join(jsDir, "chat.js")).href);
const inspector = await import(pathToFileURL(path.join(jsDir, "inspector.js")).href);
const subagents = await import(pathToFileURL(path.join(jsDir, "subagents.js")).href);
const panels = await import(pathToFileURL(path.join(jsDir, "panels.js")).href);
const avatars = await import(pathToFileURL(path.join(jsDir, "avatars.js")).href);

// 0. 平台路径辅助：Windows 反斜杠与 POSIX 斜杠都按所在平台处理
assert.equal(util.pathSeparatorOf("E:\\project\\xStreamGent"), "\\");
assert.equal(util.pathSeparatorOf("\\\\server\\share\\proj"), "\\");
assert.equal(util.pathSeparatorOf("/home/me/proj"), "/");
assert.equal(util.pathBaseName("E:\\project\\xStreamGent\\"), "xStreamGent");
assert.equal(util.pathBaseName("/home/me/proj"), "proj");
assert.equal(util.pathBaseName("/"), "");

// 0b. 通用设定示例标题判重：按整行匹配，兼容 CRLF 与行尾空白
assert.equal(avatars.hasPersonaHeading("## 基础资料\n- 称呼：小明", "## 基础资料"), true);
assert.equal(avatars.hasPersonaHeading("说明\r\n## 基础资料   \r\n内容", "## 基础资料"), true);
assert.equal(avatars.hasPersonaHeading("## 基础资料补充\n内容", "## 基础资料"), false);
assert.equal(avatars.hasPersonaHeading("正文提到 ## 基础资料 不算已添加", "## 基础资料"), false);
assert.equal(avatars.hasPersonaHeading("", "## 基础资料"), false);

// 0c. openMenu 在模态 dialog 内挂载到该 dialog（避免受 body inert 影响），普通位置挂到 body
{
  const modalHost = { children: [], append(...nodes) { this.children.push(...nodes); } };
  const inModalAnchor = globalThis.document.createElement("button");
  inModalAnchor.closest = (sel) => (sel === "dialog[open]" ? modalHost : null);
  util.openMenu(inModalAnchor, [{ label: "gpt-5", onclick() {} }]);
  assert.equal(modalHost.children.length, 1);
  assert.equal(globalThis.document.body.children.length, 0);

  const plainAnchor = globalThis.document.createElement("button");
  util.openMenu(plainAnchor, [{ label: "普通项", onclick() {} }]);
  assert.equal(globalThis.document.body.children.length, 1);
}

// 1. parseSubagentNotice
const started = chat.parseSubagentNotice(
  "子代理 explorer-1 开始：查找鉴权入口（模型：codex/gpt-6.3-astra · 思考：low）",
);
assert.deepEqual(started, {
  label: "explorer-1",
  verb: "开始",
  kind: "started",
  badge: "派出",
  mark: "",
  description: "查找鉴权入口",
  meta: "codex/gpt-6.3-astra · low",
});
const ascii = chat.parseSubagentNotice("子代理 worker-2 失败: 超出限制(模型:gpt-5)");
assert.equal(ascii.kind, "failed");
assert.equal(ascii.badge, "失败");
assert.equal(ascii.mark, "✕");
assert.equal(ascii.description, "超出限制");
assert.equal(ascii.meta, "gpt-5");
assert.equal(chat.parseSubagentNotice("子代理 a 完成：done").kind, "completed");
assert.equal(chat.parseSubagentNotice("子代理 a 超时：slow").kind, "timeout");
assert.equal(chat.parseSubagentNotice("子代理 a 已取消：").kind, "cancelled");
assert.equal(chat.parseSubagentNotice("子代理 a 开始：第一行\n第二行"), null);
assert.equal(chat.parseSubagentNotice("已切换到只读模式"), null);

// 2. normalizeLocalImageSrc & localLinkCandidate
const skipUrls = [
  "", "data:image/png;base64,AA", "blob:http://x/1",
  "https://a.com/x.png", "http://a.com/x.png", "//cdn/x.png",
  "/api/file?path=a.png", "/static/cat.svg", "#top",
  "javascript:alert(1)", "mailto:a@b.com",
];
for (const skip of skipUrls) {
  assert.equal(util.normalizeLocalImageSrc(skip), null, `should skip: ${skip}`);
  assert.equal(util.localLinkCandidate(skip), null, `link should skip: ${skip}`);
}
assert.equal(util.normalizeLocalImageSrc("./assets/a.png?v=1#hash"), "assets/a.png");
assert.equal(util.normalizeLocalImageSrc("../img/fig%201.svg", "docs/guide"), "docs/img/fig 1.svg");
assert.equal(util.normalizeLocalImageSrc("file:///tmp/work/out.png"), "/tmp/work/out.png");
assert.equal(util.localLinkCandidate("file:///tmp/my%20file%20(1).py#L12"), "/tmp/my file (1).py");
assert.equal(util.localLinkCandidate("bad\npath.py"), null);

// 3. markdown() 渲染本地图片与链接
const htmlLocal = util.markdown("![图](./img/a.png)");
assert.ok(htmlLocal.includes('data-local-src="./img/a.png"'), htmlLocal);
assert.ok(htmlLocal.includes('class="md-local-img"'), htmlLocal);
assert.ok(htmlLocal.includes('loading="lazy"'), htmlLocal);
assert.ok(!/\ssrc=/.test(htmlLocal), htmlLocal);

const htmlFileImg = util.markdown("![本地](file:///tmp/a.png)");
assert.ok(htmlFileImg.includes('data-local-src="file:///tmp/a.png"'), htmlFileImg);
assert.ok(!/\ssrc=/.test(htmlFileImg), htmlFileImg);

const htmlRemote = util.markdown("![外链](https://example.com/a.png)");
assert.ok(htmlRemote.includes('src="https://example.com/a.png"'), htmlRemote);
assert.ok(htmlRemote.includes('loading="lazy"'), htmlRemote);

const htmlLocalLink = util.markdown("[源码](../src/app.py)");
assert.ok(htmlLocalLink.includes('href="../src/app.py"'), htmlLocalLink);
assert.ok(!htmlLocalLink.includes('target="_blank"'), htmlLocalLink);

const htmlExtLink = util.markdown("[官网](https://example.com)");
assert.ok(htmlExtLink.includes('target="_blank"'), htmlExtLink);

const htmlJsLink = util.markdown("[危险](javascript:alert(1))");
assert.ok(!htmlJsLink.includes("<a "), htmlJsLink);

// 4. markFileRef：普通代码文件也具备查看（data-preview + eye）与下载按钮
const linkEl = globalThis.document.createElement("a");
linkEl.setAttribute("href", "src/app.py");
linkEl.setAttribute("target", "_blank");
linkEl.setAttribute("rel", "noopener noreferrer");
viewer.markFileRef(linkEl, { path: "src/app.py", folder: false, size: 120 });
assert.equal(linkEl.dataset.preview, "src/app.py");
assert.equal(linkEl.getAttribute("target"), null);
assert.equal(linkEl.getAttribute("rel"), null);
assert.equal(linkEl._after.length, 2);
assert.equal(linkEl._after[0].className, "ref-preview");
assert.equal(linkEl._after[1].className, "ref-download");

const dirEl = globalThis.document.createElement("a");
viewer.markFileRef(dirEl, { path: "src", folder: true, size: 0 });
assert.equal(dirEl.dataset.download, "src");
assert.equal(dirEl.dataset.preview, undefined);
assert.equal(dirEl._after.length, 1);
assert.equal(dirEl._after[0].className, "ref-download");

// 5. bindLocalMarkdownImages & bindLocalMarkdownLinks（基于 baseDir 解析）
const imgNode = globalThis.document.createElement("img");
imgNode.setAttribute("data-local-src", "../assets/plot.svg");
const imgRoot = {
  isConnected: true,
  querySelectorAll(sel) { return sel.includes("img[data-local-src]") ? [imgNode] : []; },
};
viewer.bindLocalMarkdownImages(imgRoot, "sess-1", { baseDir: "docs/guide" });
assert.equal(imgNode.dataset.resolvedSession, "sess-1");
assert.equal(imgNode.dataset.resolvedPath, "docs/assets/plot.svg");
assert.equal(imgNode.src, "/api/file?session=sess-1&path=docs%2Fassets%2Fplot.svg");

const mdLink = globalThis.document.createElement("a");
mdLink.setAttribute("href", "../src/main.py#L12");
mdLink.closest = () => null;
const linkRoot = {
  isConnected: true,
  querySelectorAll(sel) { return sel === "a[href]" ? [mdLink] : []; },
};
let queriedPaths = null;
await viewer.bindLocalMarkdownLinks(linkRoot, "sess-1", {
  baseDir: "docs/guide",
  locate: async (_sid, paths) => {
    queriedPaths = paths;
    return { "docs/src/main.py": { path: "docs/src/main.py", folder: false, size: 42 } };
  },
});
assert.deepEqual(queriedPaths, ["docs/src/main.py"]);
assert.equal(mdLink.dataset.preview, "docs/src/main.py");
assert.equal(mdLink._after.length, 2);

// 6. inspector & subagents 状态胶囊与 detail 内容去重
assert.equal(
  inspector.resolveTaskPhaseLabel(
    {
      state: "running",
      phaseKind: "thinking",
      label: "思考中 · 💭 - Maybe add...",
      detail: "- Maybe add...",
    },
    { isRunning: true },
  ),
  "思考中",
);
assert.equal(
  inspector.resolveTaskPhaseLabel(
    {
      state: "running",
      phaseKind: "executing",
      label: "执行中 mcp__openviking__search",
      detail: "mcp__openviking__search",
    },
    { isRunning: true },
  ),
  "执行中",
);
assert.equal(
  inspector.resolveTaskPhaseLabel(
    { state: "running", phaseKind: "verifying", label: "评估目标", detail: "" },
    { isRunning: true },
  ),
  "评估目标",
);
assert.equal(
  inspector.resolveTaskPhaseLabel(
    { state: "idle", phaseKind: "idle", label: "空闲", detail: "" },
    { hasChildren: true, isRunning: false, isUnread: false },
  ),
  "子代理运行中",
);
assert.equal(
  inspector.resolveTaskPhaseLabel({ state: "staged", phaseKind: "idle", label: "暂存 2" }),
  "暂存 2",
);
assert.equal(
  inspector.resolveChildPhaseLabel({
    phaseKind: "searching",
    state: "调用工具 grep foo src/",
    detail: "grep foo src/",
  }),
  "检索中",
);
assert.equal(
  inspector.resolveChildPhaseLabel({
    phaseKind: "thinking",
    state: "思考中 · 💭 规划步骤",
    detail: "规划步骤",
  }),
  "思考中",
);
assert.equal(
  subagents.phaseTextOf({
    status: "running",
    phaseKind: "verifying",
    state: "调用工具 run_command uv run pytest",
    detail: "run_command uv run pytest",
  }),
  "校验中",
);
assert.equal(
  subagents.phaseTextOf({
    status: "completed",
    phaseKind: "done",
    state: "已完成",
  }),
  "已完成",
);

// 7. panels 置顶区块顺序与纯函数（新增放最后、拖动排序、保留隐藏槽位）
const sectionClasses = panels.sessionsPanel.children.map((node) => node.className);
const schedIdx = sectionClasses.findIndex((c) => c.includes("side-schedule"));
const pinnedIdx = sectionClasses.findIndex((c) => c.includes("side-pinned"));
const projIdx = sectionClasses.findIndex((c) => c.includes("side-projects"));
assert.ok(
  schedIdx >= 0 && pinnedIdx === schedIdx + 1 && projIdx === pinnedIdx + 1,
  sectionClasses.join(","),
);

assert.deepEqual(panels.applyPinnedChange(["s1", "s2"], "s3", true), ["s1", "s2", "s3"]);
assert.deepEqual(panels.applyPinnedChange(["s1", "s2"], "s1", true), ["s1", "s2"]);
assert.deepEqual(panels.applyPinnedChange(["s1", "s2", "s3"], "s2", false), ["s1", "s3"]);

assert.deepEqual(panels.reorderIds(["s1", "s2", "s3"], "s1", "s3", true), ["s2", "s3", "s1"]);
assert.deepEqual(panels.reorderIds(["s1", "s2", "s3"], "s3", "s1", false), ["s3", "s1", "s2"]);
assert.equal(panels.reorderIds(["s1", "s2"], "s1", "s1", false), null);
assert.deepEqual(panels.mergeOrderedIds(["s1", "s2", "s3"], ["s3", "s1"]), ["s3", "s2", "s1"]);

// 8. inspector 右侧「最近任务」纯按最近运行排序（排除运行中/待查看、点击不重排）与 3/20/折叠逻辑
assert.equal(inspector.RECENT_TASKS_DEFAULT_LIMIT, 3);
assert.equal(inspector.RECENT_TASKS_EXPANDED_LIMIT, 20);
const recentRows = [
  { id: "s_old_renamed", updated: 9999, lastRun: 100, archived: false },
  { id: "s_latest", updated: 500, lastRun: 300, archived: false },
  { id: "s_mid", updated: 400, lastRun: 200, archived: false },
  { id: "s_blank", updated: 10000, lastRun: null, archived: false },
  { id: "s_zero", updated: 99999, lastRun: 0, archived: false },
  { id: "s_running", updated: 900, lastRun: 900, archived: false },
  { id: "s_unread", updated: 800, lastRun: 800, archived: false },
  { id: "s_archived", updated: 8888, lastRun: 999, archived: true },
];
const sortedAll = inspector.sortRecentTasks(recentRows);
assert.deepEqual(
  sortedAll.map((r) => r.id),
  ["s_running", "s_unread", "s_latest", "s_mid", "s_old_renamed"],
);
// 运行中或刚跑完未查看（activeIds）不进入最近任务，避免双框重复闪烁
const sortedExclActive = inspector.sortRecentTasks(recentRows, {
  excludeIds: new Set(["s_running", "s_unread"]),
});
assert.deepEqual(
  sortedExclActive.map((r) => r.id),
  ["s_latest", "s_mid", "s_old_renamed"],
);

// 9. reconcileAwaitingLeave：含 pendingOpenIds（飞行期防提前释放）与 openIds（分屏保护）
let awaiting = new Set();
// 后台任务 s_bg 运行中（当前在 s_a）
awaiting = inspector.reconcileAwaitingLeave(awaiting, {
  activeIds: new Set(["s_bg"]),
  currentId: "s_a",
});
assert.deepEqual([...awaiting], ["s_bg"]);
// 点击 s_bg 期间 sessions.list 先清掉 unread 但 currentId 仍为 s_a，pendingOpenIds 锁住不释放
awaiting = inspector.reconcileAwaitingLeave(awaiting, {
  activeIds: new Set(),
  currentId: "s_a",
  pendingOpenIds: new Set(["s_bg"]),
});
assert.deepEqual([...awaiting], ["s_bg"]);
// 打开完成进入 s_bg（currentId === s_bg）：仍暂不入最近任务
awaiting = inspector.reconcileAwaitingLeave(awaiting, {
  activeIds: new Set(),
  currentId: "s_bg",
});
assert.deepEqual([...awaiting], ["s_bg"]);
// 中间分屏聚焦切到 s_a，但另一分屏仍打开着 s_bg（openIds 含 s_bg）：仍不入最近任务
awaiting = inspector.reconcileAwaitingLeave(awaiting, {
  activeIds: new Set(),
  currentId: "s_a",
  openIds: new Set(["s_a", "s_bg"]),
});
assert.deepEqual([...awaiting], ["s_bg"]);
// 全部面板均已切离 s_bg：移出 awaiting，按运行时间排入最近任务
awaiting = inspector.reconcileAwaitingLeave(awaiting, {
  activeIds: new Set(),
  currentId: "s_a",
  openIds: new Set(["s_a"]),
});
assert.deepEqual([...awaiting], []);
// 之后再从最近任务里点回 s_bg（并未重新运行）：不重新进 awaiting，不剔除不重排
awaiting = inspector.reconcileAwaitingLeave(awaiting, {
  activeIds: new Set(),
  currentId: "s_bg",
  openIds: new Set(["s_bg"]),
});
assert.deepEqual([...awaiting], []);

// 10. Inspector 实例级生命周期（P1-1 飞行期、P1-2 meta.running、P2-4b 外部会话）
const apiMod = await import(pathToFileURL(path.join(jsDir, "api.js")).href);
let mockSessions = [
  { id: "s1", title: "任务1", place: "/p", workspace: "/p", updated: 300, lastRun: 300 },
  {
    id: "s2",
    title: "任务2",
    place: "/p",
    workspace: "/p",
    updated: 400,
    lastRun: 400,
    live: { state: "done", unread: true, phaseKind: "done", label: "已完成", subagents: [] },
  },
];
let mockOpenIds = new Set(["s1"]);
apiMod.state.meta = { id: "s1", running: false, root: "/p", place: "/p" };
const inspHost = globalThis.document.createElement("div");
const insp = new inspector.Inspector(inspHost, {
  types: {},
  getSessions: () => mockSessions,
  getOpenSessions: () => mockOpenIds,
  getSubagents: () => [],
  onOpenFile() {},
  onOpenSession() {},
  onOpenSubagent() {},
  onNewSession() {},
  onCollapse() {},
  onToggleMaximize() {},
});
insp.syncSessionsLive(mockSessions);
assert.equal(insp.awaitingLeaveIds.has("s2"), true);
// P1-1：点击未读 s2 飞行期间，taskStatus 与 sessions.list 先清掉 unread，不得提前释放 s2
insp.setPendingOpens(["s2"]);
insp.updateTaskStatus({});
assert.equal(insp.awaitingLeaveIds.has("s2"), true);
assert.equal(insp.taskLive.get("s2")?.live?.unread, false);
mockSessions = [
  mockSessions[0],
  { id: "s2", title: "任务2", place: "/p", workspace: "/p", updated: 400, lastRun: 400 },
];
insp.syncSessionsLive(mockSessions);
assert.equal(insp.awaitingLeaveIds.has("s2"), true);
// 打开 s2 完成、清除 pendingOpens，仍在 s2 时继续保留；切回 s1 后释放
mockOpenIds = new Set(["s2"]);
apiMod.state.meta = { id: "s2", running: false, root: "/p", place: "/p" };
insp.switchSession("s2");
insp.setPendingOpens([]);
assert.equal(insp.awaitingLeaveIds.has("s2"), true);
mockOpenIds = new Set(["s1"]);
apiMod.state.meta = { id: "s1", running: false, root: "/p", place: "/p" };
insp.switchSession("s1");
assert.equal(insp.awaitingLeaveIds.has("s2"), false);
// P1-2：当前会话 s1 启动回合，state.meta.running=true 先于 sessions.list 即刻入 awaiting
apiMod.state.meta = { id: "s1", running: true, root: "/p", place: "/p" };
insp.updateCounts();
assert.equal(insp.awaitingLeaveIds.has("s1"), true);
apiMod.state.meta = { id: "s1", running: false, root: "/p", place: "/p" };
insp.updateCounts();
assert.equal(insp.awaitingLeaveIds.has("s1"), true);
// P2-4b：外部/CLI 空闲会话首次出现在列表中且恰好是当前会话，不应误锁入 awaitingLeaveIds
mockOpenIds = new Set(["s_cli"]);
apiMod.state.meta = { id: "s_cli", running: false, root: "/p", place: "/p" };
insp.switchSession("s_cli");
mockSessions = [
  ...mockSessions,
  { id: "s_cli", title: "外部", place: "/p", workspace: "/p", updated: 500, lastRun: 500 },
];
insp.syncSessionsLive(mockSessions);
assert.equal(insp.awaitingLeaveIds.has("s_cli"), false);
// P2-4d：首屏刷新打开未读会话（rows 尚为空时 markAwaitingLeave 不得被空 knownIds 裁掉）
mockSessions = [];
mockOpenIds = new Set(["s_reload"]);
apiMod.state.meta = { id: "s_reload", running: false, root: "/p", place: "/p" };
insp.switchSession("s_reload");
insp.markAwaitingLeave("s_reload");
assert.equal(insp.awaitingLeaveIds.has("s_reload"), true);
mockSessions = [
  { id: "s_reload", title: "刷新未读", place: "/p", workspace: "/p", updated: 700, lastRun: 700 },
  { id: "s1", title: "任务1", place: "/p", workspace: "/p", updated: 300, lastRun: 300 },
];
insp.syncSessionsLive(mockSessions);
assert.equal(insp.awaitingLeaveIds.has("s_reload"), true);
// 新会话尚未出现在 rows 就跑完极短回合：视图仍停留在 s_new 时不得被 knownIds 裁掉
mockOpenIds = new Set(["s_new"]);
apiMod.state.meta = { id: "s_new", running: true, root: "/p", place: "/p" };
insp.switchSession("s_new");
insp.updateCounts();
assert.equal(insp.awaitingLeaveIds.has("s_new"), true);
apiMod.state.meta = { id: "s_new", running: false, root: "/p", place: "/p" };
insp.updateCounts();
assert.equal(insp.awaitingLeaveIds.has("s_new"), true);
mockSessions = [
  ...mockSessions,
  { id: "s_new", title: "新任务", place: "/p", workspace: "/p", updated: 800, lastRun: 800 },
];
insp.syncSessionsLive(mockSessions);
assert.equal(insp.awaitingLeaveIds.has("s_new"), true);
apiMod.state.meta = null;

const many = Array.from({ length: 25 }, (_, i) => ({
  id: `s${String(i + 1).padStart(2, "0")}`,
  lastRun: 1000 - i,
  updated: 1000 - i,
}));
const vDefault = inspector.selectRecentTasksView(many, {
  collapsed: false,
  expanded: false,
  searching: false,
});
assert.equal(vDefault.visible.length, 3);
assert.equal(vDefault.pool.length, 20);
assert.equal(vDefault.canExpandMore, true);
assert.equal(vDefault.isCollapsed, false);
assert.equal(vDefault.isExpanded, false);
assert.equal(vDefault.countText, "3/20");

const vExpanded = inspector.selectRecentTasksView(many, {
  collapsed: false,
  expanded: true,
  searching: false,
});
assert.equal(vExpanded.visible.length, 20);
assert.equal(vExpanded.isExpanded, true);
assert.equal(vExpanded.countText, "20/20");

const vCollapsed = inspector.selectRecentTasksView(many, {
  collapsed: true,
  expanded: true,
  searching: false,
});
assert.equal(vCollapsed.visible.length, 0);
assert.equal(vCollapsed.isCollapsed, true);
assert.equal(vCollapsed.countText, "20");

const vSearch = inspector.selectRecentTasksView(many.slice(0, 7), {
  collapsed: true,
  expanded: false,
  searching: true,
});
assert.equal(vSearch.visible.length, 7);
assert.equal(vSearch.isCollapsed, false);
assert.equal(vSearch.countText, "7");

const vFew = inspector.selectRecentTasksView(many.slice(0, 2), {
  collapsed: false,
  expanded: true,
  searching: false,
});
assert.equal(vFew.visible.length, 2);
assert.equal(vFew.canExpandMore, false);
assert.equal(vFew.isExpanded, false);
assert.equal(vFew.countText, "2/3");

// 13. 分支树纯函数：1 对多关联、分组、布局几何（主干 28px / 泳道 20px / 分叉 / 同节点回环）
{
  const treeRows = [
    { id: "child-a", worktree_id: "wt-1" },
    { id: "child-b", worktree_id: "wt-1" },
    { id: "child-c", worktree_id: "" },
    { id: "child-d", worktree_id: "wt-x" },
  ];
  const treeBranches = [
    { worktreeId: "wt-1", childId: null, inCurrentSession: true },
    { worktreeId: "wt-2", childId: "child-c", inCurrentSession: false },
    { worktreeId: "wt-3", childId: "child-d", inCurrentSession: false },
  ];
  const associated = subagents.associateBranchRows(treeRows, treeBranches);
  assert.deepEqual(associated.get("wt-1").map((row) => row.id), ["child-a", "child-b"]);
  assert.deepEqual(associated.get("wt-2").map((row) => row.id), ["child-c"]);
  assert.equal(associated.has("wt-3"), false);

  const grouped = subagents.groupTreeBranches(treeBranches, {
    associatedIds: new Set(["wt-3"]),
  });
  assert.deepEqual(grouped.current.map((branch) => branch.worktreeId), ["wt-1", "wt-3"]);
  assert.deepEqual(grouped.others.map((branch) => branch.worktreeId), ["wt-2"]);

  const treeData = {
    available: true,
    main: {
      ref: "master",
      head: "m1",
      detached: false,
      commits: [
        { sha: "m1", short: "m1", subject: "head", ts: 3, isMerge: false },
        { sha: "m0", short: "m0", subject: "base", ts: 2, isMerge: false },
      ],
    },
    branches: [
      {
        worktreeId: "wt-live",
        state: "active",
        forkPoint: "m1",
        forkInWindow: true,
        baseCommit: "base-snap",
        baseIsSynthetic: true,
        dirty: true,
        dirtyFiles: ["a.py"],
        omittedCommits: 0,
        commitsUnavailable: false,
        appliedMainHead: null,
        commits: [
          { sha: "c2", short: "c2", subject: "second", ts: 5, isMerge: false },
          { sha: "c1", short: "c1", subject: "first", ts: 4, isMerge: false },
        ],
      },
      {
        worktreeId: "wt-merged",
        state: "merged",
        forkPoint: "m1",
        forkInWindow: true,
        baseCommit: "m1",
        baseIsSynthetic: false,
        dirty: false,
        dirtyFiles: [],
        omittedCommits: 0,
        commitsUnavailable: false,
        appliedMainHead: "m1",
        commits: [{ sha: "d1", short: "d1", subject: "done", ts: 6, isMerge: false }],
      },
    ],
  };
  const layout = subagents.computeTreeLayout(treeData);
  assert.equal(layout.rowHeight, 28);
  assert.equal(layout.laneWidth, 20);
  const live = layout.lanes.find((lane) => lane.worktreeId === "wt-live");
  const merged = layout.lanes.find((lane) => lane.worktreeId === "wt-merged");
  assert.equal(live.x - layout.mainX, 20);
  assert.equal(merged.x - live.x, 20);
  assert.equal(layout.mainRows[0].y, layout.padY + (layout.topShift + 0.5) * 28);
  assert.equal(live.fork.aligned, true);
  assert.equal(live.fork.y, layout.mainRows[0].y);
  assert.ok(live.fork.path.startsWith("M "));
  const dirtyNode = live.nodes.find((node) => node.type === "dirty");
  const c2Node = live.nodes.find((node) => node.sha === "c2");
  const c1Node = live.nodes.find((node) => node.sha === "c1");
  const baselineNode = live.nodes.find((node) => node.type === "baseline");
  assert.ok(dirtyNode && c2Node && c1Node && baselineNode);
  assert.ok(dirtyNode.y < c2Node.y && c2Node.y < c1Node.y && c1Node.y < baselineNode.y);
  assert.ok(baselineNode.y < live.fork.y);
  assert.equal(live.fork.y - baselineNode.y, 28);
  assert.equal(dirtyNode.pulse, true);
  assert.equal(live.color, "var(--primary)");
  assert.equal(live.fork.y, merged.fork.y);
  assert.equal(merged.color, "var(--green)");
  assert.equal(merged.merge.loop, true);
  assert.equal(merged.merge.targetY, merged.fork.y);
  assert.equal(Math.abs(merged.merge.loopY - merged.fork.y), 4);
  assert.ok(merged.merge.path && merged.merge.path !== merged.fork.path);
  assert.equal(Math.abs(merged.merge.startY - merged.fork.y), 4);

  const offLayout = subagents.computeTreeLayout({
    ...treeData,
    branches: [
      {
        worktreeId: "wt-old",
        state: "committed",
        forkPoint: "old0000",
        forkInWindow: false,
        baseCommit: "old0000",
        baseIsSynthetic: false,
        dirty: false,
        dirtyFiles: [],
        omittedCommits: 0,
        commitsUnavailable: false,
        appliedMainHead: null,
        commits: [],
      },
      {
        worktreeId: "wt-gone",
        state: "committed",
        forkPoint: "gone000",
        forkInWindow: false,
        baseCommit: "gone000",
        baseIsSynthetic: false,
        dirty: false,
        dirtyFiles: [],
        omittedCommits: 0,
        commitsUnavailable: true,
        appliedMainHead: null,
        commits: [],
      },
    ],
  });
  const oldLane = offLayout.lanes.find((lane) => lane.worktreeId === "wt-old");
  const goneLane = offLayout.lanes.find((lane) => lane.worktreeId === "wt-gone");
  assert.equal(oldLane.fork.offWindow, true);
  assert.equal(oldLane.fork.aligned, false);
  assert.equal(oldLane.fork.path, null);
  assert.equal(goneLane.fork.unavailable, true);
  assert.equal(goneLane.commitsUnavailable, true);
  assert.equal(goneLane.fork.label, "提交对象已回收");

  const omittedLayout = subagents.computeTreeLayout({
    ...treeData,
    branches: [
      {
        worktreeId: "wt-fold",
        state: "committed",
        forkPoint: "m0",
        forkInWindow: true,
        baseCommit: "m0",
        baseIsSynthetic: false,
        dirty: false,
        dirtyFiles: [],
        omittedCommits: 5,
        commitsUnavailable: false,
        appliedMainHead: null,
        commits: [{ sha: "f1", short: "f1", subject: "folded", ts: 7, isMerge: false }],
      },
    ],
  });
  const foldLane = omittedLayout.lanes[0];
  const omittedNode = foldLane.nodes.find((node) => node.type === "omitted");
  const foldCommit = foldLane.nodes.find((node) => node.type === "commit");
  assert.equal(omittedNode.label, "+5");
  assert.ok(foldCommit.y < omittedNode.y && omittedNode.y < foldLane.fork.y);
  assert.equal(foldLane.fork.y, omittedLayout.mainRows[1].y);
}

console.log("node-unit-ok");
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "node-unit-ok" in proc.stdout

    css = (repo_root / "src/xsgent/web/static/app.css").read_text(encoding="utf-8")
    for token in (
        ".transcript > .system",
        ".system.notice > .system-card",
        ".subagent-event-card",
        ".sa-ev-started",
        ".ov-task-group",
        ".ov-task-master",
        ".ov-task-children",
        ".ov-task-child-row",
        ".ov-tree-guide",
        ".ov-task-detail:only-child",
        ".ov-heading-collapsible",
        ".ov-heading-toggle",
        ".ov-heading-chevron",
        ".ov-heading-actions",
        ".ov-recent-items",
        ".ov-recent-box.is-expanded",
        ".ov-tasks-recent .ov-task-row.is-current",
        ".ov-recent-more",
        ".side-pinned",
        ".pinned-list",
        ".pinned-row",
        ".pinned-empty",
        ".session-pin.is-pinned",
        ".markdown img.is-broken",
        ".lightbox-bar",
        ".welcome-card",
        ".welcome-kpis",
        ".welcome-heatmap",
        ".hm-cell.lv-4",
        ".welcome-book",
        ".welcome-tier-list",
        ".welcome-starters",
        ".sa-tree",
        ".sa-tree-toolbar",
        ".sa-tree-toggle",
        ".sa-tree-index-pill",
        ".sa-tree-others-toggle",
        ".sa-tree-body",
        ".sa-tree-lanes",
        ".sa-tree-svg",
        ".sa-tree-fork-path",
        ".sa-tree-merge-path",
        ".sa-tree-merge-path.is-loop",
        ".sa-tree-node.is-active",
        ".sa-tree-node-pulse",
        ".sa-tree-pills",
        ".sa-tree-main-row",
        ".sa-tree-note",
        ".sa-tree-shared",
    ):
        assert token in css, f"missing CSS selector: {token}"

    subagents_src = (
        repo_root / "src/xsgent/web/static/js/subagents.js"
    ).read_text(encoding="utf-8")
    panels_src = (repo_root / "src/xsgent/web/static/js/panels.js").read_text(encoding="utf-8")
    app_src = (repo_root / "src/xsgent/web/static/js/app.js").read_text(encoding="utf-8")
    for snippet in (
        '["tree", "分支树"]',
        'api.call("worktree.tree"',
        "export function associateBranchRows",
        "export function groupTreeBranches",
        "export function computeTreeLayout",
        "export function refreshSubagentTree",
        "includeAll:",
        "mainLimit: 20",
        "branchLimit: 50",
        "TREE_DEBOUNCE_MS = 300",
    ):
        assert snippet in subagents_src, f"subagents.js 缺少 {snippet}"
    assert "export function refreshSubagentTree" in panels_src
    assert "refreshSubagentTree(agentsPanel)" in app_src
    reduced_idx = css.rfind("@media (prefers-reduced-motion: reduce)")
    assert reduced_idx != -1
    reduced_block = css[reduced_idx:]
    assert ".sa-tree-node-pulse" in reduced_block
    assert ".sa-tree-merge-path" in reduced_block
    assert "animation: none !important" in reduced_block


async def test_usage_overview_rpc_and_hello_username(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """usage.overview RPC 返回完整结构、校验非法参数，hello 包含 userName 与 session.new。"""
    from xsgent.app.view import usage_overview

    # 允许本测试在 /tmp 下的工作区被统计到
    monkeypatch.setattr(usage_overview, "is_temp_workspace", lambda _cwd: False)
    site.hub.settings = site.hub.settings.model_copy(update={"user_name": "小陈"})

    async with site.browser() as browser:
        hello = await browser.call("hello")
        assert hello["userName"] == "小陈"
        assert hello["keys"]["session.new"] == "alt+n"
        assert any(a["id"] == "session.new" for a in hello["actions"])

        opened = await browser.call("session.open", session="")
        sid = opened["meta"]["id"]
        site.hub.store.append_event(
            sid, {"type": "message", "message": {"role": "user", "content": "hello"}}
        )
        site.hub.store.append_event(
            sid,
            {
                "type": "usage",
                "prompt_tokens": 18_000,
                "completion_tokens": 12_500,
                "total_tokens": 30_500,
                "cached_tokens": 6_000,
                "model": "gpt-demo",
            },
        )

        ov = await browser.call(
            "usage.overview",
            workspace="",
            includeArchived=True,
            days=30,
            currentWorkspace=str(site.root),
        )
        assert ov["userName"] == "小陈"
        assert ov["totals"]["totalTokens"] >= 30_500
        assert ov["book"]["level"] >= 2
        assert len(ov["heatmap"]["weeks"]) == 26
        assert any(m["model"] == "gpt-demo" for m in ov["models"])
        assert any(o["workspace"] == str(site.root.resolve()) for o in ov["projectOptions"])

        bad_days = await browser.reply("usage.overview", days=14)
        assert "error" in bad_days
        bad_arch = await browser.reply("usage.overview", includeArchived="yes")
        assert "error" in bad_arch


def test_welcome_js_helpers_and_syntax() -> None:
    """检查新增/修改的前端 JS 文件语法及 welcome.js 纯函数行为。"""
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node not installed")
    repo_root = Path(__file__).resolve().parents[1]
    for rel in (
        "src/xsgent/web/static/js/welcome.js",
        "src/xsgent/web/static/js/chat.js",
        "src/xsgent/web/static/js/subagents.js",
        "src/xsgent/web/static/js/panels.js",
        "src/xsgent/web/static/js/app.js",
        "src/xsgent/web/static/js/dialogs.js",
        "src/xsgent/web/static/js/inspector.js",
    ):
        chk = subprocess.run(
            [node_bin, "--check", str(repo_root / rel)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert chk.returncode == 0, f"{rel}: {chk.stderr}"
    inspector_src = (repo_root / "src/xsgent/web/static/js/inspector.js").read_text(
        encoding="utf-8"
    )
    assert 'label: "总览"' in inspector_src

    script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

globalThis.window = globalThis;
globalThis.location = {
  origin: "http://127.0.0.1:8000",
  href: "http://127.0.0.1:8000/",
  protocol: "http:",
  host: "127.0.0.1:8000",
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.document = {
  createElement: (tag) => ({
    tagName: tag.toUpperCase(), className: "", style: {}, dataset: {},
    setAttribute() {}, getAttribute: () => null, append() {}, replaceChildren() {},
    addEventListener() {}, querySelectorAll: () => [], querySelector: () => null,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  }),
  createElementNS: () => ({ setAttribute() {}, append() {} }),
  createTextNode: (t) => ({ nodeType: 3, textContent: t }),
  createDocumentFragment: () => ({ append() {} }),
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
};
const welcome = await import(pathToFileURL("./src/xsgent/web/static/js/welcome.js").href);
assert.equal(welcome.formatGreeting(""), "接下来做什么？");
assert.equal(welcome.formatGreeting("你"), "接下来做什么？");
assert.equal(welcome.formatGreeting("小陈"), "接下来做什么，小陈？");
assert.equal(welcome.formatCompactTokens(0), "0");
assert.equal(welcome.formatCompactTokens(950), "950");
assert.equal(welcome.formatCompactTokens(12500), "12.5K");
assert.equal(welcome.formatCompactTokens(73000000), "73M");
assert.equal(welcome.formatFullInt(1234567), "1,234,567");
assert.equal(welcome.formatPct(null), "—");
assert.equal(welcome.formatPct(0.625), "62.5%");
assert.equal(
  welcome.heatmapSummaryText({ activeDays: 0, maxDailyTokens: 0 }),
  "近 26 周暂无活跃记录",
);
assert.equal(
  welcome.heatmapSummaryText({ activeDays: 12, maxDailyTokens: 4500 }),
  "近 26 周活跃 12 天 · 单日峰值 4.5K tokens",
);
console.log("welcome-unit-ok");
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "welcome-unit-ok" in proc.stdout


def test_web_ask_user_frontend_wiring_and_payload_unit() -> None:
    """Web 交互式提问弹窗、事件接线、样式与纯函数载荷校验（设计 0019）。"""
    import shutil
    import subprocess

    repo_root = Path(__file__).resolve().parent.parent
    static_dir = repo_root / "src" / "xsgent" / "web" / "static"
    dialogs_src = (static_dir / "js" / "dialogs.js").read_text(encoding="utf-8")
    app_src = (static_dir / "js" / "app.js").read_text(encoding="utf-8")
    chat_src = (static_dir / "js" / "chat.js").read_text(encoding="utf-8")
    inspector_src = (static_dir / "js" / "inspector.js").read_text(encoding="utf-8")
    panels_src = (static_dir / "js" / "panels.js").read_text(encoding="utf-8")
    css_src = (static_dir / "app.css").read_text(encoding="utf-8")

    # 关键接线与样式断言
    for symbol in (
        "export function setAsks",
        "export function dropAsks",
        "export function addAsk",
        "export function removeAsk",
        "export function defaultAskOptionId",
        "export function buildAskPayload",
        'api.call("ask.respond"',
        "ask-rec-badge",
        "pumpDialogs",
    ):
        assert symbol in dialogs_src, f"dialogs.js 缺少 {symbol}"
    for snippet in (
        "snapshot.asks != null",
        "dropAsks(",
        "ask: ({ session, ask }) => addAsk(session, ask)",
        '"ask.done": ({ id }) => removeAsk(id)',
        'dialog?.classList.contains("ask")',
    ):
        assert snippet in app_src, f"app.js 缺少 {snippet}"
    assert 'awaiting_user: "❓"' in chat_src
    assert 'awaiting_user: "awaiting_user"' in chat_src
    assert "function askToolDetails" in chat_src
    assert "asks: null" in chat_src
    assert 'awaiting_user: "待回答"' in inspector_src
    assert 'row.badge?.kind === "question"' in panels_src
    for selector in (
        "dialog.ask",
        ".ask-option.is-selected",
        ".ask-rec-badge",
        ".ask-tool-details",
        ".session-dot.question",
        ".ov-task-pill.question",
    ):
        assert selector in css_src, f"app.css 缺少 {selector}"

    node_bin = shutil.which("node")
    if not node_bin:
        pytest.skip("node 不可用，跳过前端纯函数单测")

    script = r"""
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

globalThis.window = globalThis;
globalThis.location = {
  origin: "http://127.0.0.1:8000",
  href: "http://127.0.0.1:8000/",
  protocol: "http:",
  host: "127.0.0.1:8000",
};
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.matchMedia = () => ({ matches: false, addEventListener() {} });
globalThis.document = {
  createElement: (tag) => ({
    tagName: tag.toUpperCase(), className: "", style: {}, dataset: {},
    setAttribute() {}, getAttribute: () => null, append() {}, replaceChildren() {},
    addEventListener() {}, querySelectorAll: () => [], querySelector: () => null,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
  }),
  createElementNS: () => ({ setAttribute() {}, append() {} }),
  createTextNode: (t) => ({ nodeType: 3, textContent: t }),
  createDocumentFragment: () => ({ append() {} }),
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  addEventListener() {},
};
const dialogs = await import(pathToFileURL("./src/xsgent/web/static/js/dialogs.js").href);
const ask = {
  id: "ask_42",
  header: "配置",
  question: "选哪种？",
  options: [
    { id: "o1", label: "A", recommended: false },
    { id: "o2", label: "B", recommended: true },
    { id: "o3", label: "C", recommended: false },
  ],
  allowCustom: true,
  allowSkip: true,
};
assert.equal(dialogs.defaultAskOptionId(ask), "o2");
const noRec = { ...ask, options: ask.options.map((o) => ({ ...o, recommended: false })) };
assert.equal(dialogs.defaultAskOptionId(noRec), "o1");
assert.deepEqual(
  dialogs.buildAskPayload("s1", ask, { mode: "option", optionId: "o2" }),
  { session: "s1", ask: "ask_42", outcome: "answer", option: "o2" },
);
assert.equal(dialogs.buildAskPayload("s1", ask, { mode: "option", optionId: "o9" }), null);
assert.deepEqual(
  dialogs.buildAskPayload("s1", ask, { mode: "custom", customText: "  自定义答案  " }),
  { session: "s1", ask: "ask_42", outcome: "custom", text: "自定义答案" },
);
assert.equal(dialogs.buildAskPayload("s1", ask, { mode: "custom", customText: "   " }), null);
const noCustom = { ...ask, allowCustom: false };
assert.equal(dialogs.buildAskPayload("s1", noCustom, { mode: "custom", customText: "x" }), null);
assert.deepEqual(
  dialogs.buildAskPayload("s1", ask, { mode: "skip" }),
  { session: "s1", ask: "ask_42", outcome: "skip" },
);
assert.equal(
  dialogs.buildAskPayload("s1", { ...ask, allowSkip: false }, { mode: "skip" }),
  null,
);
console.log("ask-dialog-unit-ok");
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", script],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "ask-dialog-unit-ok" in proc.stdout
