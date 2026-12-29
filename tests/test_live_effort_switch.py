"""验证回合运行中即时切换 reasoning_effort：不排队、下一次 LLM 调用立刻生效。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from _runtime_factories import make_agent
from pydantic import BaseModel, SecretStr

from xsgent.agent.approval import ApprovalService
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry
from xsgent.config import Settings
from xsgent.llm import (
    LLM,
    AssistantTurn,
    StreamEvent,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)
from xsgent.web.hub import Hub


class _EffortTrackingLLM:
    """记录每次 stream_turn 时当前的 reasoning_effort，支持 set_reasoning_effort。"""

    api_kind = "chat_completions"
    provider_id = "test"
    model_name = "mock-model"

    def __init__(self, initial_effort: str | None, turns: list[AssistantTurn]) -> None:
        self.effort: str | None = initial_effort
        self.seen_efforts: list[str | None] = []
        self._turns = list(turns)

    def set_reasoning_effort(self, effort: str | None) -> None:
        self.effort = effort

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
        *,
        response_format: dict[str, Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.seen_efforts.append(self.effort)
        turn = self._turns.pop(0)
        if turn.content:
            yield TextDelta(turn.content)
        yield TurnComplete(
            turn=turn,
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )


def test_llm_set_reasoning_effort_updates_settings_in_place() -> None:
    settings = Settings(api_key=SecretStr("test-key"), model="gpt-5", reasoning_effort="low")
    client = LLM(settings)
    assert client._settings.reasoning_effort == "low"
    client.set_reasoning_effort("high")
    assert client._settings.reasoning_effort == "high"
    client.set_reasoning_effort(None)
    assert client._settings.reasoning_effort is None


def test_agent_switches_effort_on_next_llm_call_within_same_turn(tmp_path: Path) -> None:
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    session.set_model("mock-model")
    session.set_reasoning_effort("low")

    class _PingArgs(BaseModel):
        pass

    async def _mutate_effort(args: _PingArgs, ctx: ToolContext) -> str:
        # 模拟用户在第 1 次模型返回后、第 2 次模型请求前把思考强度切到 high
        session.set_reasoning_effort("high")
        return "ok"

    registry = ToolRegistry(tmp_path)
    registry.register(
        Tool(
            name="ping",
            description="switch effort mid-turn",
            args_model=_PingArgs,
            handler=_mutate_effort,
            read_only=True,
        )
    )

    llm = _EffortTrackingLLM(
        "low",
        [
            AssistantTurn(
                content="",
                tool_calls=[ToolCall(id="call_1", name="ping", arguments="{}")],
            ),
            AssistantTurn(content="done"),
        ],
    )
    changed_events: list[str | None] = []
    agent = make_agent(
        llm=llm,  # type: ignore[arg-type]
        registry=registry,
        approval_service=ApprovalService(session),
        model="mock-model",
        reasoning_effort="low",
        live_effort_getter=lambda s: (
            None if s.reasoning_effort in (None, "auto") else s.reasoning_effort,
            None,
        ),
        on_effort_changed=lambda eff: changed_events.append(eff),
    )

    answer = asyncio.run(agent.run(session, "test live effort switch"))
    assert answer == "done"
    assert llm.seen_efforts == ["low", "high"]
    assert changed_events == ["high"]

    assert session.path is not None
    rows = [json.loads(line) for line in session.path.read_text(encoding="utf-8").splitlines()]
    llm_events = [r for r in rows if r.get("type") == "llm/call"]
    assert [r["reasoning_effort"] for r in llm_events] == ["low", "high"]


def test_web_hub_switches_effort_immediately_while_running(tmp_path: Path) -> None:
    settings = Settings(api_key=SecretStr("test-key"), model="gpt-5", reasoning_effort="low")
    store = SessionStore(tmp_path / "sessions")
    hub = Hub(settings=settings, root=tmp_path, store=store)
    res = hub._new_view(store.create(tmp_path), root=tmp_path)
    view = res[0] if isinstance(res, tuple) else res
    view.session.set_reasoning_effort("low")

    # 模拟当前会话正在执行回合（view.running 为 True）
    async def _run() -> None:
        dummy_task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(10))
        view.task = dummy_task
        try:
            assert view.running
            await hub._dispatch_input(view, {}, "/effort high", ())
            assert view.session.reasoning_effort == "high"
            assert len(view.queue) == 0
        finally:
            dummy_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await dummy_task

    asyncio.run(_run())
