"""设计 0030 A4（P0-4）：请求守卫假时钟、单层重试、受控路由与 L1 事件。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from _runtime_factories import make_agent
from openai import APIConnectionError, APIStatusError
from pydantic import SecretStr

from xsgent.agent.approval import ApprovalService
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.config import RuntimePolicy, Settings
from xsgent.llm import LLM, AssistantTurn, LLMError, StreamEvent, TextDelta, TurnComplete
from xsgent.request_budget import RequestGuard, classify_error, tool_arguments_complete


class _Clock:
    def __init__(self, start: float = 100.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _settings() -> Settings:
    return Settings(
        api_key=SecretStr("sk-test"),
        base_url="https://example.test/v1",
        model="auto/gpt-6.3-astra",
    )


def test_guard_fake_clock_continuous_stream_heartbeat_and_warn() -> None:
    """连续有效流不触发无进展/不因 300s 重试；心跳不算进展；observe 只告警一次。"""
    clock = _Clock()
    guard = RequestGuard(
        mode="enforce",
        no_progress_seconds=30.0,
        attempt_budget=2,
        clock=clock,
    )
    attempt = guard.begin_attempt(route="auto/gpt-6.3-astra", now=clock())
    for _ in range(14):
        clock.advance(20)
        guard.note_progress(attempt, visible=True, chars=10, now=clock())
        assert "no_progress" not in guard.check(attempt, now=clock())
    clock.advance(21)
    guard.note_progress(attempt, visible=True, chars=10, now=clock())
    actions = guard.check(attempt, now=clock())
    assert actions == ["warn_300"]
    assert attempt.warned_300 is True
    clock.advance(1)
    assert "warn_300" not in guard.check(attempt, now=clock())

    # 心跳空转：只记录心跳，不刷新进展时间
    clock2 = _Clock()
    idle = RequestGuard(mode="enforce", no_progress_seconds=30.0, clock=clock2)
    att = idle.begin_attempt(route="r", now=clock2())
    for _ in range(4):
        clock2.advance(10)
        idle.note_heartbeat(att, now=clock2())
    assert "no_progress" in idle.check(att, now=clock2())
    assert att.max_gap_ms == 40_000

    # observe 只告警，不产生终止动作（即使配置了 no_progress）
    clock3 = _Clock()
    observe = RequestGuard(mode="observe", no_progress_seconds=10.0, clock=clock3)
    ob = observe.begin_attempt(route="r", now=clock3())
    clock3.advance(300)
    assert observe.check(ob, now=clock3()) == ["warn_300"]


def test_guard_deadline_cap_retry_rules_and_delay() -> None:
    """分支剩余期限/绝对上限/重试预算/已发内容/取消与 Retry-After 决策。"""
    clock = _Clock()
    guard = RequestGuard(
        mode="enforce",
        remaining_seconds=5.0,
        absolute_cap_seconds=3.0,
        attempt_budget=2,
        clock=clock,
        jitter=lambda: 0.0,
    )
    attempt = guard.begin_attempt(route="r", now=clock())
    clock.advance(3)
    assert "absolute_cap" in guard.check(attempt, now=clock())
    clock.advance(2)
    assert "branch_deadline" in guard.check(attempt, now=clock())
    # 预算不足直接结束；尝试已满；已发内容不可重试；取消不重试
    assert guard.can_retry(error=classify_error(429), attempts_used=2) == (
        False,
        "attempt_budget_exhausted",
    )
    assert guard.can_retry(error=classify_error(429), emitted=True)[1] == "emitted_content"
    assert guard.can_retry(error=classify_error(429), unsettled_tools=True)[1] == (
        "unsettled_effects"
    )
    assert guard.can_retry(error=classify_error(kind="user_cancel"))[1] == "user_cancel"
    assert guard.can_retry(error=classify_error(status_code=401))[1] == "non_retryable"
    assert guard.budget_allows(1.0, now=clock()) is False
    assert guard.retry_delay(7.0, 0) == 7.0
    assert guard.retry_delay(None, 0) == 0.5
    assert guard.retry_delay(None, 1) == 1.0
    assert guard.retry_delay(99.0, 0) == 30.0
    assert classify_error(429).kind == "rate_limit" and classify_error(429).retryable
    assert classify_error(503).kind == "server_error"
    assert classify_error(401).retryable is False
    assert classify_error(400).retryable is False
    assert classify_error(retryable=True).kind == "overload"
    assert classify_error(stream_drop=True).kind == "stream_drop"


def test_tool_arguments_complete() -> None:
    assert tool_arguments_complete([("read_file", '{"path": "a.py"}')]) is True
    assert tool_arguments_complete([("read_file", '{"path": "a')]) is False
    assert tool_arguments_complete([("", "{}")]) is False


def _chunk(
    content: str | None = None,
    *,
    tool_calls: list[Any] | None = None,
    finish: str | None = None,
) -> Any:
    delta = SimpleNamespace(content=content, reasoning_content=None, tool_calls=tool_calls)
    return SimpleNamespace(
        model="auto/gpt-6.3-astra",
        usage=None,
        choices=[SimpleNamespace(finish_reason=finish, delta=delta)],
    )


def _empty_chunk() -> Any:
    return SimpleNamespace(model="auto/gpt-6.3-astra", usage=None, choices=[])


class _Stream:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._gen()

    async def _gen(self) -> AsyncIterator[Any]:
        for item in self._items:
            if isinstance(item, BaseException):
                raise item
            if isinstance(item, tuple) and item and item[0] == "sleep":
                await asyncio.sleep(item[1])
                continue
            yield item

    async def close(self) -> None:
        return None


def _status_error(status: int, *, headers: dict[str, str] | None = None) -> APIStatusError:
    req = httpx2.Request("POST", "https://example.test/v1/chat/completions")
    resp = httpx2.Response(status, headers=headers or {}, request=req)
    return APIStatusError(
        f"http {status}",
        response=resp,
        body={"error": {"message": f"status {status}"}},  # type: ignore[arg-type]
    )


def _llm(create_handler: Any) -> LLM:
    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create_handler))
    )
    return LLM(_settings(), client=fake_client)  # type: ignore[arg-type]


async def test_llm_enforce_429_then_success_and_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """429 后同路由重试一次成功；遵循 Retry-After；尝试明细记录且不重复计成本。"""
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    monkeypatch.setattr("xsgent.llm.asyncio.sleep", fake_sleep)
    calls = {"n": 0}

    async def create(**_kwargs: Any) -> _Stream:
        calls["n"] += 1
        if calls["n"] == 1:
            raise _status_error(429, headers={"retry-after": "2.5"})
        return _Stream([_chunk("ok"), _chunk("", finish="stop")])

    llm = _llm(create)
    events = [
        e
        async for e in llm.stream_turn(
            [{"role": "user", "content": "hi"}],
            request_mode="enforce",
            remaining_seconds=10.0,
            attempt_budget=2,
        )
    ]
    assert calls["n"] == 2
    assert delays == [2.5]
    done = events[-1]
    assert isinstance(done, TurnComplete)
    assert done.retry_count == 1
    assert any(isinstance(e, TextDelta) for e in events)
    attempts = llm.last_attempts
    assert len(attempts) == 2
    assert attempts[0]["status"] == "error" and attempts[0]["error_kind"] == "rate_limit"
    assert attempts[0]["bottom_level_attempts"] is None
    assert attempts[1]["status"] == "ok"
    assert attempts[1]["backoff_ms"] == 2500
    assert attempts[1]["retry_layer"] == "l1"
    assert attempts[1]["ttft_ms"] is not None
    assert attempts[1]["route"] == "auto/gpt-6.3-astra"
    assert "usage" not in attempts[1]


async def test_llm_enforce_budget_insufficient_and_non_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """预算不足直接结束；鉴权错误不重试；总尝试上限 2 次。"""

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("xsgent.llm.asyncio.sleep", fake_sleep)
    calls = {"n": 0}

    async def create_429(**_kwargs: Any) -> _Stream:
        calls["n"] += 1
        raise _status_error(429, headers={"retry-after": "3"})

    llm = _llm(create_429)
    with pytest.raises(LLMError):
        [
            e
            async for e in llm.stream_turn(
                [{"role": "user", "content": "hi"}],
                request_mode="enforce",
                remaining_seconds=1.0,
                attempt_budget=2,
            )
        ]
    assert calls["n"] == 1
    assert llm.last_attempts[-1]["terminate_reason"] == "budget_insufficient"

    auth_calls = {"n": 0}

    async def create_auth(**_kwargs: Any) -> _Stream:
        auth_calls["n"] += 1
        raise _status_error(401)

    llm2 = _llm(create_auth)
    with pytest.raises(LLMError) as exc_info:
        [
            e
            async for e in llm2.stream_turn(
                [{"role": "user", "content": "hi"}],
                request_mode="enforce",
                remaining_seconds=10.0,
                attempt_budget=2,
            )
        ]
    assert auth_calls["n"] == 1
    assert exc_info.value.kind == "auth"
    assert exc_info.value.retryable is False

    # 尝试预算被钳制为 2（initial + 1 次重试）
    limit_calls = {"n": 0}

    async def create_500(**_kwargs: Any) -> _Stream:
        limit_calls["n"] += 1
        raise _status_error(503)

    llm3 = _llm(create_500)
    with pytest.raises(LLMError):
        [
            e
            async for e in llm3.stream_turn(
                [{"role": "user", "content": "hi"}],
                request_mode="enforce",
                remaining_seconds=10.0,
                attempt_budget=5,
            )
        ]
    assert limit_calls["n"] == 2


async def test_llm_enforce_emitted_error_no_retry_and_partial_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """错误后已有文字不重试并保留片段；半截工具 JSON 不得产出 TurnComplete。"""

    async def fake_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("xsgent.llm.asyncio.sleep", fake_sleep)
    calls = {"n": 0}

    async def create_partial(**_kwargs: Any) -> _Stream:
        calls["n"] += 1
        err = APIConnectionError(request=httpx2.Request("POST", "https://example.test"))
        return _Stream([_chunk("half"), err])

    llm = _llm(create_partial)
    events: list[StreamEvent] = []
    with pytest.raises(LLMError) as exc_info:
        async for event in llm.stream_turn(
            [{"role": "user", "content": "hi"}],
            request_mode="enforce",
            remaining_seconds=10.0,
            attempt_budget=2,
        ):
            events.append(event)
    assert calls["n"] == 1
    assert any(isinstance(e, TextDelta) for e in events)
    assert not any(isinstance(e, TurnComplete) for e in events)
    assert exc_info.value.partial_text == "half"
    assert llm.last_attempts[-1]["stream_visible"] is True
    assert llm.last_attempts[-1]["terminate_reason"] == "emitted_content"

    tool_calls = {"n": 0}

    async def create_half_tool(**_kwargs: Any) -> _Stream:
        tool_calls["n"] += 1
        part1 = SimpleNamespace(
            index=0,
            id="c1",
            function=SimpleNamespace(name="write_file", arguments='{"path":'),
        )
        part2 = SimpleNamespace(
            index=0,
            id=None,
            function=SimpleNamespace(name=None, arguments=' "a.txt"'),
        )
        return _Stream(
            [_chunk(tool_calls=[part1]), _chunk(tool_calls=[part2], finish="tool_calls")]
        )

    llm2 = _llm(create_half_tool)
    half_events: list[StreamEvent] = []
    with pytest.raises(LLMError) as exc2:
        async for event in llm2.stream_turn(
            [{"role": "user", "content": "hi"}],
            request_mode="enforce",
            remaining_seconds=10.0,
            attempt_budget=2,
        ):
            half_events.append(event)
    assert tool_calls["n"] == 2
    assert not any(isinstance(e, TurnComplete) for e in half_events)
    assert exc2.value.kind == "stream_drop"
    assert len(llm2.last_attempts) == 2


async def test_llm_enforce_no_progress_heartbeat_and_continuous_progress() -> None:
    """心跳空转触发无进展超时（可恢复）；持续有效流通并不被终止。"""

    class _HeartbeatStream:
        def __aiter__(self) -> AsyncIterator[Any]:
            return self._gen()

        async def _gen(self) -> AsyncIterator[Any]:
            while True:
                await asyncio.sleep(0.005)
                yield _empty_chunk()

        async def close(self) -> None:
            return None

    async def create_heartbeat(**_kwargs: Any) -> _HeartbeatStream:
        return _HeartbeatStream()

    llm = _llm(create_heartbeat)
    with pytest.raises(LLMError) as exc_info:
        [
            e
            async for e in llm.stream_turn(
                [{"role": "user", "content": "hi"}],
                request_mode="enforce",
                remaining_seconds=5.0,
                attempt_budget=2,
                no_progress_seconds=0.05,
            )
        ]
    assert exc_info.value.kind == "no_progress"
    assert exc_info.value.recoverable is True
    assert llm.last_attempts[-1]["status"] == "timeout"
    assert llm.last_attempts[-1]["stream_visible"] is False

    async def create_progress(**_kwargs: Any) -> _Stream:
        items: list[Any] = []
        for i in range(5):
            items.append(("sleep", 0.03))
            items.append(_chunk(f"p{i}"))
        items.append(_chunk("", finish="stop"))
        return _Stream(items)

    llm2 = _llm(create_progress)
    events = [
        e
        async for e in llm2.stream_turn(
            [{"role": "user", "content": "hi"}],
            request_mode="enforce",
            remaining_seconds=5.0,
            attempt_budget=2,
            no_progress_seconds=0.05,
        )
    ]
    assert isinstance(events[-1], TurnComplete)
    assert llm2.last_attempts[-1]["status"] == "ok"


async def test_llm_enforce_cancel_priority_and_observe_mode() -> None:
    """取消优先（流中与退避中立即退出）；observe 不改变结果只记录尝试。"""

    class _HangStream:
        def __aiter__(self) -> AsyncIterator[Any]:
            return self._gen()

        async def _gen(self) -> AsyncIterator[Any]:
            await asyncio.sleep(10)
            yield _chunk("late")

        async def close(self) -> None:
            return None

    async def create_hang(**_kwargs: Any) -> _HangStream:
        return _HangStream()

    llm = _llm(create_hang)
    cancel = asyncio.Event()

    async def consume() -> None:
        async for _ in llm.stream_turn(
            [{"role": "user", "content": "hi"}],
            request_mode="enforce",
            remaining_seconds=30.0,
            attempt_budget=2,
            cancel_event=cancel,
        ):
            pass

    task = asyncio.create_task(consume())
    await asyncio.sleep(0.03)
    cancel.set()
    with pytest.raises(LLMError) as exc_info:
        await asyncio.wait_for(task, timeout=1.0)
    assert exc_info.value.kind == "user_cancel"
    assert llm.last_attempts[-1]["status"] == "error"

    # 退避等待中取消立即退出
    cancel2 = asyncio.Event()

    async def create_429(**_kwargs: Any) -> _Stream:
        raise _status_error(429, headers={"retry-after": "30"})

    llm2 = _llm(create_429)

    async def consume_retry() -> None:
        async for _ in llm2.stream_turn(
            [{"role": "user", "content": "hi"}],
            request_mode="enforce",
            remaining_seconds=60.0,
            attempt_budget=2,
            cancel_event=cancel2,
        ):
            pass

    task2 = asyncio.create_task(consume_retry())
    await asyncio.sleep(0.03)
    cancel2.set()
    with pytest.raises(LLMError) as exc2:
        await asyncio.wait_for(task2, timeout=1.0)
    assert exc2.value.kind == "user_cancel"

    # observe：不改变结果（no_progress 不终止），记录尝试明细
    async def create_slow(**_kwargs: Any) -> _Stream:
        return _Stream([("sleep", 0.02), _chunk("ok"), _chunk("", finish="stop")])

    llm3 = _llm(create_slow)
    events = [
        e
        async for e in llm3.stream_turn(
            [{"role": "user", "content": "hi"}],
            request_mode="observe",
            no_progress_seconds=0.001,
        )
    ]
    assert isinstance(events[-1], TurnComplete)
    assert llm3.last_attempts and llm3.last_attempts[-1]["status"] == "ok"


class _GuardFakeLLM:
    model_name = "test-model"
    last_request_id = "req-fixed"

    def __init__(self) -> None:
        self.last_attempts: list[dict[str, Any]] = [
            {
                "request_id": "req-fixed",
                "attempt": 1,
                "route": "test-model",
                "status": "ok",
                "ttft_ms": 5,
                "max_gap_ms": 5,
                "stream_visible": True,
                "retry_layer": "l1",
                "backoff_ms": 0,
                "terminate_reason": "completed",
                "bottom_level_attempts": None,
            }
        ]
        self.kwargs: dict[str, Any] = {}

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None, **kwargs: Any
    ) -> AsyncIterator[StreamEvent]:
        self.kwargs = dict(kwargs)
        yield TurnComplete(AssistantTurn("完成"))


async def test_agent_records_llm_attempt_event_and_policy_kwargs(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """L1 按策略向 LLM 传剩余预算与模式，并把每次尝试写入 llm/attempt。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    fake = _GuardFakeLLM()
    agent = make_agent(
        llm=cast(LLM, fake),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
        policy=RuntimePolicy(
            request_guard_mode="enforce",
            request_guard_no_progress_seconds=2.0,
        ),
    )
    agent._remaining_budget_provider = lambda: 1.5
    try:
        assert await agent.run(session, "开始") == "完成"
    finally:
        await agent.aclose()
    assert fake.kwargs["request_mode"] == "enforce"
    assert fake.kwargs["remaining_seconds"] == 1.5
    assert fake.kwargs["no_progress_seconds"] == 2.0
    assert fake.kwargs["attempt_budget"] == 2
    events = store.read_events(session.id)
    attempts = [e for e in events if e["type"] == "llm/attempt"]
    assert len(attempts) == 1
    row = attempts[0]
    assert row["request_id"] == "req-fixed"
    assert row["attempt"] == 1 and row["route"] == "test-model"
    assert row["stream_visible"] is True
    assert "usage" not in row
    call = next(e for e in events if e["type"] == "llm/call")
    assert call["request_id"] == "req-fixed"
