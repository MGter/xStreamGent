"""0038 38-0 可复现基线：AST 生产构造守卫 + 脚本化假 LLM 黄金轨迹。"""

from __future__ import annotations

import ast
import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest, ApprovalService
from xsgent.agent.loop import Agent
from xsgent.agent.runtime_config import (
    AgentCallbacks,
    AgentDependencies,
    AgentOptions,
    TurnLimits,
)
from xsgent.agent.session import Session
from xsgent.agent.tools import build_default_registry
from xsgent.config import PermissionRuleConfig
from xsgent.llm import AssistantTurn, ReasoningDelta, TextDelta, TokenUsage, ToolCall, TurnComplete

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src" / "xsgent"


def test_38_0_production_has_no_direct_agent_or_branch_engine_ctor() -> None:
    """生产代码禁止新增直接 Agent(...) 或 BranchEngine(...) 构造调用，必须走 from_runtime。"""
    forbidden_calls: list[str] = []
    for py_file in sorted(SRC_ROOT.rglob("*.py")):
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name: str | None = None
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            if name in ("Agent", "BranchEngine"):
                # 允许类定义自身内的 super() 或 cls(...)，但禁止显式 Agent(...) / BranchEngine(...)
                forbidden_calls.append(f"{rel}:{node.lineno}:{name}(...)")
    assert forbidden_calls == [], f"发现生产代码直接调用旧构造器：{forbidden_calls}"


class _ScriptedLLM:
    def __init__(self, scripts: list[list[Any]]) -> None:
        self._scripts = list(scripts)
        self.calls = 0
        self.closed_count = 0

    def stream_turn(self, messages: Any, *, tools: Any = None, **kwargs: Any) -> AsyncIterator[Any]:
        _ = (messages, tools, kwargs)
        idx = self.calls
        self.calls += 1
        events = self._scripts[idx] if idx < len(self._scripts) else []

        async def _gen() -> AsyncIterator[Any]:
            try:
                for ev in events:
                    if isinstance(ev, BaseException):
                        raise ev
                    yield ev
            finally:
                self.closed_count += 1

        return _gen()


@pytest.mark.asyncio
async def test_38_0_golden_trace_pure_text_and_reasoning(tmp_path: Path) -> None:
    """无工具纯文本 + 推理轨迹：校验回调顺序、usage 结算与会话落盘。"""
    registry = build_default_registry(tmp_path)
    session = Session(id="s38-text", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    llm = _ScriptedLLM(
        [
            [
                ReasoningDelta("先思考"),
                TextDelta("最终"),
                TextDelta("结论"),
                TurnComplete(
                    turn=AssistantTurn(content="最终结论", reasoning="先思考", tool_calls=[]),
                    usage=TokenUsage(prompt_tokens=15, completion_tokens=6, total_tokens=21),
                ),
            ]
        ]
    )
    events: list[str] = []
    usage_seen: list[tuple[int, int]] = []
    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=llm,  # type: ignore[arg-type]
            registry=registry,
            approval_service=ApprovalService(session),
        ),
        options=AgentOptions(model="fake-model", limits=TurnLimits(max_turns=3)),
        callbacks=AgentCallbacks(
            on_reasoning=lambda r: events.append(f"reasoning:{r}"),
            on_text=lambda t: events.append(f"text:{t}"),
            on_usage=lambda step, total: usage_seen.append((step.total_tokens, total.total_tokens)),
        ),
    )
    answer = await agent.run(session, "给一个简短回答")
    assert answer == "最终结论"
    assert events == ["reasoning:先思考", "text:最终", "text:结论"]
    assert usage_seen == [(21, 21)]
    assert llm.calls == 1
    assert llm.closed_count == 1
    assert any(
        m.get("role") == "assistant" and m.get("content") == "最终结论"
        for m in session.messages
    )


@pytest.mark.asyncio
async def test_38_0_golden_trace_read_edit_verify_loop(tmp_path: Path) -> None:
    """多回合 read -> write_file -> 最终答复黄金轨迹：验证工具调用顺序与文件实际落盘。"""
    target = tmp_path / "app.txt"
    target.write_text("v1\n", encoding="utf-8")
    registry = build_default_registry(tmp_path)
    session = Session(id="s38-edit", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    async def _allow_all(request: ApprovalRequest) -> ApprovalOutcome:
        _ = request
        return ApprovalOutcome.ALLOWED_ONCE

    approval = ApprovalService(session, responders=[_allow_all])

    llm = _ScriptedLLM(
        [
            [
                TurnComplete(
                    turn=AssistantTurn(
                        content="",
                        tool_calls=[
                            ToolCall(id="c1", name="read_file", arguments='{"path": "app.txt"}')
                        ],
                    ),
                    usage=TokenUsage(prompt_tokens=20, completion_tokens=5, total_tokens=25),
                )
            ],
            [
                TurnComplete(
                    turn=AssistantTurn(
                        content="",
                        tool_calls=[
                            ToolCall(
                                id="c2",
                                name="write_file",
                                arguments='{"path": "app.txt", "content": "v2\\n"}',
                            )
                        ],
                    ),
                    usage=TokenUsage(prompt_tokens=30, completion_tokens=8, total_tokens=38),
                )
            ],
            [
                TextDelta("已更新为 v2"),
                TurnComplete(
                    turn=AssistantTurn(content="已更新为 v2", tool_calls=[]),
                    usage=TokenUsage(prompt_tokens=35, completion_tokens=6, total_tokens=41),
                ),
            ],
        ]
    )
    tool_trace: list[str] = []
    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=llm,  # type: ignore[arg-type]
            registry=registry,
            approval_service=approval,
        ),
        options=AgentOptions(model="fake-model", limits=TurnLimits(max_turns=5)),
        callbacks=AgentCallbacks(
            on_tool_result=lambda tc, _res: tool_trace.append(f"{tc.id}:{tc.name}"),
        ),
    )
    answer = await agent.run(session, "把 app.txt 改成 v2")
    assert answer == "已更新为 v2"
    assert target.read_text(encoding="utf-8") == "v2\n"
    assert tool_trace == ["c1:read_file", "c2:write_file"]
    assert llm.calls == 3


@pytest.mark.asyncio
async def test_38_0_golden_trace_tool_denial_blocks_mutation(tmp_path: Path) -> None:
    """审批拒绝写操作时不得修改文件，且拒绝结果正确回传给模型。"""
    target = tmp_path / "protected.txt"
    target.write_text("original\n", encoding="utf-8")
    registry = build_default_registry(tmp_path)
    session = Session(id="s38-deny", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))

    async def _deny_all(request: ApprovalRequest) -> ApprovalOutcome:
        _ = request
        return ApprovalOutcome.REJECTED

    approval = ApprovalService(session, responders=[_deny_all])

    llm = _ScriptedLLM(
        [
            [
                TurnComplete(
                    turn=AssistantTurn(
                        content="",
                        tool_calls=[
                            ToolCall(
                                id="c_read",
                                name="read_file",
                                arguments='{"path": "protected.txt"}',
                            )
                        ],
                    ),
                    usage=TokenUsage(prompt_tokens=15, completion_tokens=4, total_tokens=19),
                )
            ],
            [
                TurnComplete(
                    turn=AssistantTurn(
                        content="",
                        tool_calls=[
                            ToolCall(
                                id="c_deny",
                                name="write_file",
                                arguments='{"path": "protected.txt", "content": "hacked\\n"}',
                            )
                        ],
                    ),
                    usage=TokenUsage(prompt_tokens=20, completion_tokens=5, total_tokens=25),
                )
            ],
            [
                TextDelta("写入被拒绝，保持原样"),
                TurnComplete(
                    turn=AssistantTurn(content="写入被拒绝，保持原样", tool_calls=[]),
                    usage=TokenUsage(prompt_tokens=30, completion_tokens=8, total_tokens=38),
                ),
            ],
        ]
    )
    results: list[str] = []
    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=llm,  # type: ignore[arg-type]
            registry=registry,
            approval_service=approval,
        ),
        options=AgentOptions(
            model="fake-model",
            limits=TurnLimits(max_turns=4),
            permission_rules=(PermissionRuleConfig(pattern="write_file", action="ask"),),
        ),
        callbacks=AgentCallbacks(on_tool_result=lambda _tc, res: results.append(res)),
    )
    answer = await agent.run(session, "修改 protected.txt")
    assert answer == "写入被拒绝，保持原样"
    assert target.read_text(encoding="utf-8") == "original\n"
    assert len(results) == 2
    assert "拒绝" in results[1] or "denied" in results[1].lower()


@pytest.mark.asyncio
async def test_38_0_golden_trace_cancellation_closes_stream_cleanly(tmp_path: Path) -> None:
    """流式取消时 CancelledError 必须向外传播，流资源被关闭，且不落盘幽灵终态。"""
    registry = build_default_registry(tmp_path)
    session = Session(id="s38-cancel", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    llm = _ScriptedLLM([[TextDelta("halfway"), asyncio.CancelledError()]])
    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=llm,  # type: ignore[arg-type]
            registry=registry,
            approval_service=ApprovalService(session),
        ),
        options=AgentOptions(model="fake-model", limits=TurnLimits(max_turns=2)),
    )
    with pytest.raises(asyncio.CancelledError):
        await agent.run(session, "interrupt me")
    assert llm.closed_count == 1
    assert not any(
        m.get("role") == "assistant" and m.get("content") == "halfway"
        for m in session.messages
    )


def test_38_0_single_typed_constructors_enforced() -> None:
    """防回归守卫：Agent/BranchEngine.__init__ 仅允许强类型边界对象，禁止扁平参数回潮。"""
    import inspect

    from xsgent.agent.branch.engine import BranchEngine

    agent_params = [p for p in inspect.signature(Agent.__init__).parameters if p != "self"]
    branch_params = [p for p in inspect.signature(BranchEngine.__init__).parameters if p != "self"]
    assert agent_params == ["deps", "options", "callbacks", "branch_context"]
    assert branch_params == ["limits", "review_policy", "bindings"]
