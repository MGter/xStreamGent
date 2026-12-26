"""Phase 3 收件箱/恢复修复的独立回归测试。

覆盖：暂存元数据保留、幂等清理与并发中止、旧库只读迁移只执行一次、
兼容薄包装仍可用、TUI/CLI 租约保护与恢复条不随普通回合自动发送。
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr
from rich.console import Console

from xsgent import cli
from xsgent.agent.recovery import RecoveryReport
from xsgent.agent.session import SessionBusyError, SessionStore
from xsgent.app.inbox import RECOVERED_ITEM_NOTE, InboxState, InboxStore
from xsgent.config import Settings
from xsgent.paths import xsgent_home
from xsgent.tui import app as tui_app
from xsgent.tui.app import XsgentApp
from xsgent.tui.widgets import PromptInput
from xsgent.web.idempotency import InputIdempotencyStore
from xsgent.web.staged_store import StagedRecord, WebStagedStore, max_staged_seq


def _settings() -> Settings:
    return Settings(
        api_key=SecretStr("secret-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )


def _digest(sessions_dir: Path) -> str:
    return hashlib.sha256(os.fsencode(str(sessions_dir))).hexdigest()[:16]


async def _until(pilot: Any, predicate: Any, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return
        await pilot.pause(0.02)
    raise AssertionError("条件在超时前没有满足")


async def test_save_staged_preserves_recovered_origin_and_note(tmp_path: Path) -> None:
    """再次整表保存未显式带 origin/note 的条目时，不能抹掉已有恢复标记。"""
    inbox = InboxStore(tmp_path / "sessions")
    try:
        inbox.save_staged(
            "sid-1",
            [
                {
                    "id": "stg_1",
                    "text": "恢复条",
                    "origin": "recovered",
                    "note": RECOVERED_ITEM_NOTE,
                    "request_id": "req-1",
                }
            ],
        )
        inbox.save_staged("sid-1", [{"id": "stg_1", "text": "恢复条"}])
        items = inbox.list_items("sid-1", states=[InboxState.STAGED])
        assert len(items) == 1
        assert items[0].origin == "recovered"
        assert items[0].note == RECOVERED_ITEM_NOTE
        assert items[0].request_id == "req-1"
        assert inbox.list_items("sid-1", states=[]) == []
    finally:
        inbox.close()


async def test_abort_idempotent_wakes_waiters_and_delete_session_clears_memory(
    tmp_path: Path,
) -> None:
    """abort 唤醒并发等待者重新竞争执行权；delete_session 清理内存与磁盘幂等缓存。"""
    inbox = InboxStore(tmp_path / "sessions")
    try:
        first_dup, first_cached = await inbox.begin_idempotent("sid-1", "req-abort")
        assert first_dup is False and first_cached is None

        async def wait_for_it() -> tuple[bool, dict[str, Any] | None]:
            return await inbox.begin_idempotent("sid-1", "req-abort")

        waiter = asyncio.create_task(wait_for_it())
        await asyncio.sleep(0)
        inbox.abort_idempotent("sid-1", "req-abort")
        second_dup, second_cached = await waiter
        assert second_dup is False and second_cached is None

        inbox.commit_idempotent("sid-1", "req-abort", {"ok": True})
        dup, cached = await inbox.begin_idempotent("sid-1", "req-abort")
        assert dup is True and cached == {"ok": True}

        inbox.delete_session("sid-1")
        after_delete = await inbox.begin_idempotent("sid-1", "req-abort")
        assert after_delete == (False, None)
        inbox.abort_idempotent("sid-1", "req-abort")
    finally:
        inbox.close()


async def test_idempotency_ttl_expiry(tmp_path: Path) -> None:
    """过期幂等记录（内存与磁盘）重新视为新请求。"""
    inbox = InboxStore(tmp_path / "sessions", ttl_seconds=0.05)
    try:
        assert await inbox.begin_idempotent("sid-ttl", "req-ttl") == (False, None)
        inbox.commit_idempotent("sid-ttl", "req-ttl", {"v": 1})
        await asyncio.sleep(0.08)
        assert await inbox.begin_idempotent("sid-ttl", "req-ttl") == (False, None)
        inbox.abort_idempotent("sid-ttl", "req-ttl")
    finally:
        inbox.close()


async def test_old_schema_legacy_migration_only_runs_once(tmp_path: Path) -> None:
    """旧版 staged_messages 原始库可迁移，但用户删除后重启不会再次从旧库复活。"""
    sessions_dir = tmp_path / "sessions"
    cache_dir = xsgent_home() / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    digest = _digest(sessions_dir)

    staged_old = cache_dir / f"web-staged-{digest}.sqlite3"
    conn = sqlite3.connect(staged_old)
    conn.execute(
        """
        CREATE TABLE staged_messages (
            session_id TEXT PRIMARY KEY,
            payload_json TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    payload = json.dumps(
        [{"id": "stg_9", "text": "旧库暂存", "attachments": []}], ensure_ascii=False
    )
    conn.execute(
        "INSERT INTO staged_messages (session_id, payload_json, updated_at) VALUES (?, ?, ?)",
        ("sid-old", payload, 100.0),
    )
    conn.commit()
    conn.close()

    idem_old = cache_dir / f"web-idempotency-{digest}.sqlite3"
    conn = sqlite3.connect(idem_old)
    conn.execute(
        """
        CREATE TABLE input_idempotency (
            session_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            result_json TEXT NOT NULL,
            created_at REAL NOT NULL,
            PRIMARY KEY (session_id, request_id)
        )
        """
    )
    conn.execute(
        "INSERT INTO input_idempotency VALUES (?, ?, ?, ?)",
        ("sid-old", "req-old", json.dumps({"cached": True}), 4102444800.0),
    )
    conn.commit()
    conn.close()

    first = InboxStore(sessions_dir)
    try:
        items = first.list_items("sid-old", states=[InboxState.STAGED])
        assert [(item.id, item.text) for item in items] == [("stg_9", "旧库暂存")]
        dup, cached = await first.begin_idempotent("sid-old", "req-old")
        assert dup is True and cached == {"cached": True}
        first.remove("sid-old", "stg_9")
        first.delete_session("sid-old")
    finally:
        first.close()

    reopened = InboxStore(sessions_dir)
    try:
        assert reopened.list_items("sid-old", states=[InboxState.STAGED]) == []
        assert await reopened.begin_idempotent("sid-old", "req-old") == (False, None)
        reopened.abort_idempotent("sid-old", "req-old")
    finally:
        reopened.close()


async def test_web_compat_wrappers_reuse_inbox_store_and_keep_legacy_paths(
    tmp_path: Path,
) -> None:
    """WebStagedStore / InputIdempotencyStore 为薄包装，旧库文件仍可被 InboxStore 迁移。"""
    sessions_dir = tmp_path / "sessions"
    legacy = WebStagedStore(sessions_dir)
    legacy.save(
        "sid-web",
        [
            SimpleNamespace(
                id="stg_2",
                text="包装暂存",
                attachments=(),
            )
        ],
    )
    legacy.close()
    cache_dir = xsgent_home() / "cache"
    assert any(path.name.startswith("web-staged-") for path in cache_dir.glob("*.sqlite3"))

    inbox = InboxStore(sessions_dir)
    try:
        items = inbox.list_items("sid-web", states=[InboxState.STAGED])
        assert [(item.id, item.text) for item in items] == [("stg_2", "包装暂存")]
    finally:
        inbox.close()

    wrapper = WebStagedStore(sessions_dir)
    try:
        assert wrapper.load("sid-web") == [StagedRecord(id="stg_2", text="包装暂存")]
        assert wrapper.load_summary("sid-web") == [{"id": "stg_2", "text": "包装暂存"}]
        wrapper.delete("sid-web")
        assert wrapper.load("sid-web") == []
    finally:
        wrapper.close()
    assert max_staged_seq([SimpleNamespace(id="stg_4")]) == 4

    legacy_idem = InputIdempotencyStore(sessions_dir)
    assert await legacy_idem.begin("sid-web", "req-web") == (False, None)
    legacy_idem.commit("sid-web", "req-web", {"ok": 1})
    legacy_idem.close()
    assert any(path.name.startswith("web-idempotency-") for path in cache_dir.glob("*.sqlite3"))

    reopened = InputIdempotencyStore(sessions_dir)
    try:
        assert await reopened.begin("sid-web", "req-web") == (True, {"ok": 1})
    finally:
        reopened.close()


async def test_tui_recovered_staged_never_auto_sends_after_normal_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TUI 恢复条不随普通回合自动发送；用户新暂存条仍可自动发送且保留恢复标记。"""
    root = tmp_path / "work"
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)

    seed = InboxStore(store.directory)
    seed.enqueue(session.id, text="暂存甲")
    seed.enqueue(session.id, text="入队乙")
    seed.close()

    calls: list[str] = []
    gates = {"后续回合": asyncio.Event()}

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        del kwargs
        question = str(args[1])
        calls.append(question)
        gate = gates.get(question)
        if gate is not None:
            await gate.wait()

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_turn)
    app = XsgentApp(
        settings=_settings(),
        root=root,
        store=SessionStore(store.directory),
        session=SessionStore(store.directory).load(session.id),
        resumed=False,
        provider=None,
    )
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        view = app._view  # pyright: ignore[reportPrivateUsage]
        assert [(item.text, item.origin) for item in view.staged] == [
            ("暂存甲", "recovered"),
            ("入队乙", "recovered"),
        ]
        prompt = app.query_one("#prompt", PromptInput)
        prompt.value = "后续回合"
        await pilot.press("enter")
        await _until(pilot, lambda: "后续回合" in calls)

        # 运行中用户新暂存一条：本轮结束后只自动发送它，不自动发送恢复条
        prompt.value = "用户暂存"
        await pilot.press("enter")
        await pilot.pause()
        assert [(item.text, item.origin) for item in view.staged] == [
            ("暂存甲", "recovered"),
            ("入队乙", "recovered"),
            ("用户暂存", "user"),
        ]
        gates["后续回合"].set()
        await _until(pilot, lambda: calls == ["后续回合", "用户暂存"] and not app._busy)
        await pilot.pause()
        assert [(item.text, item.origin) for item in view.staged] == [
            ("暂存甲", "recovered"),
            ("入队乙", "recovered"),
        ]
        assert all(item.note == RECOVERED_ITEM_NOTE for item in view.staged)

    persisted = InboxStore(store.directory)
    try:
        items = persisted.list_items(session.id, states=[InboxState.STAGED])
        assert [(item.text, item.origin) for item in items] == [
            ("暂存甲", "recovered"),
            ("入队乙", "recovered"),
        ]
    finally:
        persisted.close()


async def test_tui_respects_active_lease_and_busy_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """活跃租约或获取租约被拒（SessionBusyError）时，TUI 不恢复、不降级 queued。"""
    root = tmp_path / "work"
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)
    session.claim_turn(turn_id="trn_live", user_preview="正在执行")
    inbox = InboxStore(store.directory)
    queued = inbox.enqueue(session.id, text="排队中")
    inbox.close()
    before = store.path_for(session.id).read_text(encoding="utf-8")

    observer = SessionStore(store.directory)
    with store.acquire_lease(observer.load(session.id)):
        leased_app = XsgentApp(
            settings=_settings(),
            root=root,
            store=observer,
            session=observer.load(session.id),
            resumed=False,
            provider=None,
        )
        async with leased_app.run_test(size=(120, 34)) as pilot:
            await pilot.pause()
            assert leased_app._view.staged == []  # pyright: ignore[reportPrivateUsage]
        assert store.path_for(session.id).read_text(encoding="utf-8") == before
        check = InboxStore(store.directory)
        try:
            items = check.list_items(session.id)
            assert [(item.id, item.state) for item in items] == [(queued.id, InboxState.QUEUED)]
        finally:
            check.close()

    # 模拟竞争锁：acquire_lease 抛 SessionBusyError 时完全不调用恢复与降级
    recovery_calls: list[str] = []

    def fake_recovery(*args: Any, **kwargs: Any) -> RecoveryReport:
        del args, kwargs
        recovery_calls.append("recover")
        return RecoveryReport(
            repaired_call_ids=(),
            unknown_call_ids=(),
            had_dangling=True,
            persisted=True,
            interrupted_claim=None,
        )

    def busy_acquire(self: SessionStore, session: Any, activity: str = "回合") -> Any:
        del self, session, activity
        raise SessionBusyError("竞争锁")

    monkeypatch.setattr(tui_app, "recover_interrupted_session", fake_recovery)
    monkeypatch.setattr(SessionStore, "acquire_lease", busy_acquire)
    blocked_app = XsgentApp(
        settings=_settings(),
        root=root,
        store=SessionStore(store.directory),
        session=SessionStore(store.directory).load(session.id),
        resumed=False,
        provider=None,
    )
    async with blocked_app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        assert blocked_app._view.staged == []  # pyright: ignore[reportPrivateUsage]
    assert recovery_calls == []
    assert store.path_for(session.id).read_text(encoding="utf-8") == before
    check = InboxStore(store.directory)
    try:
        items = check.list_items(session.id)
        assert [(item.id, item.state) for item in items] == [(queued.id, InboxState.QUEUED)]
    finally:
        check.close()


def _run_cli_start(
    monkeypatch: pytest.MonkeyPatch,
    store: SessionStore,
    session: Any,
    root: Path,
) -> tuple[str, list[str]]:
    seen: list[str] = []

    def fake_loop(*args: Any, **kwargs: Any) -> None:
        del args, kwargs
        seen.append("loop")

    class _FakeExtensions:
        @staticmethod
        def create(settings: Settings, cwd: Path) -> None:
            del settings, cwd
            return None

    monkeypatch.setattr(cli, "_chat_loop", fake_loop)
    monkeypatch.setattr(cli, "workspace_provider", lambda: None)
    monkeypatch.setattr(cli, "ExtensionRuntime", _FakeExtensions)
    stream = io.StringIO()
    console = Console(file=stream, width=100, force_terminal=False, color_system=None)
    cli._start_chat(  # pyright: ignore[reportPrivateUsage]
        _settings(),
        root,
        store,
        session,
        console,
        resumed=False,
        status_enabled=False,
    )
    return stream.getvalue(), seen


async def test_cli_recovers_to_staged_without_sending_and_respects_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI 启动只把残留消息恢复为待确认暂存并提示；持租约时绝不改写会话或降级队列。"""
    root = tmp_path / "work"
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)
    inbox = InboxStore(store.directory)
    inbox.enqueue(session.id, text="暂存甲")
    inbox.enqueue(session.id, text="入队乙")
    inbox.close()

    output, seen = _run_cli_start(monkeypatch, store, store.load(session.id), root)
    assert seen == ["loop"]
    assert "待确认的暂存/中断恢复消息" in output
    check = InboxStore(store.directory)
    try:
        items = check.list_items(session.id, states=[InboxState.STAGED])
        assert [(item.text, item.origin) for item in items] == [
            ("暂存甲", "recovered"),
            ("入队乙", "recovered"),
        ]
    finally:
        check.close()

    lease_session = store.create(root)
    lease_session.claim_turn(turn_id="trn_cli_live", user_preview="正在执行")
    seed = InboxStore(store.directory)
    queued = seed.enqueue(lease_session.id, text="CLI 排队")
    seed.close()
    before = store.path_for(lease_session.id).read_text(encoding="utf-8")
    observer = SessionStore(store.directory)
    with store.acquire_lease(observer.load(lease_session.id)):
        leased_output, _ = _run_cli_start(
            monkeypatch, observer, observer.load(lease_session.id), root
        )
        assert "待确认的暂存/中断恢复消息" not in leased_output
        assert store.path_for(lease_session.id).read_text(encoding="utf-8") == before
        check = InboxStore(store.directory)
        try:
            items = check.list_items(lease_session.id)
            assert [(item.id, item.state) for item in items] == [(queued.id, InboxState.QUEUED)]
        finally:
            check.close()
