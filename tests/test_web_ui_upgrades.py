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
from xsgent.agent.session import Session, SessionStore
from xsgent.app import preferences
from xsgent.attachments import (
    Attachment,
    attachment_from_dict,
    save_uploaded_attachment,
)
from xsgent.config import Settings, xsgent_home
from xsgent.remote import active as remote_active
from xsgent.status import StatusPhase
from xsgent.web import hub as hub_module
from xsgent.web.hub import Hub, QueuedInput, StagedMessage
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
    status, headers, _ = await result.http("GET", f"/?token={TOKEN}", signed_in=False)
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
