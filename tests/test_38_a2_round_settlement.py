"""0038 38-A2：RoundTransaction 单次结算不变量与 Agent._run_round 集成契约测试。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest, ApprovalService
from xsgent.agent.kernel.round_state import RoundTransaction
from xsgent.agent.loop import Agent, AgentError
from xsgent.agent.runtime_config import AgentDependencies, AgentOptions, TurnLimits
from xsgent.agent.session import Session
from xsgent.agent.tools import build_default_registry
from xsgent.llm import LLM, AssistantTurn, TextDelta, TokenUsage, ToolCall, TurnComplete


def test_round_transaction_single_settlement_and_idempotency() -> None:
    rtx = RoundTransaction(can_write_files=True)
    assert not rtx.is_settled
    assert rtx.settlement is None

    rtx.record_tool_calls(2)
    settled = rtx.settle_completed("final answer")
    assert rtx.is_settled
    assert settled.outcome == "completed"
    assert settled.content == "final answer"
    assert settled.tool_call_count == 2

    # 严格禁止重复完成结算
    with pytest.raises(RuntimeError, match="禁止重复完成结算"):
        rtx.settle_completed("second answer")

    # 后续取消/失败兜底不得覆盖已完成终态
    assert rtx.settle_cancelled("late cancel") is settled
    assert rtx.settle_failed(error_code="LATE_ERR", reason="late") is settled
    assert rtx.settlement is settled


def test_round_transaction_cancelled_and_failed_first_wins() -> None:
    rtx_cancel = RoundTransaction()
    s_cancel = rtx_cancel.settle_cancelled("user_interrupt")
    assert s_cancel.outcome == "cancelled"
    assert s_cancel.error_code == "CANCELLED"
    assert rtx_cancel.settle_failed(error_code="ERR") is s_cancel

    rtx_fail = RoundTransaction()
    s_fail = rtx_fail.settle_failed(error_code="MAX_TURNS", reason="limit reached")
    assert s_fail.outcome == "failed"
    assert s_fail.error_code == "MAX_TURNS"
    assert rtx_fail.settle_cancelled("cleanup") is s_fail


def test_round_transaction_nudge_and_truncation_helpers() -> None:
    rtx = RoundTransaction(max_truncation_retries=2)
    assert rtx.record_truncation_retry() is True
    assert rtx.record_truncation_retry() is True
    assert rtx.record_truncation_retry() is False
    rtx.reset_truncation_retries()
    assert rtx.truncation_retries == 0

    rtx.record_ssh_call("host-a")
    rtx.record_ssh_call("host-b")
    nudge = rtx.compute_parallel_nudge(
        can_delegate=True,
        has_todo_write=False,
        pending_todos=0,
        call_count=1,
    )
    assert "ssh_exec" in nudge


class _ScriptedLLM:
    def __init__(self, scripts: list[list[Any]]) -> None:
        self._scripts = list(scripts)
        self.calls = 0

    def stream_turn(self, messages: Any, *, tools: Any = None, **kwargs: Any) -> AsyncIterator[Any]:
        _ = (messages, tools, kwargs)
        idx = self.calls
        self.calls += 1
        events = self._scripts[idx] if idx < len(self._scripts) else []

        async def _gen() -> AsyncIterator[Any]:
            for ev in events:
                if isinstance(ev, BaseException):
                    raise ev
                yield ev

        return _gen()


def _make_agent(tmp_path: Path, llm: Any, *, max_turns: int = 4) -> tuple[Agent, Session]:
    session = Session(id="s38-a2", created_at="2026-12-29T00:00:00Z", cwd=str(tmp_path))

    async def _allow(request: ApprovalRequest) -> ApprovalOutcome | None:
        _ = request
        return ApprovalOutcome.ALLOWED_ONCE

    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=cast("LLM", llm),
            registry=build_default_registry(tmp_path),
            approval_service=ApprovalService(session, responders=[_allow]),
        ),
        options=AgentOptions(
            model="fake-model",
            limits=TurnLimits(max_turns=max_turns),
        ),
    )
    return agent, session


@pytest.mark.asyncio
async def test_run_round_settles_completed_with_tool_count(tmp_path: Path) -> None:
    target = tmp_path / "hello.txt"
    target.write_text("hello world\n", encoding="utf-8")
    llm = _ScriptedLLM(
        [
            [
                TurnComplete(
                    turn=AssistantTurn(
                        content="",
                        tool_calls=[
                            ToolCall(
                                id="c1",
                                name="read_file",
                                arguments='{"path": "hello.txt"}',
                            )
                        ],
                    ),
                    usage=TokenUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30),
                )
            ],
            [
                TextDelta("Read hello world."),
                TurnComplete(
                    turn=AssistantTurn(content="Read hello world.", tool_calls=[]),
                    usage=TokenUsage(prompt_tokens=30, completion_tokens=12, total_tokens=42),
                ),
            ],
        ]
    )
    agent, session = _make_agent(tmp_path, llm)
    content, tool_calls = await agent._run_round(session, "read hello.txt")

    assert content == "Read hello world."
    assert tool_calls == 1
    assert agent._last_round_settlement is not None
    assert agent._last_round_settlement.outcome == "completed"
    assert agent._last_round_settlement.tool_call_count == 1
    assert agent._last_round_settlement.content == "Read hello world."


@pytest.mark.asyncio
async def test_run_round_propagates_cancelled_error_and_settles_cancelled(tmp_path: Path) -> None:
    llm = _ScriptedLLM([[asyncio.CancelledError("simulated cancel")]])
    agent, session = _make_agent(tmp_path, llm)

    with pytest.raises(asyncio.CancelledError):
        await agent._run_round(session, "trigger cancel")

    assert agent._last_round_settlement is not None
    assert agent._last_round_settlement.outcome == "cancelled"
    assert agent._last_round_settlement.error_code == "CANCELLED"


@pytest.mark.asyncio
async def test_run_round_settles_failed_on_max_turns(tmp_path: Path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("a\n", encoding="utf-8")
    llm = _ScriptedLLM(
        [
            [
                TurnComplete(
                    turn=AssistantTurn(
                        content="",
                        tool_calls=[
                            ToolCall(id="c1", name="read_file", arguments='{"path": "a.txt"}')
                        ],
                    ),
                    usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                )
            ]
        ]
    )
    agent, session = _make_agent(tmp_path, llm, max_turns=1)

    with pytest.raises(AgentError) as exc_info:
        await agent._run_round(session, "loop")

    assert exc_info.value.error_code == "MAX_TURNS"
    assert agent._last_round_settlement is not None
    assert agent._last_round_settlement.outcome == "failed"
    assert agent._last_round_settlement.error_code == "MAX_TURNS"
    assert agent._last_round_settlement.tool_call_count == 1


@pytest.mark.asyncio
async def test_prepare_cancel_clears_prior_round_settlement(
    tmp_path: Path, monkeypatch: Any
) -> None:
    agent, session = _make_agent(tmp_path, _ScriptedLLM([]))

    async def cancel_prepare(_session: Session) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr(agent, "_prepare_round_prompt_and_tools", cancel_prepare)
    agent._last_round_settlement = RoundTransaction().settle_completed("previous")
    with pytest.raises(asyncio.CancelledError):
        await agent._run_round(session, "cancel before request")
    assert agent._last_round_settlement is not None
    assert agent._last_round_settlement.outcome == "cancelled"
    assert not agent._approval._turn_open


@pytest.mark.asyncio
async def test_cleanup_cancel_does_not_leave_approval_window_open(
    tmp_path: Path,
) -> None:
    from xsgent.agent.freeze import CURRENT_FREEZE_SESSION_ID

    class CancelCleanup:
        def has_inflight(self) -> bool:
            return False

        async def aclose(self) -> None:
            raise asyncio.CancelledError

    llm = _ScriptedLLM([[TurnComplete(AssistantTurn(content="done", tool_calls=[]))]])
    agent, session = _make_agent(tmp_path, llm)
    agent._web_async = CancelCleanup()
    previous = CURRENT_FREEZE_SESSION_ID.get()
    agent._active_request_id = "previous"
    with pytest.raises(asyncio.CancelledError):
        await agent._run_round(session, "finish")
    assert agent._last_round_settlement is not None
    assert agent._last_round_settlement.outcome == "completed"
    assert not agent._approval._turn_open
    assert agent._active_request_id == "previous"
    assert CURRENT_FREEZE_SESSION_ID.get() == previous
