"""会话加载索引、增量续播、SQLite 快照缓存与 Web Hub 性能快路径回归测试。"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
import uvicorn
from openai.types.chat import ChatCompletionMessageParam
from pydantic import SecretStr
from websockets.asyncio.client import ClientConnection, connect

from xsgent.agent.session import Session, SessionError, SessionStore
from xsgent.app.pairing import create_pairing_ticket
from xsgent.config import ModelContextProfile, ModelPrice, Settings
from xsgent.llm import TokenUsage
from xsgent.remote import active as remote_active
from xsgent.web.hub import Hub
from xsgent.web.server import _listen, create_app
from xsgent.web.snapshot_cache import WebSnapshotCache

TOKEN = "p" * 40


def _msg(role: str, content: str) -> ChatCompletionMessageParam:
    return cast(ChatCompletionMessageParam, {"role": role, "content": content})


# ---- 1. SessionStore 摘要索引与 LRU 增量续播 ------------------------------------------


def test_session_index_persists_and_matches_full_load(tmp_path: Path) -> None:
    """冷扫、内存缓存与重启磁盘缓存三者给出的 SessionSummary 必须完全一致。"""
    sessions_dir = tmp_path / "sessions"
    project = tmp_path / "proj"
    project.mkdir()
    store = SessionStore(sessions_dir)

    s1 = store.create(project)
    s1.append_message(_msg("user", "问题1"))
    s1.append_message(_msg("assistant", "回答1"))
    s1.record_usage(TokenUsage(100, 50, 150, cached_tokens=40, reasoning_tokens=10))
    s1.set_title("压缩会话")
    s1.set_compaction("摘要内容", boundary=1, trigger="manual", replaced_messages=1)
    s1.append_message(_msg("user", "问题2"))

    s2 = store.create(project)
    s2.append_message(_msg("user", "已归档问题"))
    s2.set_archived(True)

    # 子会话应被跳过（只读首行即判定）
    child = store.create(project, parent_id=s1.id, root_id=s1.id, depth=1, label="sub-1")
    child.append_message(_msg("user", "子任务"))

    # 损坏文件应被跳过
    store.path_for("corrupted").write_text("not-json\n", encoding="utf-8")

    cold_rows = store.list_sessions(include_archived=True, include_temp=True)
    mem_rows = store.list_sessions(include_archived=True, include_temp=True)

    # 模拟进程重启：全新 SessionStore 从磁盘索引读取
    store_restarted = SessionStore(sessions_dir)
    disk_rows = store_restarted.list_sessions(include_archived=True, include_temp=True)

    assert cold_rows == mem_rows == disk_rows
    by_id = {row.id: row for row in disk_rows}
    assert set(by_id.keys()) == {s1.id, s2.id}
    assert by_id[s1.id].title == "压缩会话"
    # 压缩边界 1 + 1 条摘要 + 2 条剩余原始消息 = 3 条逻辑消息
    assert by_id[s1.id].message_count == len(store_restarted.load(s1.id).messages) == 3
    assert by_id[s1.id].usage == TokenUsage(100, 50, 150, cached_tokens=40, reasoning_tokens=10)
    assert by_id[s2.id].archived is True


def test_session_load_cache_isolation_and_incremental_tail_replay(tmp_path: Path) -> None:
    """load() 命中缓存时返回独立克隆；尾部追加走增量续播，覆盖写入自动回退全量读取。"""
    store = SessionStore(tmp_path / "sessions")
    s = store.create(tmp_path)
    s.append_message(_msg("user", "第一句"))
    s.record_usage(TokenUsage(10, 5, 15))

    a = store.load(s.id)
    b = store.load(s.id)
    assert a is not b
    assert a.messages == b.messages
    # 修改 a 的内存消息列表不得污染缓存或 b
    a.messages.append(_msg("assistant", "仅内存改动"))
    c = store.load(s.id)
    assert len(c.messages) == 1

    # 尾部追加（由另一独立写入触发）：增量续播应完整识别新增消息与标题
    s.append_message(_msg("assistant", "第二句"))
    s.set_title("新标题")
    d = store.load(s.id)
    assert [m.get("content") for m in d.messages] == ["第一句", "第二句"]
    assert d.title == "新标题"

    # 若文件被就地改写/截断，尾部签名校验应回退全量读取并发现损坏
    path = store.path_for(s.id)
    path.write_text("{broken\n", encoding="utf-8")
    with pytest.raises(SessionError, match="第 1 行"):
        store.load(s.id)


def test_session_index_invalidates_on_external_append_and_discard(tmp_path: Path) -> None:
    """外部进程追加或删除空白会话后，摘要索引立即同步。"""
    sessions_dir = tmp_path / "sessions"
    store1 = SessionStore(sessions_dir)
    store2 = SessionStore(sessions_dir)

    s = store1.create(tmp_path)
    assert store1.list_sessions(include_temp=True)[0].message_count == 0

    # 另一实例直接写入（模拟另一个进程）
    loaded2 = store2.load(s.id)
    loaded2.append_message(_msg("user", "来自另一端"))
    loaded2.set_title("外部改名")

    rows = store1.list_sessions(include_temp=True)
    assert rows[0].message_count == 1
    assert rows[0].title == "外部改名"

    blank = store1.create(tmp_path)
    assert len(store1.list_sessions(include_temp=True)) == 2
    assert store1.discard_if_blank(blank) is True
    assert [r.id for r in store1.list_sessions(include_temp=True)] == [s.id]


# ---- 2. WebSnapshotCache SQLite 缓存 --------------------------------------------------


def test_web_snapshot_cache_freshness_and_eviction(tmp_path: Path) -> None:
    """SQLite 快照缓存严格按 (mtime_ns, size, ino, settings_sig) 校验新鲜度。"""
    cache = WebSnapshotCache(tmp_path / "sessions")
    try:
        snap = {"version": 2, "meta": {"id": "s1"}, "items": [{"id": "m0", "kind": "user"}]}
        cache.put("s1", mtime_ns=100, size=200, ino=300, settings_sig="sigA", snapshot=snap)

        assert cache.get("s1", mtime_ns=100, size=200, ino=300, settings_sig="sigA") == snap
        assert cache.get("s1", mtime_ns=101, size=200, ino=300, settings_sig="sigA") is None
        assert cache.get("s1", mtime_ns=100, size=201, ino=300, settings_sig="sigA") is None
        assert cache.get("s1", mtime_ns=100, size=200, ino=301, settings_sig="sigA") is None
        assert cache.get("s1", mtime_ns=100, size=200, ino=300, settings_sig="sigB") is None

        cache.delete("s1")
        assert cache.get("s1", mtime_ns=100, size=200, ino=300, settings_sig="sigA") is None
    finally:
        cache.close()


# ---- 3. Web Hub 快路径：knownVersion / prefetch / 零风暴 / 冷重启 SQLite 命中 ----------


class _Browser:
    def __init__(self, socket: ClientConnection) -> None:
        self._socket = socket
        self._next = 0
        self.events: list[dict[str, Any]] = []

    async def _recv(self) -> dict[str, Any]:
        return json.loads(await asyncio.wait_for(self._socket.recv(), 10))

    async def call(self, op: str, **args: Any) -> Any:
        self._next += 1
        await self._socket.send(json.dumps({"id": self._next, "op": op, "args": args}))
        while True:
            msg = await self._recv()
            if msg.get("re") == self._next:
                assert "error" not in msg, msg
                return msg["data"]
            self.events.append(msg)


@contextlib.asynccontextmanager
async def _serve(root: Path, store: SessionStore) -> AsyncIterator[tuple[Hub, int, str]]:
    settings = Settings(
        api_key=SecretStr("secret-key"), base_url="http://test.example/v1", model="test-model"
    )
    hub = Hub(settings=settings, root=root, store=store)
    listener = _listen("127.0.0.1", 0)
    config = uvicorn.Config(
        create_app(hub, TOKEN), log_level="warning", ws="websockets-sansio", access_log=False
    )
    server = uvicorn.Server(config)
    server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
    task = asyncio.create_task(server.serve(sockets=[listener]))
    while not server.started:
        await asyncio.sleep(0.01)
    port = listener.getsockname()[1]

    import http.client

    def _login() -> str:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request("GET", f"/?ticket={create_pairing_ticket(TOKEN)}")
            resp = conn.getresponse()
            resp.read()
            return resp.getheader("set-cookie", "").split(";")[0]
        finally:
            conn.close()

    cookie = await asyncio.to_thread(_login)
    try:
        yield hub, port, cookie
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 15)
        remote_active.set_active(None)


async def test_hub_known_version_prefetch_and_no_sessions_broadcast_storm(tmp_path: Path) -> None:
    """切空闲会话不触发 sessions 广播；knownVersion 命中返回 unchanged；

    prefetch 不订阅会话也不清除未读状态。
    """
    root = tmp_path / "work"
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    s1 = store.create(root)
    s1.append_message(_msg("user", "会话一提问"))
    s1.append_message(_msg("assistant", "会话一回答"))
    s2 = store.create(root)
    s2.append_message(_msg("user", "会话二提问"))
    s2.append_message(_msg("assistant", "会话二回答"))

    async with _serve(root, store) as (hub, port, cookie):
        origin = f"http://127.0.0.1:{port}"
        async with connect(
            f"ws://127.0.0.1:{port}/ws",
            origin=origin,  # type: ignore[arg-type]
            additional_headers={"cookie": cookie},
            proxy=None,
        ) as ws:
            b = _Browser(ws)
            snap1 = await b.call("session.open", session=s1.id)
            assert isinstance(snap1["version"], int)
            assert len(snap1["items"]) >= 2

            # 预取 s2：返回完整快照，但不把 s2 加进 client.sessions，也不广播 sessions
            b.events.clear()
            pre2 = await b.call("session.prefetch", session=s2.id)
            assert pre2["meta"]["id"] == s2.id
            assert len(pre2["items"]) >= 2
            assert not any(ev.get("type") == "sessions" for ev in b.events)

            # 带预取版本号打开 s2：命中 unchanged 快路径，不再重复传输 items，也不广播 sessions
            b.events.clear()
            fast2 = await b.call(
                "session.open", session=s2.id, knownVersion=pre2["version"], leave=s1.id
            )
            assert fast2["unchanged"] is True
            assert "items" not in fast2
            assert fast2["version"] == pre2["version"]
            assert not any(ev.get("type") == "sessions" for ev in b.events)

            # 切回 s1（带旧版本）：依然 unchanged
            fast1 = await b.call(
                "session.open", session=s1.id, knownVersion=snap1["version"], leave=s2.id
            )
            assert fast1["unchanged"] is True

            # 一旦 s1 有新消息，version 变化，旧 knownVersion 必须拿到完整新快照
            hub.views[s1.id].renderer.info("新增系统提示")
            stale1 = await b.call("session.open", session=s1.id, knownVersion=snap1["version"])
            assert "unchanged" not in stale1
            assert any("新增系统提示" in i.get("text", "") for i in stale1["items"])


async def test_hub_cold_restart_disk_snapshot_fast_path_and_lazy_hydrate(tmp_path: Path) -> None:
    """服务重启后首次打开已有会话可命中 SQLite 快照，且紧随其后的文件/条目操作顺滑等待装配。"""
    root = tmp_path / "work"
    root.mkdir()
    (root / "hello.txt").write_text("hi\n", encoding="utf-8")
    sessions_dir = tmp_path / "sessions"
    store1 = SessionStore(sessions_dir)
    s = store1.create(root)
    s.append_message(_msg("user", "读一下 hello.txt"))
    s.append_message(_msg("assistant", "好的"))

    # 第一次服务：打开一次后写入 SQLite 磁盘快照
    async with _serve(root, store1) as (_hub1, port1, cookie1):
        origin = f"http://127.0.0.1:{port1}"
        async with connect(
            f"ws://127.0.0.1:{port1}/ws",
            origin=origin,  # type: ignore[arg-type]
            additional_headers={"cookie": cookie1},
            proxy=None,
        ) as ws:
            b = _Browser(ws)
            snap = await b.call("session.open", session=s.id)
            assert snap["meta"]["id"] == s.id
        # 等待异步 SQLite 写入任务落盘
        await asyncio.sleep(0.05)

    # 模拟冷重启：全新 Hub + 全新 SessionStore
    store2 = SessionStore(sessions_dir)
    async with _serve(root, store2) as (hub2, port2, cookie2):
        assert s.id not in hub2.views
        assert hub2._try_disk_snapshot(s.id) is not None
        origin = f"http://127.0.0.1:{port2}"
        async with connect(
            f"ws://127.0.0.1:{port2}/ws",
            origin=origin,  # type: ignore[arg-type]
            additional_headers={"cookie": cookie2},
            proxy=None,
        ) as ws:
            b = _Browser(ws)
            snap2 = await b.call("session.open", session=s.id)
            assert snap2["meta"]["id"] == s.id
            assert len(snap2["items"]) >= 2
            # 紧跟着调用依赖 View 的操作（files.list）必须无缝成功
            listed = await b.call("files.list", session=s.id, path="")
            assert any(e["name"] == "hello.txt" for e in listed["entries"])


async def test_snapshot_does_not_synchronously_load_subagent_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_snapshot 生成子代理行时不得在事件循环上同步读盘加载已完成子会话。"""
    root = tmp_path / "work"
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(root)
    parent.append_message(_msg("user", "派发子代理"))
    child = store.create(root, parent_id=parent.id, root_id=parent.id, depth=1, label="sub-1")
    child.append_message(_msg("user", "子任务"))
    parent.record_subagent_result(
        child_id=child.id,
        label="sub-1",
        description="调研代码",
        status="completed",
        usage=TokenUsage(10, 5, 15),
        summary="已完成",
    )
    settings = Settings(
        api_key=SecretStr("secret-key"), base_url="http://test.example/v1", model="test-model"
    )
    hub = Hub(settings=settings, root=root, store=store)
    view = await hub._open(parent.id)

    loaded_children: list[str] = []
    orig_load = store.load

    def spy_load(sid: str) -> Session:
        if sid == child.id:
            loaded_children.append(sid)
        return orig_load(sid)

    monkeypatch.setattr(store, "load", spy_load)
    snap = hub._snapshot(view)
    assert loaded_children == []
    assert len(snap["subagents"]) == 1
    assert snap["subagents"][0]["id"] == child.id
    assert snap["subagents"][0]["lastOutput"] == "已完成"
    hub._snapshot_cache.close()

async def test_changed_context_and_price_invalidate_web_snapshot_and_metrics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同数量价格覆盖与模型窗口变化均需要重新计算已打开/冷缓存视图。"""
    from xsgent import model_catalog

    monkeypatch.setattr(model_catalog, "model_context_window", lambda *_: 256_000)
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.record_usage(TokenUsage(1000, 100, 1100), model="fake-model")
    settings = Settings(
        api_key=SecretStr("fake"),
        model="fake-model",
        model_context_profiles={"fake-model": ModelContextProfile(window_tokens=128_000)},
        pricing=(ModelPrice(model="fake-model", input_per_million=1, output_per_million=2),),
    )
    hub = Hub(settings=settings, root=tmp_path, store=store)
    view = await hub._open(session.id)
    initial = hub._snapshot(view)
    signature = hub._snapshot_settings_sig()
    assert initial["meta"]["context"]["max"] == 128_000
    assert initial["metrics"]["cost"]["total"] == pytest.approx(0.0012)

    hub.settings = settings.model_copy(update={
        "pricing": (ModelPrice(model="fake-model", input_per_million=2, output_per_million=4),),
    })
    assert hub._snapshot_settings_sig() != signature
    assert hub._metrics_payload(view)["cost"]["total"] == pytest.approx(0.0024)
    signature = hub._snapshot_settings_sig()
    hub.settings = hub.settings.model_copy(update={
        "model_context_profiles": {"fake-model": ModelContextProfile(window_tokens=160_000)},
    })
    assert hub._snapshot_settings_sig() != signature
    assert hub._snapshot(view)["meta"]["context"]["max"] == 160_000
