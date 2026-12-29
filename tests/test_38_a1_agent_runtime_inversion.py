"""0038 38-A1 回归测试：Agent.from_runtime 直接走强类型内部初始化，旧 __init__ 仅作单向归一化。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.approval import ApprovalService
from xsgent.agent.loop import Agent
from xsgent.agent.runtime_config import (
    AgentCallbacks,
    AgentDependencies,
    AgentOptions,
    BranchContext,
    BranchOptions,
    ContextOptions,
    TurnLimits,
)
from xsgent.agent.session import Session
from xsgent.agent.tools import build_default_registry
from xsgent.llm import AssistantTurn, TextDelta, TokenUsage, ToolCall, TurnComplete


class _StubLLM:
    def stream_turn(self, messages: Any, *, tools: Any = None, **kwargs: Any) -> AsyncIterator[Any]:
        _ = (messages, tools, kwargs)

        async def _gen() -> AsyncIterator[Any]:
            yield TextDelta("ok")
            yield TurnComplete(
                turn=AssistantTurn(content="ok", tool_calls=[]),
                usage=TokenUsage(prompt_tokens=5, completion_tokens=2, total_tokens=7),
            )

        return _gen()


def test_38_a1_from_runtime_bypasses_legacy_init_and_kwargs_expansion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Agent.from_runtime 必须直接走 _init_from_runtime，不得经过 88 参 __init__ 或 kwargs 展开。"""

    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("from_runtime 不应再调用旧 Agent.__init__")

    monkeypatch.setattr(Agent, "__init__", _boom)
    session = Session(id="a1-direct", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    registry = build_default_registry(tmp_path)
    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=_StubLLM(),  # type: ignore[arg-type]
            registry=registry,
            approval_service=ApprovalService(session),
        ),
        options=AgentOptions(
            model="m1",
            reasoning_effort="high",
            limits=TurnLimits(max_turns=9, max_parallel_tools=3),
            context=ContextOptions(max_context_tokens=32000, auto_compact=False),
            branch=BranchOptions(max_branch_depth=2, branch_max_turns=7, branch_model="m-sub"),
        ),
    )
    assert agent._model == "m1"
    assert agent._reasoning_effort == "high"
    assert agent._max_turns == 9
    assert agent._max_parallel_tools == 3
    assert agent._max_context_tokens == 32000
    assert agent._auto_compact is False
    assert agent._max_branch_depth == 2
    assert agent._subagent_max_turns == 7
    assert agent._subagent_model == "m-sub"
    assert agent._owns_branch_engine is True


def test_38_a1_canonical_and_legacy_init_field_equivalence(tmp_path: Path) -> None:
    """相同配置下 canonical from_runtime 与旧 Agent(...) 初始化结果字段等价。"""
    session = Session(id="a1-eq", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    llm = _StubLLM()
    approval = ApprovalService(session)
    reg1 = build_default_registry(tmp_path)
    reg2 = build_default_registry(tmp_path)

    canonical = Agent.from_runtime(
        deps=AgentDependencies(
            llm=llm,  # type: ignore[arg-type]
            registry=reg1,
            approval_service=approval,
        ),
        options=AgentOptions(
            model="demo-model",
            reasoning_effort="medium",
            agent_label="worker",
            limits=TurnLimits(max_turns=12, goal_max_rounds=5, max_parallel_tools=4),
            context=ContextOptions(
                max_context_tokens=64000,
                compact_keep_tokens=8000,
                auto_compact=False,
                extra_prompt_notes=("note-1",),
                mcp_prompt_notes={"srv": "desc"},
            ),
            branch=BranchOptions(
                max_branch_depth=3,
                max_active_branches=4,
                branch_max_turns=6,
                branch_timeout_seconds=45.0,
                branch_model="sub-m",
                branch_reasoning_effort="low",
                branch_inherit_mcp=True,
                branch_verifier_token_limit=0,
            ),
            defer_builtin_tools=True,
            defer_tool_groups=("git",),
            checkpoints=True,
        ),
        callbacks=AgentCallbacks(),
        branch_context=BranchContext(branch_id="b-1", branch_role_kind="branch"),
    )
    legacy = Agent(
        llm=llm,  # type: ignore[arg-type]
        registry=reg2,
        approval_service=approval,
        model="demo-model",
        reasoning_effort="medium",
        agent_label="worker",
        max_turns=12,
        goal_max_rounds=5,
        max_parallel_tools=4,
        max_context_tokens=64000,
        compact_keep_tokens=8000,
        auto_compact=False,
        extra_prompt_notes=("note-1",),
        mcp_prompt_notes={"srv": "desc"},
        max_branch_depth=3,
        max_active_branches=4,
        branch_max_turns=6,
        branch_timeout_seconds=45.0,
        branch_model="sub-m",
        branch_reasoning_effort="low",
        branch_inherit_mcp=True,
        branch_verifier_token_limit=0,
        defer_builtin_tools=True,
        defer_tool_groups=("git",),
        checkpoints=True,
        branch_id="b-1",
        branch_role_kind="branch",
    )

    compared_attrs = (
        "_model",
        "_reasoning_effort",
        "_agent_label",
        "_max_turns",
        "_goal_max_rounds",
        "_max_parallel_tools",
        "_max_context_tokens",
        "_compact_keep_tokens",
        "_auto_compact",
        "_extra_prompt_notes",
        "_mcp_prompt_notes",
        "_max_branch_depth",
        "_max_active_branches",
        "_subagent_max_turns",
        "_branch_timeout_seconds",
        "_subagent_model",
        "_subagent_reasoning_effort",
        "_subagent_inherit_mcp",
        "_branch_verifier_token_limit",
        "_defer_builtin_tools",
        "_defer_tool_groups",
        "_checkpoints",
        "_branch_id",
        "_branch_role_kind",
        "_owns_branch_engine",
        "_owns_model_pool",
    )
    for attr in compared_attrs:
        assert getattr(canonical, attr) == getattr(legacy, attr), f"字段不一致: {attr}"


def test_38_a1_legacy_alias_precedence(tmp_path: Path) -> None:
    """旧 subagent_* 别名生效，且新 branch_* 参数优先级高于旧别名。"""
    session = Session(id="a1-alias", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    llm = _StubLLM()
    approval = ApprovalService(session)

    # 仅传旧别名
    a_old = Agent(
        llm=llm,  # type: ignore[arg-type]
        registry=build_default_registry(tmp_path),
        approval_service=approval,
        subagent_max_turns=5,
        max_subagent_depth=2,
        max_active_subagents=3,
        subagent_timeout_seconds=30.0,
        subagent_model="old-m",
        subagent_reasoning_effort="low",
        subagent_inherit_mcp=True,
    )
    assert a_old._subagent_max_turns == 5
    assert a_old._max_branch_depth == 2
    assert a_old._max_active_branches == 3
    assert a_old._branch_timeout_seconds == 30.0
    assert a_old._subagent_model == "old-m"
    assert a_old._subagent_reasoning_effort == "low"
    assert a_old._subagent_inherit_mcp is True

    # 同时传新旧参数时，branch_* 优先
    a_both = Agent(
        llm=llm,  # type: ignore[arg-type]
        registry=build_default_registry(tmp_path),
        approval_service=approval,
        subagent_max_turns=5,
        branch_max_turns=11,
        max_subagent_depth=2,
        max_branch_depth=4,
        subagent_model="old-m",
        branch_model="new-m",
    )
    assert a_both._subagent_max_turns == 11
    assert a_both._max_branch_depth == 4
    assert a_both._subagent_model == "new-m"


def test_38_a1_on_tool_call_callback_typed_without_ignore(tmp_path: Path) -> None:
    """AgentCallbacks.on_tool_call 接收 ToolCall，类型签名与 Agent 内部一致。"""
    seen: list[str] = []
    session = Session(id="a1-cb", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=_StubLLM(),  # type: ignore[arg-type]
            registry=build_default_registry(tmp_path),
            approval_service=ApprovalService(session),
        ),
        callbacks=AgentCallbacks(on_tool_call=lambda tc: seen.append(tc.name)),
    )
    agent._on_tool_call(ToolCall(id="1", name="read_file", arguments="{}"))
    assert seen == ["read_file"]
