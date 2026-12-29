"""识图能力检测、多模态附件封装、Web 粘贴发图与 TUI 上传按钮测试。"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent
from pydantic import SecretStr

from xsgent import model_catalog
from xsgent.agent import compaction, suggest, title
from xsgent.agent.approval import ApprovalService
from xsgent.agent.context import estimate_message_tokens
from xsgent.agent.session import Session, SessionStore
from xsgent.agent.tools import ToolRegistry
from xsgent.attachments import (
    IMAGE_ESTIMATED_TOKENS,
    attachment_from_data_url,
    attachment_from_path,
    build_user_content,
    content_plain_text,
    extract_message_parts,
    replace_images_for_text_model,
    sniff_image_media_type,
)
from xsgent.config import ModelOption, Settings
from xsgent.llm import AssistantTurn, TurnComplete
from xsgent.protocols.models import extract_model_info
from xsgent.tui.app import XsgentApp
from xsgent.tui.screens import UploadAttachmentScreen
from xsgent.tui.widgets import AttachmentBar, PromptInput, UserMessage
from xsgent.web.hub import Client, Hub, HubError
from xsgent.web.transcript import replay_items

# 1×1 透明 PNG
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)
_TINY_PNG_URL = "data:image/png;base64," + base64.b64encode(_TINY_PNG).decode("ascii")


def _settings(**overrides: Any) -> Settings:
    overrides.setdefault("model", "gpt-4o")
    return Settings(api_key=SecretStr("k"), base_url="http://gw.test/v1", **overrides)


# ---- 1. 识图能力元数据提取与判定 ------------------------------------------------


def test_extract_model_info_vision_shapes() -> None:
    """兼容 OpenRouter / Magpie / OpenAI / Anthropic 常见的识图能力字段。"""
    m1 = extract_model_info(
        {"id": "m1", "architecture": {"input_modalities": ["text", "image"]}}
    )
    assert m1 is not None
    assert m1.supports_vision is True
    assert m1.input_modalities == ("text", "image")

    m2 = extract_model_info({"id": "m2", "architecture": {"modality": "text->text"}})
    assert m2 is not None
    assert m2.supports_vision is False

    m3 = extract_model_info(
        {"id": "m3", "capabilities": {"image_input": {"supported": True}}}
    )
    assert m3 is not None
    assert m3.supports_vision is True

    m4 = extract_model_info({"id": "m4", "supports_vision": False})
    assert m4 is not None
    assert m4.supports_vision is False

    m5 = extract_model_info({"id": "m5", "modalities": {"input": ["text", "image"]}})
    assert m5 is not None
    assert m5.supports_vision is True


def test_model_supports_vision_precedence_and_cache(monkeypatch: Any) -> None:
    """优先级：[[model_picker]].vision > /models 缓存 > 启发式 > None（未知）。"""
    url = "http://gw.test/v1"
    model_catalog._load()[url] = (
        1.0,
        ["custom-vision", "custom-text", "unknown-model"],
    )
    model_catalog._memory_limits[url] = {
        "custom-vision": model_catalog.ModelLimits(
            supports_vision=True, input_modalities=("text", "image")
        ),
        "custom-text": model_catalog.ModelLimits(
            supports_vision=False, input_modalities=("text",)
        ),
    }
    model_catalog._memory_has_limits.add(url)
    model_catalog._save()

    # 模拟重启从磁盘读回
    model_catalog._memory = None
    settings = _settings(
        model_picker=(
            ModelOption(model="custom-text", label="覆盖为识图", vision=True),
            ModelOption(model="gpt-4o", label="覆盖为纯文本", vision=False),
        )
    )
    assert model_catalog.model_supports_vision(settings, "custom-vision") is True
    assert model_catalog.model_supports_vision(settings, "custom-text") is True  # 用户覆盖优先
    assert model_catalog.model_supports_vision(settings, "gpt-4o") is False  # 用户覆盖优先
    assert model_catalog.model_supports_vision(settings, "gemini-2.5-pro") is True  # 启发式
    assert model_catalog.model_supports_vision(settings, "deepseek-chat") is False  # 启发式
    assert model_catalog.model_supports_vision(settings, "unknown-model") is None  # 未知透传


# ---- 2. 附件构建、估算与降级 ----------------------------------------------------


def test_attachment_helpers_and_content_builder(tmp_path: Path) -> None:
    assert sniff_image_media_type(_TINY_PNG) == "image/png"
    assert sniff_image_media_type(b"not-an-image") is None

    img = attachment_from_data_url(_TINY_PNG_URL, name="shot.png")
    assert img.kind == "image"
    assert img.media_type == "image/png"
    assert img.width == 1 and img.height == 1

    with pytest.raises(ValueError, match="不支持的图片格式"):
        attachment_from_data_url(
            "data:text/plain;base64," + base64.b64encode(b"hello").decode("ascii"),
            name="bad.txt",
        )

    ws = tmp_path / "ws"
    ws.mkdir()
    notes = ws / "notes.txt"
    notes.write_text("hello world", encoding="utf-8")
    file_att = attachment_from_path(notes, root=ws)
    assert file_att.kind == "file"
    assert file_att.path == "notes.txt"
    assert file_att.text_content == "hello world"

    # 外部二进制文件复制到 session_uploads_dir
    ext_bin = tmp_path / "data.bin"
    ext_bin.write_bytes(b"\x00\x01\x02\x03")
    uploads = tmp_path / "uploads"
    bin_att = attachment_from_path(ext_bin, root=ws, session_uploads_dir=uploads)
    assert bin_att.kind == "file"
    assert bin_att.path is not None
    assert Path(bin_att.path).exists()
    assert Path(bin_att.path).parent == uploads

    # 无附件保持纯字符串
    assert build_user_content("你好") == "你好"

    content = build_user_content("看下这两个", [file_att, img])
    assert isinstance(content, list)
    assert content[0]["type"] == "text"
    assert "notes.txt" in content[0]["text"]
    assert "hello world" in content[0]["text"]
    assert content[1] == {"type": "image_url", "image_url": {"url": img.data_url}}
    # 不能夹带非标准键
    assert set(content[1].keys()) == {"type", "image_url"}
    assert set(content[1]["image_url"].keys()) == {"url"}

    plain, images = extract_message_parts(content)
    assert "看下这两个" in plain
    assert images == [img.data_url]
    assert "[图片]" in content_plain_text(content)

    # 估算 Token 不能展开 base64（远小于整段编码）
    big_url = "data:image/png;base64," + ("A" * 200_000)
    est = estimate_message_tokens(
        cast(
            Any,
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": big_url}}]},
        )
    )
    assert IMAGE_ESTIMATED_TOKENS <= est < IMAGE_ESTIMATED_TOKENS + 50

    # 压缩/标题/建议都不会展开 base64
    msg = cast(Any, {"role": "user", "content": content})
    comp_text = compaction._content_text(msg)
    assert "base64," not in comp_text and "[图片]" in comp_text
    assert "看下这两个" in title._message_text(msg)
    assert "看下这两个" in suggest._message_text(msg)

    degraded, count = replace_images_for_text_model(content, model="deepseek-chat")
    assert count == 1
    assert isinstance(degraded, str) and "不支持识图" in degraded


# ---- 3. Agent 循环：识图透传 & 纯文本模型安全降级 -------------------------------


class _CaptureLLM:
    def __init__(self) -> None:
        self.seen_messages: list[list[Any]] = []

    async def stream_turn(self, messages: list[Any], tools: Any = None) -> Any:
        del tools
        self.seen_messages.append(messages)
        yield TurnComplete(AssistantTurn(content="收到"), usage=None)


async def test_agent_loop_vision_passthrough_and_degrade(tmp_path: Path) -> None:
    att = attachment_from_data_url(_TINY_PNG_URL, name="pic.png")
    store = SessionStore(tmp_path / "sessions")

    # 识图模型：原样发送 image_url
    llm_v = _CaptureLLM()
    s1 = store.create(tmp_path)
    agent_v = make_agent(
        llm=cast(Any, llm_v),
        registry=ToolRegistry(tmp_path),
        approval_service=ApprovalService(s1),
        supports_vision=True,
        model="gpt-4o",
    )
    await agent_v.run(s1, "描述图片", attachments=[att])
    sent_v = llm_v.seen_messages[0][-1]["content"]
    assert isinstance(sent_v, list)
    assert any(part.get("type") == "image_url" for part in sent_v)

    # 纯文本模型：出站请求降级为占位并提示，但会话历史仍保留原图
    notices: list[str] = []
    llm_t = _CaptureLLM()
    s2 = store.create(tmp_path)
    agent_t = make_agent(
        llm=cast(Any, llm_t),
        registry=ToolRegistry(tmp_path),
        approval_service=ApprovalService(s2),
        supports_vision=False,
        model="deepseek-chat",
        on_notice=notices.append,
    )
    await agent_t.run(s2, "描述图片", attachments=[att])
    sent_t = llm_t.seen_messages[0][-1]["content"]
    assert isinstance(sent_t, str) and "不支持识图" in sent_t
    assert any("不支持识图" in note for note in notices)
    saved_content = cast(dict[str, Any], s2.messages[0])["content"]
    assert isinstance(saved_content, list)
    assert any(part.get("type") == "image_url" for part in saved_content)


# ---- 4. Web 端：历史回放、发图与暂存 --------------------------------------------


def test_web_replay_items_extracts_images() -> None:
    att = attachment_from_data_url(_TINY_PNG_URL, name="a.png")
    messages = [
        {"role": "user", "content": build_user_content("看看这张图", [att])},
        {"role": "assistant", "content": "好的"},
    ]
    items = replay_items(messages, user_name="u", agent_name="a")
    assert len(items) == 2
    assert items[0].kind == "user"
    assert items[0].data["text"] == "看看这张图"
    assert items[0].data["images"] == [att.data_url]


async def test_web_hub_image_input_and_validation(tmp_path: Path, monkeypatch: Any) -> None:
    store = SessionStore(tmp_path / "sessions")
    hub = Hub(settings=_settings(model="gpt-4o"), root=tmp_path, store=store)
    client = Client()
    snap = await hub.handle(client, "session.new", {})
    sid = snap["meta"]["id"]
    assert snap["meta"]["vision"] is True

    # 非法附件被拒绝
    with pytest.raises(HubError, match="不支持的图片格式"):
        await hub.handle(client, "input",
            {
                "session": sid,
                "text": "",
                "attachments": [
                    {
                        "name": "bad.txt",
                        "dataUrl": "data:text/plain;base64,"
                        + base64.b64encode(b"hi").decode("ascii"),
                    }
                ],
            },
        )

    # 模拟 _execute_turn，验证纯图片（空文字）能进入回合
    captured: list[tuple[str, tuple[Any, ...]]] = []

    async def fake_turn(view: Any, question: str, *, attachments: Any = (), **kw: Any) -> None:
        del view, kw
        captured.append((question, tuple(attachments)))

    monkeypatch.setattr(hub, "_execute_turn", fake_turn)
    await hub.handle(client, "input",
        {
            "session": sid,
            "text": "",
            "attachments": [{"name": "paste.png", "dataUrl": _TINY_PNG_URL}],
        },
    )
    view = hub.views[sid]
    assert view.task is not None
    await view.task
    assert len(captured) == 1
    assert captured[0][0] == ""
    assert len(captured[0][1]) == 1
    assert captured[0][1][0].kind == "image"
    await hub.aclose()


# ---- 5. TUI 端：输入框上方上传按钮与附件栏 --------------------------------------


async def test_tui_upload_button_and_attach_flow(tmp_path: Path, monkeypatch: Any) -> None:
    img_path = tmp_path / "screen.png"
    img_path.write_bytes(_TINY_PNG)
    txt_path = tmp_path / "todo.txt"
    txt_path.write_text("check bug", encoding="utf-8")

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    app = XsgentApp(
        settings=_settings(model="deepseek-chat"),  # 纯文本模型：附带图片应显示提示
        session=session,
        store=store,
        root=tmp_path,
    )

    submitted: list[tuple[str, tuple[Any, ...]]] = []

    async def fake_execute_turn(
        view: Any, question: str, *, attachments: Any = (), **kw: Any
    ) -> None:
        del kw
        view.renderer.user(question, attachments=attachments)
        submitted.append((question, tuple(attachments)))

    monkeypatch.setattr(app, "_execute_turn", fake_execute_turn)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        # 上传按钮存在且位于输入框上方
        bar = app.query_one(AttachmentBar)
        btn = app.query_one("#composer-upload-btn")
        prompt = app.query_one("#prompt", PromptInput)
        assert bar.region.y < prompt.region.y

        # 点击上传按钮打开弹窗
        await pilot.click(btn)
        await pilot.pause()
        assert isinstance(app.screen, UploadAttachmentScreen)

        # 输入图片路径并回车添加
        app.screen.query_one("#upload-path-input").value = str(img_path)  # type: ignore[attr-defined]
        await pilot.press("enter")
        await pilot.pause()
        assert not isinstance(app.screen, UploadAttachmentScreen)
        assert len(app._view.pending_attachments) == 1
        assert app.query_one(".attach-vision-warn") is not None

        # 再添加一个文本文件
        app.action_open_upload()
        await pilot.pause()
        app.screen.query_one("#upload-path-input").value = str(txt_path)  # type: ignore[attr-defined]
        await pilot.press("enter")
        await pilot.pause()
        assert len(app._view.pending_attachments) == 2

        # 不输入文字直接回车也能提交附件
        prompt.focus()
        await pilot.press("enter")
        await pilot.pause()
        if app._view.worker is not None:
            await app._view.worker.wait()
        await app._view.renderer.idle()
        await pilot.pause()

        assert len(submitted) == 1
        assert submitted[0][0] == ""
        assert len(submitted[0][1]) == 2
        assert len(app._view.pending_attachments) == 0
        user_widgets = list(app.query(UserMessage))
        assert user_widgets
        rendered = str(user_widgets[-1].content)
        assert "screen.png" in rendered
        assert "todo.txt" in rendered

    # 避免未使用警告
    assert isinstance(Session, type)


def test_readonly_roots_allows_reading_uploads_but_denies_writing(tmp_path: Path) -> None:
    """上传目录通过 readonly_roots 仅放行只读工具，写入仍受沙箱限制。"""
    import asyncio

    from xsgent.agent.tools import ToolError, build_default_registry

    ws = tmp_path / "workspace"
    ws.mkdir()
    uploads = tmp_path / "uploads" / "sess-1"
    uploads.mkdir(parents=True)
    crash = uploads / "crash_file.log"
    crash.write_text("segfault at 0xdeadbeef\n", encoding="utf-8")

    registry = build_default_registry(ws, confine_to_root=True, readonly_roots=(uploads,))
    read_tool = registry.get("read_file")
    write_tool = registry.get("write_file")
    assert read_tool is not None and write_tool is not None

    async def call(tool: Any, **kwargs: Any) -> str:
        assert tool.args_model is not None
        return await tool.handler(tool.args_model(**kwargs), registry.context)

    out = asyncio.run(call(read_tool, path=str(crash)))
    assert "segfault at 0xdeadbeef" in out

    with pytest.raises(ToolError):
        asyncio.run(call(write_tool, path=str(crash), content="tampered"))


def test_extract_file_attachments_and_replay_structured_files(tmp_path: Path) -> None:
    """历史回放应将 [附件文件：...] 块解析为结构化 files 列表并从正文剥离。"""
    from xsgent.attachments import (
        Attachment,
        attachment_display_dict,
        build_user_content,
        extract_file_attachments,
    )

    uploads_dir = tmp_path / "uploads" / "sess-abc"
    uploads_dir.mkdir(parents=True)
    big = Attachment(
        name="crash_file.bin",
        media_type="application/octet-stream",
        kind="file",
        path=str(uploads_dir / "crash_file.bin"),
        size=128 * 1024,
        upload_name="crash_file.bin",
    )
    small = Attachment(
        name="sysinfo.txt",
        media_type="text/plain",
        kind="file",
        path=str(uploads_dir / "sysinfo.txt"),
        size=18,
        text_content="Linux kernel 6.8\n",
        upload_name="sysinfo.txt",
    )
    content = build_user_content("帮我一起分析看看", [big, small])
    assert isinstance(content, str)

    clean, files = extract_file_attachments(content, session_id="sess-abc")
    assert clean == "帮我一起分析看看"
    assert len(files) == 2
    assert files[0]["name"] == "crash_file.bin"
    assert files[0]["inline"] is False
    assert files[0]["uploadName"] == "crash_file.bin"
    assert files[1]["name"] == "sysinfo.txt"
    assert files[1]["inline"] is True
    assert files[1]["uploadName"] == "sysinfo.txt"

    items = replay_items(
        [{"role": "user", "content": content}],
        user_name="u",
        agent_name="a",
        session_id="sess-abc",
    )
    assert len(items) == 1
    assert items[0].data["text"] == "帮我一起分析看看"
    assert len(items[0].data["files"]) == 2

    live = attachment_display_dict(small)
    assert live["name"] == "sysinfo.txt"
    assert live["inline"] is True
    assert live["uploadName"] == "sysinfo.txt"
