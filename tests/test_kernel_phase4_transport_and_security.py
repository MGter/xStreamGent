"""内核阶段 4：无状态 per-call reasoning_effort 传输与 SecurityGate 子系统测试。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from xsgent.agent.approval import ApprovalService
from xsgent.agent.kernel import SecurityGate, SecurityGateProtocol
from xsgent.agent.loop import Agent
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import SessionStore
from xsgent.agent.tools import build_default_registry
from xsgent.config import PermissionRuleConfig, RuntimePolicy
from xsgent.llm import (
    _CALL_REASONING_EFFORT,
    _EFFORT_UNSET,
    LLM,
    AssistantTurn,
    StreamEvent,
    TextDelta,
    ToolCall,
    TurnComplete,
)


class _StatelessEffortLLM:
    """不实现 set_reasoning_effort，仅通过 stream_turn 无状态入参接收思考强度。"""

    model_name = "test-stateless-model"

    def __init__(self, turns: list[AssistantTurn]) -> None:
        self._turns = list(turns)
        self._idx = 0
        self.received_efforts: list[str | None] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
        *,
        reasoning_effort: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.received_efforts.append(reasoning_effort)
        turn = self._turns[self._idx]
        self._idx += 1
        if turn.content:
            yield TextDelta(turn.content)
        yield TurnComplete(turn)


async def test_agent_passes_stateless_reasoning_effort_without_mutating_llm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """enforce 模式下，支持无状态入参的客户端直接收到每次调用的 reasoning_effort。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    (tmp_path / "ok.txt").write_text("ok\n", encoding="utf-8")
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)

    llm = _StatelessEffortLLM(
        [
            AssistantTurn(
                content="",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="read_file",
                        arguments=json.dumps({"path": "nope.txt"}),
                    )
                ],
            ),
            AssistantTurn(content="已处理"),
        ]
    )

    agent = Agent(
        llm=cast(LLM, llm),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        max_branch_depth=1,
        branch_router_enabled=False,
        reasoning_effort="high",
        policy=RuntimePolicy(effort_policy_mode="enforce"),
    )
    try:
        answer = await agent.run(session, "查一下 nope.txt")
    finally:
        await agent.aclose()

    assert "已处理" in answer
    assert llm.received_efforts == ["medium", "xhigh"]
    assert agent._reasoning_effort == "high"


def test_llm_call_reasoning_effort_contextvar_does_not_mutate_settings() -> None:
    """LLM._effective_reasoning_effort 优先读取单次调用上下文且不篡改默认配置。"""
    fake_llm = object.__new__(LLM)
    fake_llm._settings = cast(Any, SimpleNamespace(reasoning_effort="medium"))

    assert fake_llm._effective_reasoning_effort() == "medium"
    tok = _CALL_REASONING_EFFORT.set("xhigh")
    try:
        assert fake_llm._effective_reasoning_effort() == "xhigh"
        assert fake_llm._settings.reasoning_effort == "medium"
    finally:
        _CALL_REASONING_EFFORT.reset(tok)
    assert _CALL_REASONING_EFFORT.get() is _EFFORT_UNSET
    assert fake_llm._effective_reasoning_effort() == "medium"


def test_security_gate_rules_and_sandbox_policy(tmp_path: Path) -> None:
    """SecurityGate 满足契约、准确裁决规则并正确拼装沙箱策略。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    extra_dir = (tmp_path / "extra").resolve()
    extra_dir.mkdir()

    rules = (
        PermissionRuleConfig(action="deny", pattern="run_command:rm"),
        PermissionRuleConfig(action="allow", pattern="run_command:pytest"),
        PermissionRuleConfig(action="ask", pattern="write_file"),
    )
    gate = SecurityGate(
        approval_service=ApprovalService(session, []),
        permission_rules=rules,
        workspace_root=tmp_path,
    )
    assert isinstance(gate, SecurityGateProtocol)

    deny_eval = gate.evaluate_rule(
        tool_name="run_command", command_prefix="rm", mode=SandboxMode.WORKSPACE_WRITE
    )
    assert deny_eval.denied is True

    allow_eval = gate.evaluate_rule(
        tool_name="run_command", command_prefix="pytest", mode=SandboxMode.WORKSPACE_WRITE
    )
    assert allow_eval.allow_rule is True
    assert (
        gate.needs_ordinary_approval(
            tool_requires_approval=True,
            mode=SandboxMode.WORKSPACE_WRITE,
            rule_eval=allow_eval,
        )
        is False
    )

    ask_eval = gate.evaluate_rule(
        tool_name="write_file", command_prefix=None, mode=SandboxMode.WORKSPACE_WRITE
    )
    assert ask_eval.force_ask is True
    assert (
        gate.needs_ordinary_approval(
            tool_requires_approval=False,
            mode=SandboxMode.WORKSPACE_WRITE,
            rule_eval=ask_eval,
        )
        is True
    )

    grant = SimpleNamespace(roots=(extra_dir,), uses_tmp=True)
    policy = gate.build_sandbox_policy(
        mode=SandboxMode.READ_ONLY,
        session=session,
        write_grant=grant,
    )
    assert policy.mode is SandboxMode.READ_ONLY
    assert extra_dir in policy.granted_writable_roots
    assert policy.env_tmp_dir is not None
