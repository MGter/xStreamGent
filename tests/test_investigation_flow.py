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
    assert needs_auto_compaction(session, "", 1_000_000)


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
