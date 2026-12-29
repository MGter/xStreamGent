"""Phase 3：持久化收件箱、turn/claim 崩溃感知与跨端恢复隔离测试。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from _runtime_factories import make_agent
from pydantic import BaseModel, SecretStr

from xsgent.agent.approval import ApprovalService
from xsgent.agent.goal import GoalStatus
from xsgent.agent.permissions import ApprovalPolicy, PermissionState, SandboxMode
from xsgent.agent.recovery import recover_interrupted_session
from xsgent.agent.session import SessionStore, TurnClaim
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry
from xsgent.app.inbox import RECOVERED_ITEM_NOTE, InboxState, InboxStore
from xsgent.config import Settings
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TextDelta, ToolCall, TurnComplete
from xsgent.paths import xsgent_home
from xsgent.tui import app as tui_app
from xsgent.tui.app import XsgentApp
from xsgent.web import hub as hub_module
from xsgent.web.hub import Client, Hub


class _ScriptedLLM:
    def __init__(self, text: str = "完成") -> None:
        self._text = text
        self.requests: list[list[Any]] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        del tools
        self.requests.append(messages)
        yield TextDelta(self._text)
        yield TurnComplete(AssistantTurn(content=self._text, tool_calls=[]))


class _TurnLLM:
    """按剧本依次产出多轮流事件（或直接抛异常）的假 LLM。"""

    def __init__(self, turns: list[list[StreamEvent] | Exception]) -> None:
        self._turns = list(turns)
        self.requests: list[list[Any]] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        del tools
        self.requests.append(messages)
        item = self._turns.pop(0)
        if isinstance(item, Exception):
            raise item
        for event in item:
            yield event


class _HangingLLM:
    """进入流式请求后挂起，供取消测试在回合中途打断。"""

    def __init__(self) -> None:
        self.entered = asyncio.Event()

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        del messages, tools
        self.entered.set()
        await asyncio.sleep(60)
        yield TextDelta("unreachable")


def _turn_events(
    text: str = "",
    *,
    tool_calls: list[ToolCall] | None = None,
) -> list[StreamEvent]:
    events: list[StreamEvent] = []
    if text:
        events.append(TextDelta(text))
    events.append(TurnComplete(AssistantTurn(content=text, tool_calls=tool_calls or [])))
    return events


def _settings() -> Settings:
    return Settings(
        api_key=SecretStr("secret-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )


def _make_hub(root: Path, store: SessionStore) -> Hub:
    return Hub(settings=_settings(), root=root, store=store)


async def _wait_idle(hub: Hub, session_id: str, timeout: float = 5.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        view = hub.views.get(session_id)
        if view is not None and not view.running:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"会话 {session_id} 未在 {timeout}s 内进入空闲态")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


async def test_normal_turn_claim_finish_pairs_by_id_and_uses_type(tmp_path: Path) -> None:
    """正常回合成对写入 turn/claim 与 turn/finish(completed)，重放后无悬空占位。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.permission = PermissionState(
        sandbox=SandboxMode.DANGER_FULL_ACCESS,
        approval=ApprovalPolicy.NEVER,
    )
    llm = _ScriptedLLM("完成")
    agent = make_agent(
        llm=cast(LLM, llm),
        registry=ToolRegistry(tmp_path, confine_to_root=False),
        approval_service=ApprovalService(session=session, responders=[]),
    )

    assert await agent.run(session, "重构 auth 模块", request_id="req-normal") == "完成"

    events = _read_jsonl(store.path_for(session.id))
    claims = [event for event in events if event.get("type") == "turn/claim"]
    finishes = [event for event in events if event.get("type") == "turn/finish"]
    assert len(claims) == 1 and len(finishes) == 1
    assert claims[0]["turn_id"].startswith("trn_")
    assert claims[0]["request_id"] == "req-normal"
    assert claims[0]["user_preview"] == "重构 auth 模块"
    assert finishes[0]["turn_id"] == claims[0]["turn_id"]
    assert finishes[0]["outcome"] == "completed"
    assert "kind" not in claims[0] and "kind" not in finishes[0]

    # claim 必须早于本轮 user 消息落盘
    claim_index = events.index(claims[0])
    user_index = next(
        index
        for index, event in enumerate(events)
        if event.get("type") == "message" and event.get("message", {}).get("role") == "user"
    )
    assert claim_index < user_index

    reloaded = SessionStore(store.directory).load(session.id)
    assert reloaded.active_turn_claim is None


async def test_dangling_claim_closes_as_interrupted_and_is_idempotent(tmp_path: Path) -> None:
    """模拟 user 落盘后、首条 assistant 前崩溃：重载识别占位，恢复写 interrupted 且幂等。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    claim = session.claim_turn(
        turn_id="trn_crash01",
        request_id="req-crash",
        user_preview="重构 auth 模块",
    )
    session.append_message({"role": "user", "content": "重构 auth 模块"})

    reloaded = SessionStore(store.directory).load(session.id)
    assert reloaded.active_turn_claim == claim
    assert isinstance(reloaded.active_turn_claim, TurnClaim)

    report = recover_interrupted_session(reloaded, persist=True, check_lease=True)
    assert report.had_dangling is True
    assert report.persisted is True
    assert report.interrupted_claim == claim
    assert reloaded.active_turn_claim is None

    events = _read_jsonl(store.path_for(session.id))
    finishes = [event for event in events if event.get("type") == "turn/finish"]
    assert len(finishes) == 1
    assert finishes[0]["turn_id"] == "trn_crash01"
    assert finishes[0]["outcome"] == "interrupted"

    again = recover_interrupted_session(reloaded, persist=True, check_lease=True)
    assert again.had_dangling is False
    assert again.interrupted_claim is None
    finishes_after = [
        e for e in _read_jsonl(store.path_for(session.id)) if e.get("type") == "turn/finish"
    ]
    assert len(finishes_after) == 1


async def test_active_lease_protects_claim_and_queued_inbox(tmp_path: Path) -> None:
    """他进程持租约时，恢复与 Web 打开都绝不闭合占位，也不把 queued 降级为 staged。"""
    root = tmp_path / "work"
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)
    session.claim_turn(turn_id="trn_live", user_preview="正在执行")
    store_observer = SessionStore(store.directory)
    inbox = InboxStore(store.directory)
    queued = inbox.enqueue(session.id, text="排队中的消息")
    before = store.path_for(session.id).read_text(encoding="utf-8")

    with store.acquire_lease(store_observer.load(session.id)):
        observer = store_observer.load(session.id)
        report = recover_interrupted_session(observer, persist=True, check_lease=True)
        assert report.persisted is False
        assert report.interrupted_claim is None
        assert observer.active_turn_claim is not None
        assert store.path_for(session.id).read_text(encoding="utf-8") == before

        hub = _make_hub(root, SessionStore(store.directory))
        client = Client()
        hub.clients.add(client)
        try:
            await hub.handle(client, "session.open", {"session": session.id})
            assert store.path_for(session.id).read_text(encoding="utf-8") == before
            items = InboxStore(store.directory).list_items(session.id)
            assert [(item.id, item.state) for item in items] == [(queued.id, InboxState.QUEUED)]
        finally:
            await hub.aclose()
            inbox.close()


async def test_recover_to_staged_marks_all_recovered_and_dedupes_claim(tmp_path: Path) -> None:
    """残留 staged/queued/claimed 全部降级为待确认恢复条，并补写/去重中断占位提示条。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    inbox = InboxStore(store.directory)
    try:
        inbox.save_staged(
            session.id,
            [SimpleNamespace(id="stg_1", text="旧暂存", attachments=())],
        )
        queued = inbox.enqueue(session.id, text="旧排队", request_id="req-q")
        claimed = inbox.enqueue(session.id, text="旧执行中")
        assert inbox.claim_next(session.id, turn_id="trn_old") is not None
        assert inbox.claim_item(session.id, claimed.id, turn_id="trn_old") is not None
        states = {item.id: item.state for item in inbox.list_items(session.id)}
        assert states[queued.id] is InboxState.CLAIMED
        assert states[claimed.id] is InboxState.CLAIMED

        claim = TurnClaim(
            turn_id="trn_crash",
            request_id="req-claim",
            user_preview="直接发送的输入",
            started_at="2026-12-26T05:00:00Z",
            pid=123,
        )
        recovered = inbox.recover_to_staged(session.id, interrupted_claim=claim)
        assert len(recovered) == 4
        assert all(item.state is InboxState.STAGED for item in recovered)
        assert all(item.origin == "recovered" for item in recovered)
        assert all(item.note == RECOVERED_ITEM_NOTE for item in recovered)
        texts = [item.text for item in recovered]
        assert "旧暂存" in texts and "旧排队" in texts and "旧执行中" in texts
        assert "直接发送的输入" in texts
        assert any(item.request_id == "req-claim" for item in recovered)
        assert any(item.id == queued.id for item in recovered)

        # 同一 claim 重复恢复不重复补条
        again = inbox.recover_to_staged(session.id, interrupted_claim=claim)
        assert len(again) == 4
    finally:
        inbox.close()


async def test_web_tui_cross_end_recovered_items_never_auto_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TUI/收件箱留下的消息重开 Web/TUI 均显示为 recovered 暂存，零自动 LLM 调用。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    root = tmp_path / "work"
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)

    seed = InboxStore(store.directory)
    seed.enqueue(session.id, text="暂存甲")
    seed.enqueue(session.id, text="入队乙")
    seed.close()

    calls: list[str] = []

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        del kwargs
        calls.append(args[1])

    monkeypatch.setattr(hub_module, "_run_agent_turn", fake_turn)
    hub = _make_hub(root, SessionStore(store.directory))
    client = Client()
    hub.clients.add(client)
    try:
        snap = await hub.handle(client, "session.open", {"session": session.id})
        assert not calls  # 打开会话绝不自动调用 LLM
        view = hub.views[session.id]
        assert [(item.text, item.origin) for item in view.staged] == [
            ("暂存甲", "recovered"),
            ("入队乙", "recovered"),
        ]
        assert snap["meta"]["staged"][0]["origin"] == "recovered"

        # 后续正常回合结束也不能自动发送恢复条
        await hub.handle(client, "input", {"session": session.id, "text": "后续回合"})
        await _wait_idle(hub, session.id)
        assert calls == ["后续回合"]
        assert [item.text for item in view.staged] == ["暂存甲", "入队乙"]
        assert all(item.origin == "recovered" for item in view.staged)
    finally:
        await hub.aclose()

    # TUI 端重开同一会话同样恢复且零自动 LLM 调用
    tui_calls: list[str] = []

    async def fake_tui_turn(*args: Any, **kwargs: Any) -> None:
        del kwargs
        tui_calls.append(args[1])

    monkeypatch.setattr(tui_app, "_run_agent_turn", fake_tui_turn)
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
        tui_view = app._view  # pyright: ignore[reportPrivateUsage]
        assert not tui_calls
        assert [(item.text, item.origin) for item in tui_view.staged] == [
            ("暂存甲", "recovered"),
            ("入队乙", "recovered"),
        ]
        assert "已中断恢复" in tui_view.staged[0].display_text()


async def test_idempotency_concurrent_and_restart(tmp_path: Path) -> None:
    """相同 request_id 并发提交只执行一次并合并结果；重启后命中磁盘缓存。"""
    inbox = InboxStore(tmp_path / "sessions")
    executions: list[str] = []

    async def submit(label: str) -> tuple[bool, dict[str, Any] | None]:
        dup, cached = await inbox.begin_idempotent("sid-1", "req-conc")
        if dup:
            return True, cached
        executions.append(label)
        await asyncio.sleep(0.05)
        result = {"ok": True, "value": label}
        inbox.commit_idempotent("sid-1", "req-conc", result)
        return False, result

    first, second = await asyncio.gather(submit("a"), submit("b"))
    assert len(executions) == 1
    assert sorted([first[0], second[0]]) == [False, True]
    assert first[1] == second[1]
    inbox.close()

    reopened = InboxStore(tmp_path / "sessions")
    try:
        dup, cached = await reopened.begin_idempotent("sid-1", "req-conc")
        assert dup is True
        assert cached == first[1]
    finally:
        reopened.close()


class _GoalNoopArgs(BaseModel):
    label: str = ""


async def test_goal_multi_round_claims_once_and_never_self_recovers(tmp_path: Path) -> None:
    """/goal 续跑多轮共用外层唯一 claim，当前回合不会被中途误恢复为 interrupted。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.permission = PermissionState(
        sandbox=SandboxMode.DANGER_FULL_ACCESS,
        approval=ApprovalPolicy.NEVER,
    )
    session.set_goal("完成两轮目标")

    async def noop(args: _GoalNoopArgs, _ctx: ToolContext) -> str:
        return f"ok:{args.label}"

    registry = ToolRegistry(tmp_path, confine_to_root=False)
    registry.register(Tool("goal_noop", "noop", _GoalNoopArgs, noop, read_only=True))
    main = _TurnLLM(
        [
            _turn_events(tool_calls=[ToolCall("g1", "goal_noop", '{"label": "a"}')]),
            _turn_events("第一轮完成"),
            _turn_events(tool_calls=[ToolCall("g2", "goal_noop", '{"label": "b"}')]),
            _turn_events("第二轮完成"),
        ]
    )
    judge = _TurnLLM(
        [
            _turn_events('{"verdict": "not_met", "reason": "还差一轮"}'),
            _turn_events('{"verdict": "met", "reason": "两轮都完成了"}'),
        ]
    )
    agent = make_agent(
        llm=cast(LLM, main),
        judge_llm=cast(LLM, judge),
        registry=registry,
        approval_service=ApprovalService(session=session, responders=[]),
    )

    answer = await agent.run(session, "推进两轮目标", request_id="req-goal")

    assert answer == "第二轮完成"
    assert session.goal is not None
    assert session.goal.status is GoalStatus.COMPLETE
    assert session.goal.rounds == 2
    events = _read_jsonl(store.path_for(session.id))
    claims = [event for event in events if event.get("type") == "turn/claim"]
    finishes = [event for event in events if event.get("type") == "turn/finish"]
    assert len(claims) == 1 and len(finishes) == 1
    assert claims[0]["turn_id"] == finishes[0]["turn_id"]
    assert claims[0]["request_id"] == "req-goal"
    assert finishes[0]["outcome"] == "completed"
    # 占位 turn_id 与本次外层回合事件（turn/started）一致
    started = [event for event in events if event.get("type") == "turn/started"]
    assert len(started) == 1 and started[0]["turn_id"] == claims[0]["turn_id"]
    # 唯一 claim 早于首轮用户消息和 /goal 续跑消息
    claim_index = events.index(claims[0])
    user_indices = [
        index
        for index, event in enumerate(events)
        if event.get("type") == "message" and event.get("message", {}).get("role") == "user"
    ]
    assert len(user_indices) == 2 and claim_index < min(user_indices)
    assert all(event["outcome"] != "interrupted" for event in finishes)
    assert SessionStore(store.directory).load(session.id).active_turn_claim is None


async def test_previous_dangling_claim_recovered_before_new_turn_claim(tmp_path: Path) -> None:
    """新回合开始前先闭合上次悬空占位（即使调用方持有会话租约），再写新占位。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.permission = PermissionState(
        sandbox=SandboxMode.DANGER_FULL_ACCESS,
        approval=ApprovalPolicy.NEVER,
    )
    session.claim_turn(turn_id="trn_old", request_id="req-old", user_preview="旧输入")
    session.append_message({"role": "user", "content": "旧输入"})
    reloaded = SessionStore(store.directory).load(session.id)
    assert reloaded.active_turn_claim is not None
    llm = _ScriptedLLM("新完成")
    notices: list[str] = []
    agent = make_agent(
        llm=cast(LLM, llm),
        registry=ToolRegistry(tmp_path, confine_to_root=False),
        approval_service=ApprovalService(session=reloaded, responders=[]),
        on_notice=notices.append,
    )

    # 真实 CLI/TUI/Web 路径：run_agent_turn 先持租约再调 Agent.run
    with store.acquire_lease(reloaded):
        assert await agent.run(reloaded, "新输入", request_id="req-new") == "新完成"

    events = _read_jsonl(store.path_for(session.id))
    claims = [event for event in events if event.get("type") == "turn/claim"]
    finishes = [event for event in events if event.get("type") == "turn/finish"]
    assert len(claims) == 2 and len(finishes) == 2
    assert claims[0]["turn_id"] == "trn_old"
    assert claims[1]["turn_id"] != "trn_old" and claims[1]["request_id"] == "req-new"
    assert finishes[0]["turn_id"] == "trn_old"
    assert finishes[0]["outcome"] == "interrupted"
    assert finishes[1]["turn_id"] == claims[1]["turn_id"]
    assert finishes[1]["outcome"] == "completed"
    assert events.index(finishes[0]) < events.index(claims[1])
    assert any("已闭合上次中断遗留的回合占位" in notice for notice in notices)
    assert SessionStore(store.directory).load(session.id).active_turn_claim is None


async def test_turn_claim_replay_requires_strict_turn_id_and_finish_is_idempotent(
    tmp_path: Path,
) -> None:
    """重放与 finish_turn 均只认精确 turn_id：缺失/错配不会清空占位，重复收尾不重复落盘。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    claim = session.claim_turn(turn_id="trn_strict", request_id="req-s", user_preview="严格匹配")
    store.append_event(
        session.id, {"type": "turn/finish", "turn_id": "trn_other", "outcome": "completed"}
    )
    store.append_event(session.id, {"type": "turn/finish", "outcome": "completed"})

    reloaded = SessionStore(store.directory).load(session.id)
    assert reloaded.active_turn_claim == claim

    reloaded.finish_turn("trn_other", outcome="completed")
    assert reloaded.active_turn_claim == claim
    finishes_before = [
        event
        for event in _read_jsonl(store.path_for(session.id))
        if event.get("type") == "turn/finish"
    ]
    assert len(finishes_before) == 2

    reloaded.finish_turn(claim.turn_id, outcome="completed")
    reloaded.finish_turn(claim.turn_id, outcome="failed")
    assert reloaded.active_turn_claim is None
    finishes_after = [
        event
        for event in _read_jsonl(store.path_for(session.id))
        if event.get("type") == "turn/finish"
    ]
    assert len(finishes_after) == 3
    assert finishes_after[-1]["turn_id"] == claim.turn_id
    assert finishes_after[-1]["outcome"] == "completed"
    assert SessionStore(store.directory).load(session.id).active_turn_claim is None


async def test_turn_claim_preview_redacts_secrets_and_truncates(tmp_path: Path) -> None:
    """user_preview 落盘与重放前先压缩空白、脱敏常见凭据并截断到 200 字。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    raw = (
        "部署\n token=secret123 Bearer abcdefgh12345678 "
        "sk-1234567890abcdef ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
    )
    claim = session.claim_turn(turn_id="trn_secret", request_id="req-sec", user_preview=raw)

    for secret in (
        "secret123",
        "abcdefgh12345678",
        "sk-1234567890abcdef",
        "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ012345",
    ):
        assert secret not in claim.user_preview
    assert "\n" not in claim.user_preview
    assert "***" in claim.user_preview
    assert len(claim.user_preview) <= 200
    event = next(
        event
        for event in _read_jsonl(store.path_for(session.id))
        if event.get("type") == "turn/claim"
    )
    assert event["user_preview"] == claim.user_preview
    reloaded = SessionStore(store.directory).load(session.id)
    assert reloaded.active_turn_claim is not None
    assert reloaded.active_turn_claim.user_preview == claim.user_preview

    long_claim = session.claim_turn(turn_id="trn_long", user_preview="x" * 300)
    assert len(long_claim.user_preview) == 200


async def test_cancelled_turn_closes_claim_as_cancelled(tmp_path: Path) -> None:
    """回合中途被取消时，外层 claim 仍闭合为 turn/finish(cancelled)。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.permission = PermissionState(
        sandbox=SandboxMode.DANGER_FULL_ACCESS,
        approval=ApprovalPolicy.NEVER,
    )
    llm = _HangingLLM()
    agent = make_agent(
        llm=cast(LLM, llm),
        registry=ToolRegistry(tmp_path, confine_to_root=False),
        approval_service=ApprovalService(session=session, responders=[]),
    )

    task = asyncio.create_task(agent.run(session, "取消我", request_id="req-cancel"))
    await llm.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    events = _read_jsonl(store.path_for(session.id))
    claims = [event for event in events if event.get("type") == "turn/claim"]
    finishes = [event for event in events if event.get("type") == "turn/finish"]
    assert len(claims) == 1 and len(finishes) == 1
    assert claims[0]["request_id"] == "req-cancel"
    assert finishes[0]["turn_id"] == claims[0]["turn_id"]
    assert finishes[0]["outcome"] == "cancelled"
    assert SessionStore(store.directory).load(session.id).active_turn_claim is None


async def test_failed_turn_closes_claim_as_failed(tmp_path: Path) -> None:
    """模型/回合异常时，外层 claim 闭合为 turn/finish(failed)。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.permission = PermissionState(
        sandbox=SandboxMode.DANGER_FULL_ACCESS,
        approval=ApprovalPolicy.NEVER,
    )
    agent = make_agent(
        llm=cast(LLM, _TurnLLM([RuntimeError("boom")])),
        registry=ToolRegistry(tmp_path, confine_to_root=False),
        approval_service=ApprovalService(session=session, responders=[]),
    )

    with pytest.raises(RuntimeError, match="boom"):
        await agent.run(session, "失败我", request_id="req-fail")

    events = _read_jsonl(store.path_for(session.id))
    claims = [event for event in events if event.get("type") == "turn/claim"]
    finishes = [event for event in events if event.get("type") == "turn/finish"]
    assert len(claims) == 1 and len(finishes) == 1
    assert claims[0]["request_id"] == "req-fail"
    assert finishes[0]["turn_id"] == claims[0]["turn_id"]
    assert finishes[0]["outcome"] == "failed"
    assert SessionStore(store.directory).load(session.id).active_turn_claim is None


async def test_lease_blocks_in_memory_recovery_too(tmp_path: Path) -> None:
    """活跃租约下即使 persist=False 也不改动只读观察者内存中的占位与消息。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.claim_turn(turn_id="trn_live_mem", user_preview="运行中")
    observer = SessionStore(store.directory).load(session.id)
    messages_before = list(observer.messages)

    with store.acquire_lease(store.load(session.id)):
        report = recover_interrupted_session(observer, persist=False, check_lease=True)
        assert report.had_dangling is True
        assert report.persisted is False
        assert report.interrupted_claim is None
        assert observer.active_turn_claim is not None
        assert observer.messages == messages_before


async def test_legacy_staged_and_idempotency_databases_migrate(tmp_path: Path) -> None:
    """首次初始化 InboxStore 时无损迁移旧版 web-staged 与未过期幂等库，旧库保留。"""
    from xsgent.web.idempotency import InputIdempotencyStore
    from xsgent.web.staged_store import WebStagedStore

    sessions_dir = tmp_path / "sessions"
    legacy_staged = WebStagedStore(sessions_dir)
    legacy_staged.save(
        "sid-legacy",
        [
            SimpleNamespace(id="stg_1", text="旧版暂存一", attachments=()),
            SimpleNamespace(id="stg_2", text="旧版暂存二", attachments=()),
        ],
    )
    legacy_staged.close()
    legacy_idem = InputIdempotencyStore(sessions_dir)
    await legacy_idem.begin("sid-legacy", "req-old")
    legacy_idem.commit("sid-legacy", "req-old", {"staged": {"id": "stg_1"}})
    legacy_idem.close()

    inbox = InboxStore(sessions_dir)
    try:
        items = inbox.list_items("sid-legacy", states=[InboxState.STAGED])
        assert [item.text for item in items] == ["旧版暂存一", "旧版暂存二"]
        assert [item.id for item in items] == ["stg_1", "stg_2"]
        dup, cached = await inbox.begin_idempotent("sid-legacy", "req-old")
        assert dup is True and cached == {"staged": {"id": "stg_1"}}
    finally:
        inbox.close()

    cache_dir = xsgent_home() / "cache"
    assert any(path.name.startswith("web-staged-") for path in cache_dir.glob("*.sqlite3"))
    assert any(path.name.startswith("web-idempotency-") for path in cache_dir.glob("*.sqlite3"))
