"""0037 PR2：TurnStreamReducer、强依赖校验、核心回合黄金轨迹与取消语义测试。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.approval import ApprovalService
from xsgent.agent.kernel.stream_reducer import TurnStreamReducer
from xsgent.agent.loop import Agent
from xsgent.agent.runtime_config import (
    AgentCallbacks,
    AgentDependencies,
    AgentOptions,
    BranchEngineLimits,
    TurnLimits,
)
from xsgent.agent.session import Session
from xsgent.agent.tools import ToolRegistry
from xsgent.llm import (
    AssistantTurn,
    ReasoningDelta,
    TextDelta,
    TokenUsage,
    ToolCall,
    ToolCallDelta,
    TurnComplete,
)
from xsgent.status import StatusPhase


def test_pr2_stream_reducer_order_timings_and_meta() -> None:
    """TurnStreamReducer 精确保持首字/推理/工具耗时切分、下行 token 估算与完成元数据。"""
    reducer = TurnStreamReducer(started=10.0)

    e1 = reducer.step(ReasoningDelta("思考"), now=10.2)
    assert e1.became_responding is False
    assert e1.reasoning_delta == "思考"
    assert e1.down_tokens_update is not None and e1.down_tokens_update > 0

    e2 = reducer.step(TextDelta("hello "), now=10.5)
    assert e2.became_responding is True
    assert e2.first_text_latency_s == pytest.approx(0.5)
    assert e2.text_delta == "hello "

    e3 = reducer.step(TextDelta("world"), now=10.7)
    assert e3.became_responding is False
    assert e3.text_delta == "world"

    e4 = reducer.step(ToolCallDelta(index=0), now=10.8)
    assert e4.text_delta is None

    done_turn = AssistantTurn(content="hello world", reasoning="思考", tool_calls=[])
    done_event = TurnComplete(
        turn=done_turn,
        usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        finish_reason="stop",
        retry_count=1,
        retry_backoff_ms=250,
        param_fallback_count=1,
        retry_reasons=("rate_limit",),
    )
    e5 = reducer.step(done_event, now=11.0)
    assert e5.completed is done_event

    timings: dict[str, int | None] = {}
    reducer.populate_timings(timings, finished=11.0)
    assert timings["ttft_ms"] == 200
    assert timings["stream_gen_ms"] == 800
    assert timings["reasoning_ms"] == 300
    assert timings["generation_ms"] == 500

    meta: dict[str, Any] = {}
    reducer.populate_meta(meta)
    assert meta == {
        "finish_reason": "stop",
        "retry_count": 1,
        "retry_backoff_ms": 250,
        "param_fallback_count": 1,
        "retry_reasons": ["rate_limit"],
    }


def test_pr2_stream_reducer_empty_stream_timings() -> None:
    """无任何流式增量时，总耗时归入 ttft_ms 且 generation_ms 为 0。"""
    reducer = TurnStreamReducer(started=5.0)
    timings: dict[str, int | None] = {}
    reducer.populate_timings(timings, finished=5.4)
    assert timings["ttft_ms"] == 400
    assert timings["generation_ms"] == 0


def test_pr2_runtime_config_validates_required_deps_and_bounds(tmp_path: Path) -> None:
    """AgentDependencies 与 BranchEngineLimits 在构造期显式拦截缺失必需依赖或非法上限。"""
    registry = ToolRegistry(tmp_path)
    approval = ApprovalService(
        Session(id="pr2-deps", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    )

    class _Dummy:
        pass

    with pytest.raises(ValueError, match="llm"):
        AgentDependencies(llm=None, registry=registry, approval_service=approval)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="registry"):
        AgentDependencies(llm=_Dummy(), registry=None, approval_service=approval)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="approval_service"):
        AgentDependencies(llm=_Dummy(), registry=registry, approval_service=None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_active_branches"):
        BranchEngineLimits(max_active_branches=0)
    with pytest.raises(ValueError, match="max_branch_depth"):
        BranchEngineLimits(max_branch_depth=-1)
    with pytest.raises(ValueError, match="max_idle_branches"):
        BranchEngineLimits(max_idle_branches=0)
    with pytest.raises(ValueError, match="max_review_rounds"):
        BranchEngineLimits(max_review_rounds=-1)
    with pytest.raises(ValueError, match="max_review_rounds"):
        BranchEngineLimits(max_review_rounds=0)
    assert BranchEngineLimits(max_branch_depth=0).max_branch_depth == 0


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
async def test_pr2_agent_from_runtime_golden_trace_and_tool_loop(tmp_path: Path) -> None:
    """脚本化假 LLM 端到端验证：工具调用、回调顺序、步级更新与最终文本完全一致。"""
    (tmp_path / "note.txt").write_text("hello pr2\n", encoding="utf-8")
    registry = ToolRegistry(tmp_path)
    tc = ToolCall(id="call_1", name="read_file", arguments='{"path": "note.txt"}')
    llm = _ScriptedLLM(
        [
            [
                ToolCallDelta(index=0),
                TurnComplete(
                    turn=AssistantTurn(content="", tool_calls=[tc]),
                    usage=TokenUsage(prompt_tokens=20, completion_tokens=8, total_tokens=28),
                ),
            ],
            [
                TextDelta("读到："),
                TextDelta("hello pr2"),
                TurnComplete(
                    turn=AssistantTurn(content="读到：hello pr2", tool_calls=[]),
                    usage=TokenUsage(prompt_tokens=30, completion_tokens=10, total_tokens=40),
                ),
            ],
        ]
    )

    session = Session(id="pr2-sess", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    trace: list[str] = []
    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=llm,  # type: ignore[arg-type]
            registry=registry,
            approval_service=ApprovalService(session),
        ),
        options=AgentOptions(model="fake-model", limits=TurnLimits(max_turns=4)),
        callbacks=AgentCallbacks(
            on_text=lambda s: trace.append(f"text:{s}"),
            on_tool_call=lambda c: trace.append(f"tool_call:{c.name}"),  # type: ignore[arg-type]
            on_tool_result=lambda c, _r: trace.append(f"tool_result:{c.name}"),
            on_status=lambda phase, _d: (
                trace.append(f"status:{phase.value}")
                if phase in (StatusPhase.THINKING, StatusPhase.RESPONDING)
                else None
            ),
            on_step_update=lambda _tok, _est: trace.append("step_update"),
        ),
    )
    answer = await agent.run(session, "读一下 note.txt")
    assert answer == "读到：hello pr2"
    assert llm.calls == 2
    assert llm.closed_count == 2
    assert "tool_call:read_file" in trace
    assert "tool_result:read_file" in trace
    assert "text:读到：" in trace
    assert "text:hello pr2" in trace
    assert trace.index("tool_call:read_file") < trace.index("tool_result:read_file")
    assert trace.index("tool_result:read_file") < trace.index("text:读到：")


@pytest.mark.asyncio
async def test_pr2_cancellation_never_swallowed_and_stream_closes(tmp_path: Path) -> None:
    """流式中途收到 CancelledError 时必须向外传播，且流对象 aclose() 在 finally 中执行。"""
    registry = ToolRegistry(tmp_path)
    session = Session(id="pr2-sess", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))
    llm = _ScriptedLLM([[TextDelta("partial"), asyncio.CancelledError()]])
    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=llm,  # type: ignore[arg-type]
            registry=registry,
            approval_service=ApprovalService(session),
        ),
        options=AgentOptions(model="fake-model", limits=TurnLimits(max_turns=2)),
    )
    with pytest.raises(asyncio.CancelledError):
        await agent.run(session, "trigger cancel")
    assert llm.closed_count == 1
