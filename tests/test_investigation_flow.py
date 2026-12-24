from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from xsgent.agent.board import TaskBoard
from xsgent.agent.compaction import needs_auto_compaction
from xsgent.agent.loop import compose_system_prompt
from xsgent.agent.session import Session
from xsgent.agent.swarm import SwarmRuntime
from xsgent.agent.tools import build_default_registry


def test_filtered_prompt(tmp_path: Path) -> None:
    session = Session(id="child", created_at="now", cwd=str(tmp_path))
    registry = build_default_registry(tmp_path).fork(include=lambda t: t.read_only)
    prompt = compose_system_prompt(session, registry, environment="test").split("# Extensions")[0]
    assert "data_analyze" in prompt and "stats(" in prompt
    assert "run_command" not in prompt.split("# Answering")[0]


def test_stage_compaction(tmp_path: Path) -> None:
    session = Session(id="child", created_at="now", cwd=str(tmp_path))
    calls: list[Any] = [
        {"id": "x", "type": "function", "function": {"name": "grep", "arguments": "{}"}}
    ]
    for _ in range(8):
        session.append_message({"role": "assistant", "tool_calls": calls})
        session.append_message({"role": "tool", "tool_call_id": "x", "content": "文" * 13000})
    # ~104K tokens：在 200K 窗口（下限 96K/160K）非边界不触发；在 1M 窗口（350K/500K）不打断缓存
    assert not needs_auto_compaction(session, "", 200_000)
    assert not needs_auto_compaction(session, "", 1_000_000)
    session.append_message(
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "y",
                    "type": "function",
                    "function": {"name": "data_analyze", "arguments": "{}"},
                }
            ],
        }
    )
    session.append_message({"role": "tool", "tool_call_id": "y", "content": "结果"})
    assert needs_auto_compaction(session, "", 200_000)
    assert not needs_auto_compaction(session, "", 1_000_000)

    # 1M 窗口下超过 35%（350K）但低于 50%（500K）：非边界不触发，阶段边界触发
    big = Session(id="big", created_at="now", cwd=str(tmp_path))
    for _ in range(8):
        big.append_message({"role": "assistant", "tool_calls": calls})
        big.append_message({"role": "tool", "tool_call_id": "x", "content": "文" * 45000})
    assert not needs_auto_compaction(big, "", 1_000_000)
    big.append_message(
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "y",
                    "type": "function",
                    "function": {"name": "data_analyze", "arguments": "{}"},
                }
            ],
        }
    )
    big.append_message({"role": "tool", "tool_call_id": "y", "content": "结果"})
    assert needs_auto_compaction(big, "", 1_000_000)


async def test_shared_facts_and_filtered_wait(tmp_path: Path) -> None:
    started = asyncio.Event()
    finish = asyncio.Event()
    prompts: list[str] = []

    class Agent:
        async def run(self, session: Session, prompt: str) -> str:
            prompts.append(prompt)
            started.set()
            await finish.wait()
            return "完成"

        async def aclose(self) -> None:
            pass

    async def factory(*args: Any) -> tuple[Any, Session]:
        return Agent(), Session(id="child", created_at="now", cwd=str(tmp_path))

    registry = build_default_registry(tmp_path)
    board = TaskBoard()
    runtime = SwarmRuntime(board=board, registry=registry, experts={}, factory=factory)
    tools = registry.fork(extra=runtime.coordinator_tools())
    try:
        for value in ("old", "new"):
            await tools.execute(
                "board_post", json.dumps(dict(fact_key="inventory", source="data.csv", text=value))
            )
        facts = await tools.execute("board_read", '{"facts_only":true}')
        assert "new" in facts and "old" not in facts
        await board.create("audit")
        await runtime.spawn("audit", None, None)
        await asyncio.wait_for(started.wait(), 2)
        assert facts in prompts[0]
        waiter = asyncio.create_task(tools.execute("swarm_wait", '{"timeout_seconds":5}'))
        await asyncio.sleep(0)
        await board.post("audit", "普通讨论")
        await asyncio.sleep(0.02)
        assert not waiter.done()
        await board.post("audit", "@coordinator 需要帮助")
        assert "需要帮助" in await asyncio.wait_for(waiter, 1)
    finally:
        finish.set()
        await runtime.close()


async def test_tool_call_delta_splits_reasoning_and_generation_ms(tmp_path: Path) -> None:
    from typing import cast

    from xsgent.agent.loop import Agent
    from xsgent.llm import (
        LLM,
        AssistantTurn,
        ReasoningDelta,
        TokenUsage,
        ToolCall,
        ToolCallDelta,
        TurnComplete,
    )

    class StreamLLM:
        model_name = "test-model"

        async def stream_turn(self, messages: list[Any], tools: list[Any] | None = None) -> Any:
            if len(messages) == 2:
                yield ReasoningDelta("thinking")
                await asyncio.sleep(0.03)
                yield ToolCallDelta(0)
                await asyncio.sleep(0.03)
                yield TurnComplete(
                    AssistantTurn(
                        "",
                        [ToolCall("c1", "glob", '{"pattern": "*"}')],
                        reasoning="thinking",
                    ),
                    TokenUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
                )
            else:
                yield TurnComplete(
                    AssistantTurn("done"),
                    TokenUsage(prompt_tokens=120, completion_tokens=10, total_tokens=130),
                )

    from xsgent.agent.approval import ApprovalService
    from xsgent.agent.session import SessionStore

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    agent = Agent(
        llm=cast(LLM, StreamLLM()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
    )
    await agent.run(session, "check")
    assert session.path is not None
    events = [json.loads(line) for line in session.path.read_text("utf-8").splitlines()]
    llm_events = [e for e in events if e.get("type") == "llm/call"]
    assert llm_events
    first = llm_events[0]
    assert first["reasoning_ms"] >= 15
    assert first["generation_ms"] >= 15
