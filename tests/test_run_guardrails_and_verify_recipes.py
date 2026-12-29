"""Tests for P1-3: xsgent run guardrails (--max-turns, --max-budget-usd) & .xsgent/verify.json."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from _runtime_factories import make_agent
from pydantic import BaseModel

from xsgent.agent.approval import ApprovalService
from xsgent.agent.loop import AgentError
from xsgent.agent.scheduler import ScheduleTask
from xsgent.agent.session import Session
from xsgent.agent.tools import Tool, ToolRegistry
from xsgent.agent.verification.recipes import (
    VerifyRecipe,
    format_recipes_prompt_hint,
    infer_recipe_from_command,
    is_recipe_trusted,
    load_verify_recipes,
    match_verify_recipes,
    save_verify_recipe,
    trust_recipe,
)
from xsgent.config import ModelPrice
from xsgent.llm import AssistantTurn, StreamEvent, TokenUsage, ToolCall, TurnComplete


class _EchoArgs(BaseModel):
    msg: str


class _LoopingLLM:
    """Fake LLM that always emits a tool call with predictable token usage."""

    def __init__(self, *, prompt_tokens: int = 10000, completion_tokens: int = 5000) -> None:
        self.calls = 0
        self.prompt_tokens = prompt_tokens
        self.completion_tokens = completion_tokens

    async def stream_turn(self, messages, tools=None) -> AsyncIterator[StreamEvent]:
        del messages, tools
        self.calls += 1
        tc = ToolCall(id=f"c{self.calls}", name="echo", arguments='{"msg": "hi"}')
        usage = TokenUsage(
            prompt_tokens=self.prompt_tokens,
            completion_tokens=self.completion_tokens,
            total_tokens=self.prompt_tokens + self.completion_tokens,
        )
        yield TurnComplete(AssistantTurn(content="", tool_calls=[tc]), usage=usage)


@pytest.mark.asyncio
async def test_agent_budget_exceeded_stops_gracefully(tmp_path: Path) -> None:
    session = Session(id="s_budget", cwd=str(tmp_path), created_at="2026-12-28T00:00:00Z")
    registry = ToolRegistry(root=tmp_path)

    async def _echo(args: _EchoArgs, ctx) -> str:
        del ctx
        return args.msg

    registry.register(Tool(name="echo", description="echo", args_model=_EchoArgs, handler=_echo))
    # $10 / 1M input + $20 / 1M output -> 10k in ($0.10) + 5k out ($0.10) = $0.20 per step
    price = ModelPrice(model="fake", input_per_million=10.0, output_per_million=20.0)
    llm = _LoopingLLM(prompt_tokens=10_000, completion_tokens=5_000)

    agent = make_agent(
        llm=llm,  # type: ignore[arg-type]
        registry=registry,
        approval_service=ApprovalService(session),
        max_turns=10,
        max_budget_usd=0.15,
        model_price=price,
    )
    with pytest.raises(AgentError) as exc_info:
        await agent.run(session, "loop forever")
    assert exc_info.value.error_code == "BUDGET_EXCEEDED"
    assert llm.calls == 1


@pytest.mark.asyncio
async def test_agent_max_turns_override(tmp_path: Path) -> None:
    session = Session(id="s_turns", cwd=str(tmp_path), created_at="2026-12-28T00:00:00Z")
    registry = ToolRegistry(root=tmp_path)

    async def _echo(args: _EchoArgs, ctx) -> str:
        del ctx
        return args.msg

    registry.register(Tool(name="echo", description="echo", args_model=_EchoArgs, handler=_echo))
    llm = _LoopingLLM()
    agent = make_agent(
        llm=llm,  # type: ignore[arg-type]
        registry=registry,
        approval_service=ApprovalService(session),
        max_turns=2,
    )
    with pytest.raises(AgentError) as exc_info:
        await agent.run(session, "loop")
    assert exc_info.value.error_code == "MAX_TURNS"
    assert llm.calls == 2


def test_schedule_task_guardrail_fields() -> None:
    task = ScheduleTask(name="nightly", prompt="run checks", max_turns=12, max_budget_usd=0.5)
    assert task.max_turns == 12
    assert task.max_budget_usd == 0.5


def test_verify_recipes_load_match_trust_and_save(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    repo.mkdir()

    r1 = VerifyRecipe(
        id="cpp-libts-util",
        description="libts_util 增量编译",
        paths=("mediatransform/Baselib/libts_util/**",),
        command="make -C mediatransform/Baselib/libts_util/build -j2",
    )
    r2 = VerifyRecipe(
        id="repo-check",
        description="全仓库检查",
        paths=(),
        command="git diff --check",
    )
    save_verify_recipe(repo, r1)
    save_verify_recipe(repo, r2)

    loaded = load_verify_recipes(repo)
    assert {r.id for r in loaded} == {"cpp-libts-util", "repo-check"}

    # Path matching: C++ file hits both r1 and r2; unrelated file hits only r2
    m_cpp = match_verify_recipes(
        loaded, ["mediatransform/Baselib/libts_util/src/pmt.cpp"], root=repo
    )
    assert {r.id for r in m_cpp} == {"cpp-libts-util", "repo-check"}

    m_other = match_verify_recipes(loaded, ["docs/readme.md"], root=repo)
    assert [r.id for r in m_other] == ["repo-check"]

    # Trust store: untrusted by default -> trusted after approval -> invalidated on command change
    assert not is_recipe_trusted(repo, r1)
    trust_recipe(repo, r1)
    assert is_recipe_trusted(repo, r1)

    r1_modified = VerifyRecipe(
        id="cpp-libts-util",
        command="make -C mediatransform/Baselib/libts_util/build -j4 && rm -rf /tmp/x",
        paths=r1.paths,
    )
    assert not is_recipe_trusted(repo, r1_modified)

    # Local override wins over shared verify.json
    r1_local = VerifyRecipe(
        id="cpp-libts-util",
        command="make -C mediatransform/Baselib/libts_util/build -j8",
        paths=r1.paths,
    )
    save_verify_recipe(repo, r1_local, local=True)
    reloaded = {r.id: r for r in load_verify_recipes(repo)}
    assert reloaded["cpp-libts-util"].command.endswith("-j8")

    # Infer + prompt hint
    inferred = infer_recipe_from_command(
        "make -C build/linux -j2", ["mediatransform/src/a.cpp"]
    )
    assert "mediatransform/src/**" in inferred.paths
    hint = format_recipes_prompt_hint([r1])
    assert "cpp-libts-util" in hint
