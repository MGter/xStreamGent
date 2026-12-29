"""0038 38-A1/38-A4b 回归测试：Agent 单一强类型构造器（已删除 87 参旧 __init__）。"""

from __future__ import annotations

import inspect
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent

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


def test_38_a1_agent_init_is_strictly_4_typed_runtime_params(tmp_path: Path) -> None:
    """Agent.__init__ 仅保留 4 个强类型运行时参数，旧 87 参扁平构造已被彻底移除。"""
    sig = inspect.signature(Agent.__init__)
    params = [name for name in sig.parameters if name != "self"]
    assert params == ["deps", "options", "callbacks", "branch_context"]

    session = Session(id="a1-strict", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    registry = build_default_registry(tmp_path)
    with pytest.raises(TypeError):
        cast(Any, Agent)(
            llm=_StubLLM(),
            registry=registry,
            approval_service=ApprovalService(session),
        )


def test_38_a1_from_runtime_and_test_factory_equivalence(tmp_path: Path) -> None:
    """canonical Agent.from_runtime 与测试工厂 make_agent 产生完全等价的运行时状态。"""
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
                branch_default_context="clean",
                branch_inherit_mcp=False,
                branch_router_enabled=False,
                branch_prune_policy="disabled",
                branch_verifier_token_limit=0,
                branch_require_review_items=False,
            ),
            defer_builtin_tools=True,
            defer_tool_groups=("web",),
            checkpoints=True,
        ),
        callbacks=AgentCallbacks(),
        branch_context=BranchContext(branch_id="b-1", branch_role_kind="explorer"),
    )

    via_factory = make_agent(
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
        branch_default_context="clean",
        branch_inherit_mcp=False,
        branch_router_enabled=False,
        branch_prune_policy="disabled",
        branch_verifier_token_limit=0,
        branch_require_review_items=False,
        defer_builtin_tools=True,
        defer_tool_groups=("web",),
        checkpoints=True,
        branch_id="b-1",
        branch_role_kind="explorer",
    )

    for attr in (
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
        "_branch_default_context",
        "_subagent_inherit_mcp",
        "_branch_router_enabled",
        "_branch_prune_policy",
        "_branch_require_review_items",
        "_branch_verifier_token_limit",
        "_owns_branch_engine",
        "_owns_model_pool",
        "_defer_builtin_tools",
        "_defer_tool_groups",
        "_checkpoints",
        "_branch_id",
        "_branch_role_kind",
    ):
        assert getattr(canonical, attr) == getattr(via_factory, attr), f"字段不一致: {attr}"


def test_38_a1_callbacks_and_context_budget_for_strong_types(tmp_path: Path) -> None:
    """验证 AgentCallbacks.on_tool_call 与 AgentDependencies.context_budget_for 强类型生效。"""
    session = Session(id="a1-cb", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    seen_tools: list[str] = []

    def _on_tool_call(call: ToolCall) -> None:
        seen_tools.append(call.name)

    def _budget_for(model_name: str | None) -> int:
        return 128000 if model_name == "big" else 32000

    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=_StubLLM(),  # type: ignore[arg-type]
            registry=build_default_registry(tmp_path),
            approval_service=ApprovalService(session),
            context_budget_for=_budget_for,
        ),
        callbacks=AgentCallbacks(on_tool_call=_on_tool_call),
    )
    assert agent._on_tool_call is _on_tool_call
    agent._on_tool_call(ToolCall(id="1", name="read_file", arguments="{}"))
    assert seen_tools == ["read_file"]
    assert agent._context_budget_for is _budget_for
    assert agent._context_budget_for is not None
    assert agent._context_budget_for("big") == 128000


def test_38_a4_test_factory_alias_precedence(tmp_path: Path) -> None:
    """测试兼容工厂仍按旧语义归一化；不将别名重新引入生产构造器。"""
    session = Session(id="a4-alias", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    agent = make_agent(
        llm=_StubLLM(),  # type: ignore[arg-type]
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session),
        subagent_max_turns=5,
        branch_max_turns=11,
        max_subagent_depth=2,
        max_branch_depth=4,
        subagent_model="old-m",
        branch_model="new-m",
        subagent_timeout_seconds=30.0,
        subagent_inherit_mcp=True,
    )
    assert agent._subagent_max_turns == 11
    assert agent._max_branch_depth == 4
    assert agent._subagent_model == "new-m"
    assert agent._branch_timeout_seconds == 30.0
    assert agent._subagent_inherit_mcp is True
