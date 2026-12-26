"""Web 可靠性与流式协议测试：取消竞态、暂存持久化、request_id 幂等与 streamRev 连续性。"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.session import Session, SessionStore
from xsgent.attachments import save_uploaded_attachment
from xsgent.config import Settings, xsgent_home
from xsgent.web import hub as hub_module
from xsgent.web.hub import Client, Hub, HubError

# 1×1 透明 PNG
_PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_PNG_DATA_URL = f"data:image/png;base64,{base64.b64encode(_PNG_BYTES).decode('ascii')}"


def _make_hub(root: Path, store: SessionStore) -> Hub:
    settings = Settings(
        api_key=SecretStr("secret-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )
    return Hub(settings=settings, root=root, store=store)


def _drain(client: Client) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    while not client.queue.empty():
        item = client.queue.get_nowait()
        if item is not None:
            events.append(item)
    return events


async def _wait_idle(hub: Hub, session_id: str, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        view = hub.views.get(session_id)
        if view is not None and not view.running:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"会话 {session_id} 未在 {timeout}s 内进入空闲态")


async def test_cancel_race_inject_without_paused_queue_runs_after_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无旧暂停队列时，取消瞬间的新插话绝不进入 interjections，且在取消完成后自动执行。"""
    started_old = asyncio.Event()
    allow_old_exit = asyncio.Event()
    seen: list[str] = []

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        del kwargs
        question = args[1]
        seen.append(question)
        if question == "旧任务":
            started_old.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await allow_old_exit.wait()
                raise

    monkeypatch.setattr(hub_module, "_run_agent_turn", fake_turn)
    root = tmp_path / "work"
    root.mkdir()
    hub = _make_hub(root, SessionStore())
    client = Client()
    hub.clients.add(client)
    try:
        snap = await hub.handle(client, "session.open", {"session": ""})
        sid = snap["meta"]["id"]
        await hub.handle(client, "input", {"session": sid, "text": "旧任务"})
        await asyncio.wait_for(started_old.wait(), 2.0)

        view = hub.views[sid]
        await hub.handle(client, "interrupt", {"session": sid})
        assert view.cancelling is True
        # 重复点击停止幂等
        await hub.handle(client, "interrupt", {"session": sid})
        assert view.cancelling is True

        # 旧任务尚未完成取消清理前，用户立刻插话
        await hub.handle(
            client, "input", {"session": sid, "text": "取消后的新指令", "mode": "inject"}
        )
        assert not view.interjections
        assert list(view.queue) == ["取消后的新指令"]
        assert view.pending_after_cancel is True

        allow_old_exit.set()
        await _wait_idle(hub, sid)
        assert seen == ["旧任务", "取消后的新指令"]
        assert not view.cancelling
        assert not view.pending_after_cancel
        assert not view.queue
    finally:
        allow_old_exit.set()
        await hub.aclose()


async def test_cancel_race_with_paused_queue_and_staged_inject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """已有旧暂停队列时，取消瞬间的新插话与暂存 ↑ 均降级入暂停队列尾且不丢失、不自动跑。"""
    started_old = asyncio.Event()
    allow_old_exit = asyncio.Event()
    seen: list[str] = []

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        del kwargs
        seen.append(args[1])
        started_old.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await allow_old_exit.wait()
            raise

    monkeypatch.setattr(hub_module, "_run_agent_turn", fake_turn)
    root = tmp_path / "work"
    root.mkdir()
    hub = _make_hub(root, SessionStore())
    client = Client()
    hub.clients.add(client)
    try:
        sid = (await hub.handle(client, "session.open", {"session": ""}))["meta"]["id"]
        await hub.handle(client, "input", {"session": sid, "text": "慢任务"})
        await asyncio.wait_for(started_old.wait(), 2.0)

        # 先制造一条旧排队和一条暂存消息
        await hub.handle(client, "input", {"session": sid, "text": "/help"})
        staged_res = await hub.handle(
            client, "input", {"session": sid, "text": "暂存插入", "mode": "stage"}
        )
        staged_id = staged_res["staged"]["id"]

        view = hub.views[sid]
        await hub.handle(client, "interrupt", {"session": sid})
        assert view.cancelling is True and view.queue_paused is True

        # 取消瞬间再发 inject 和 staged.inject
        await hub.handle(client, "input", {"session": sid, "text": "竞态插话", "mode": "inject"})
        inject_res = await hub.handle(client, "staged.inject", {"session": sid, "id": staged_id})
        assert inject_res == {"mode": "queued"}
        assert not view.interjections
        assert list(view.queue) == ["/help", "竞态插话", "暂存插入"]
        assert view.pending_after_cancel is False

        allow_old_exit.set()
        await _wait_idle(hub, sid)
        assert seen == ["慢任务"]
        assert not view.cancelling
        assert view.queue_paused is True
        assert list(view.queue) == ["/help", "竞态插话", "暂存插入"]

        # 极端路径残留 interjections 时也不得静默丢弃
        view.state = "cancelled"
        view.interjections.append("兜底保留")
        hub._turn_finished(view)
        assert not view.interjections
        assert "兜底保留" in list(view.queue)
        assert view.queue_paused is True
    finally:
        allow_old_exit.set()
        await hub.aclose()


async def test_queue_resume_unified_with_staged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """op_queue__resume 在仅暂存非空时弹出并启动 staged[0]，两者皆空返回 resumed=False。"""
    seen: list[str] = []

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        del kwargs
        seen.append(args[1])

    monkeypatch.setattr(hub_module, "_run_agent_turn", fake_turn)
    root = tmp_path / "work"
    root.mkdir()
    hub = _make_hub(root, SessionStore())
    client = Client()
    hub.clients.add(client)
    try:
        sid = (await hub.handle(client, "session.open", {"session": ""}))["meta"]["id"]
        empty_res = await hub.handle(client, "queue.resume", {"session": sid})
        assert empty_res == {"resumed": False}

        view = hub.views[sid]
        hub._stage_message(view, "恢复的暂存")
        assert len(view.staged) == 1

        resumed = await hub.handle(client, "queue.resume", {"session": sid})
        assert resumed == {"resumed": True, "source": "staged"}
        await _wait_idle(hub, sid)
        assert seen == ["恢复的暂存"]
        assert not view.staged
    finally:
        await hub.aclose()


async def test_staged_persistence_restart_and_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """暂存区支持跨重启恢复文本与附件、绝不自动执行；同步清理；上传文件丢失保留文本。"""
    gate = asyncio.Event()
    started: list[str] = []

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        del kwargs
        started.append(args[1])
        await gate.wait()

    monkeypatch.setattr(hub_module, "_run_agent_turn", fake_turn)
    root = tmp_path / "work"
    root.mkdir()
    store = SessionStore()

    hub1 = _make_hub(root, store)
    client1 = Client()
    hub1.clients.add(client1)
    sid = (await hub1.handle(client1, "session.open", {"session": ""}))["meta"]["id"]
    uploads_dir = xsgent_home() / "uploads" / sid
    uploaded = save_uploaded_attachment(uploads_dir, "notes.txt", b"hello staged", root=root)
    assert uploaded.upload_name is not None

    await hub1.handle(client1, "input", {"session": sid, "text": "运行中"})
    staged_res = await hub1.handle(client1, "input",
        {
            "session": sid,
            "text": "待恢复消息",
            "mode": "stage",
            "attachments": [
                {
                    "kind": "image",
                    "name": "dot.png",
                    "mediaType": "image/png",
                    "size": len(_PNG_BYTES),
                    "dataUrl": _PNG_DATA_URL,
                },
                {
                    "kind": "file",
                    "name": uploaded.name,
                    "uploadName": uploaded.upload_name,
                    "mediaType": uploaded.media_type,
                    "size": uploaded.size,
                },
            ],
        },
    )
    staged_id = staged_res["staged"]["id"]
    # 额外暂存一条用于测试文件丢失优雅降级
    uploaded2 = save_uploaded_attachment(uploads_dir, "gone.txt", b"temp", root=root)
    assert uploaded2.upload_name is not None
    await hub1.handle(client1, "input",
        {
            "session": sid,
            "text": "文件会丢失",
            "mode": "stage",
            "attachments": [
                {
                    "kind": "file",
                    "name": uploaded2.name,
                    "uploadName": uploaded2.upload_name,
                    "mediaType": uploaded2.media_type,
                    "size": uploaded2.size,
                },
            ],
        },
    )
    await hub1.handle(client1, "interrupt", {"session": sid})
    await _wait_idle(hub1, sid)
    await hub1.aclose()

    # 模拟重启前删除第二个上传文件
    (uploads_dir / uploaded2.upload_name).unlink()

    # 重建 Hub 模拟服务重启
    hub2 = _make_hub(root, store)
    client2 = Client()
    hub2.clients.add(client2)
    try:
        started.clear()
        snap = await hub2.handle(client2, "session.open", {"session": sid})
        assert not started  # 绝不自动执行
        view2 = hub2.views[sid]
        assert len(view2.staged) == 2
        assert view2.staged[0].id == staged_id
        assert view2.staged[0].text == "待恢复消息"
        assert [a.kind for a in view2.staged[0].attachments] == ["image", "file"]
        assert view2.staged[1].text == "文件会丢失"
        assert view2.staged[1].attachments == ()
        assert view2.staged_seq >= 2
        assert len(snap["meta"]["staged"]) == 2

        # 再新增暂存不会与恢复 ID 冲突
        extra = hub2._stage_message(view2, "新增")
        assert extra.id == "stg_3"

        # 移除与 take_all 同步清理持久化
        await hub2.handle(client2, "staged.remove", {"session": sid, "id": extra.id})
        taken = await hub2.handle(client2, "staged.take_all", {"session": sid})
        assert "待恢复消息" in taken["text"]
    finally:
        await hub2.aclose()

    # 再次重启确认已清理
    hub3 = _make_hub(root, store)
    client3 = Client()
    hub3.clients.add(client3)
    try:
        await hub3.handle(client3, "session.open", {"session": sid})
        assert not hub3.views[sid].staged
    finally:
        await hub3.aclose()


async def test_request_id_idempotency_sequential_concurrent_restart_and_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """request_id 幂等去重：串行/并发/跨重启均只执行一次，报错与空内容不锁死 request_id。"""
    calls: list[str] = []

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        del kwargs
        calls.append(args[1])
        await asyncio.sleep(0.05)

    monkeypatch.setattr(hub_module, "_run_agent_turn", fake_turn)
    root = tmp_path / "work"
    root.mkdir()
    store = SessionStore()

    hub1 = _make_hub(root, store)
    client1 = Client()
    hub1.clients.add(client1)
    try:
        sid = (await hub1.handle(client1, "session.open", {"session": ""}))["meta"]["id"]

        # 空内容不锁死 request_id
        empty = await hub1.handle(
            client1, "input", {"session": sid, "text": "   ", "requestId": "req-err"}
        )
        assert empty == {}

        # 非法 mode 报错 abort，不锁死 request_id
        await hub1.handle(client1, "input", {"session": sid, "text": "占位运行"})
        with pytest.raises(HubError, match="不支持的发送模式"):
            await hub1.handle(client1, "input",
                {"session": sid, "text": "错模式", "mode": "bogus", "requestId": "req-err"},
            )
        # 修正后可复用同一个 requestId 成功提交
        ok_after_err = await hub1.handle(client1, "input",
            {"session": sid, "text": "修正后", "mode": "stage", "requestId": "req-err"},
        )
        assert "staged" in ok_after_err and "deduplicated" not in ok_after_err
        dup_after_err = await hub1.handle(client1, "input",
            {"session": sid, "text": "修正后", "mode": "stage", "requestId": "req-err"},
        )
        assert dup_after_err.get("deduplicated") is True
        assert dup_after_err["staged"] == ok_after_err["staged"]
        assert len(hub1.views[sid].staged) == 1

        # 并发重复提交只执行一次
        r1, r2 = await asyncio.gather(
            hub1.handle(client1, "input",
                {"session": sid, "text": "并发暂存", "mode": "stage", "requestId": "req-conc"},
            ),
            hub1.handle(client1, "input",
                {"session": sid, "text": "并发暂存", "mode": "stage", "requestId": "req-conc"},
            ),
        )
        dedup_flags = [bool(r1.get("deduplicated")), bool(r2.get("deduplicated"))]
        assert sorted(dedup_flags) == [False, True]
        assert len(hub1.views[sid].staged) == 2

        await _wait_idle(hub1, sid)
    finally:
        await hub1.aclose()

    # 重启新建 Hub 后仍能识别持久化 request_id
    hub2 = _make_hub(root, store)
    client2 = Client()
    hub2.clients.add(client2)
    try:
        await hub2.handle(client2, "session.open", {"session": sid})
        dup_restart = await hub2.handle(client2, "input",
            {"session": sid, "text": "并发暂存", "mode": "stage", "requestId": "req-conc"},
        )
        assert dup_restart.get("deduplicated") is True
    finally:
        await hub2.aclose()


async def test_stream_rev_monotonic_and_switch_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """快照包含 streamRev；流式 item/delta 严格连续递增且多客户端相同；切会话重置。"""

    async def fake_slash(
        text: str,
        *,
        settings: Settings,
        session: Session,
        store: SessionStore,
        root: Path,
        renderer: Any,
        **_: Any,
    ) -> tuple[Session, bool]:
        del text, settings, renderer
        fresh = store.create(root)
        return fresh, True

    monkeypatch.setattr(hub_module, "handle_slash_command", fake_slash)
    root = tmp_path / "work"
    root.mkdir()
    hub = _make_hub(root, SessionStore())
    c1 = Client()
    c2 = Client()
    hub.clients.update({c1, c2})
    try:
        snap = await hub.handle(c1, "session.open", {"session": ""})
        sid = snap["meta"]["id"]
        assert snap["streamRev"] == 0
        c2.sessions.add(sid)

        unchanged = await hub.handle(
            c1, "session.open", {"session": sid, "knownVersion": snap["version"]}
        )
        assert unchanged["unchanged"] is True
        assert unchanged["streamRev"] == 0

        renderer = hub.views[sid].renderer
        renderer.user("你好")
        renderer.text("第一")
        renderer.text("第二")
        renderer.text("第三")

        e1 = [e for e in _drain(c1) if e.get("type") in ("item", "delta")]
        e2 = [e for e in _drain(c2) if e.get("type") in ("item", "delta")]
        assert [e["rev"] for e in e1] == [1, 2, 3, 4]
        assert [e["rev"] for e in e2] == [1, 2, 3, 4]
        assert hub._snapshot(hub.views[sid])["streamRev"] == 4

        # /clear 切换会话后新快照 streamRev 从 0 开始
        await hub.handle(c1, "input", {"session": sid, "text": "/clear"})
        await _wait_idle(hub, sid)
        switch_events = [e for e in _drain(c1) if e.get("type") == "switch"]
        assert len(switch_events) == 1
        assert switch_events[0]["snapshot"]["streamRev"] == 0
    finally:
        await hub.aclose()
