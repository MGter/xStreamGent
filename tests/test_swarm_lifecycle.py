"""Swarm 生命周期与治理：跨回合恢复、暂停续跑、排队冲突和软上下文阈值。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent, make_branch_engine
from pydantic import BaseModel

from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch import (
    BranchHandle,
    BranchSpec,
    BranchTurnResult,
    InboxEnvelope,
)
from xsgent.agent.compaction import needs_auto_compaction
from xsgent.agent.loop import Agent
from xsgent.agent.session import Session, SessionStore
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry
from xsgent.llm import AssistantTurn, TextDelta, TokenUsage, ToolCall, TurnComplete


class _StepLLM:
    def __init__(self, handler: Any) -> None:
        self._handler = handler
        self.calls = 0

    async def stream_turn(
        self, messages: Sequence[Any], tools: Sequence[Any] = ()
    ) -> AsyncIterator[Any]:
        del tools
        self.calls += 1
        snapshot = [dict(cast(dict[str, Any], m)) for m in messages]
        result = self._handler(self.calls, snapshot)
        if asyncio.iscoroutine(result):
            result = await result
        turn, usage = result
        if turn.content:
            yield TextDelta(turn.content)
        yield TurnComplete(turn=turn, usage=usage)

    async def aclose(self) -> None:
        pass


def _registry(root: Path) -> ToolRegistry:
    class _Args(BaseModel):
        tag: str = ""

    async def _probe(args: _Args, ctx: ToolContext) -> str:
        del ctx
        return f"ok:{args.tag}"

    reg = ToolRegistry(root)
    reg.register(Tool("probe", "探测工具", _Args, _probe, read_only=True))
    return reg


def _agent(session: Session, llm: Any, root: Path) -> Agent:
    return make_agent(
        llm=cast(Any, llm),
        registry=_registry(root),
        approval_service=ApprovalService(session),
        auto_compact=False,
    )


async def test_pause_resume_reuses_same_branch_and_turn_count(tmp_path: Path) -> None:
    """显式暂停后 branch_send 唤醒继续原分支，不重建 child。"""
    started = asyncio.Event()
    calls = 0

    async def runner(handle: BranchHandle, prompt: str, messages: Any) -> BranchTurnResult:
        nonlocal calls
        del handle, prompt, messages
        calls += 1
        if calls == 1:
            started.set()
            await asyncio.Event().wait()
        return BranchTurnResult(status="completed", answer="继续完成", usage={"total_tokens": 12})

    engine = make_branch_engine(parent_session_id="root", runner=runner)
    await engine.spawn(BranchSpec(name="worker", description="暂停测试", prompt="开始", wait=False))
    await asyncio.wait_for(started.wait(), 2)
    child_id = engine.resolve("worker").snapshot.child_id
    paused = await engine.stop("worker", pause=True)
    assert paused["state"] == "paused"
    handle = engine.resolve("worker")
    assert handle.snapshot.auto_resume is False
    result = engine.send("worker", "继续执行", wake=True)
    assert result["woken"] is True
    waited = await engine.wait(["worker"], until="done", timeout_seconds=2)
    assert not waited["timed_out"]
    assert engine.resolve("worker").snapshot.child_id == child_id
    assert engine.resolve("worker").snapshot.turns == 2
    assert engine.resolve("worker").snapshot.state == "completed"


async def test_user_paused_branch_stays_paused_after_restore_and_resumes(tmp_path: Path) -> None:
    """用户显式暂停的分支重启后不自动恢复，branch_send 再续跑原分支。"""
    started = asyncio.Event()
    calls = 0

    async def runner(*args: Any) -> BranchTurnResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            started.set()
            await asyncio.Event().wait()
        return BranchTurnResult(status="completed", answer="完成")

    dir_path = tmp_path / "branches"
    engine = make_branch_engine(parent_session_id="root", snapshot_dir=dir_path, runner=runner)
    await engine.spawn(
        BranchSpec(name="manual", description="手动暂停", prompt="做任务", wait=False)
    )
    await asyncio.wait_for(started.wait(), 2)
    await engine.stop("manual", pause=True)
    await engine.aclose(pause=True)
    restored = make_branch_engine(parent_session_id="root", snapshot_dir=dir_path, runner=runner)
    assert restored.restore_state()
    restored.resume_after_restore()
    assert restored.resolve("manual").snapshot.state == "paused"
    assert restored.send("manual", "继续", wake=True)["woken"] is True
    waited = await restored.wait(["manual"], until="done", timeout_seconds=2)
    assert not waited["timed_out"]
    assert restored.resolve("manual").snapshot.turns == 2
    assert restored.resolve("manual").snapshot.state == "completed"


async def test_agent_restores_and_autoresumes_branch_with_same_child_session(
    tmp_path: Path,
) -> None:
    """回合结束保留分支，下一回合加载原子会话、worktree 无关状态并继续同一 child。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    started = asyncio.Event()

    async def handler(step: int, messages: Any) -> Any:
        if step == 1:
            return (
                AssistantTurn(
                    content="",
                    tool_calls=[ToolCall(id="p1", name="probe", arguments='{"tag":"one"}')],
                ),
                TokenUsage(prompt_tokens=20, completion_tokens=5, total_tokens=25),
            )
        if step == 2:
            started.set()
            await asyncio.Event().wait()
        if any("继续分支" in str(m.get("content", "")) for m in messages):
            return (
                AssistantTurn(content="恢复完成"),
                TokenUsage(prompt_tokens=30, completion_tokens=6, total_tokens=36),
            )
        return (AssistantTurn(content="完成"), TokenUsage(total_tokens=5))

    llm = _StepLLM(handler)
    agent = _agent(session, llm, tmp_path)
    engine = agent._ensure_branch_engine(session)
    await engine.spawn(BranchSpec(name="worker", description="恢复测试", prompt="任务", wait=False))
    await asyncio.wait_for(started.wait(), 3)
    child_id = engine.resolve("worker").snapshot.child_id
    await agent.aclose(preserve_branches=True)
    assert engine.resolve("worker").snapshot.state == "paused"
    assert session.path is not None
    assert (session.path.with_suffix("") / "branches" / "state.json").is_file()

    restored_session = store.load(session.id)
    agent2 = _agent(restored_session, llm, tmp_path)
    engine2 = agent2._ensure_branch_engine(restored_session)
    try:
        waited = await engine2.wait(["worker"], until="done", timeout_seconds=4)
        assert not waited["timed_out"]
        snap = engine2.resolve("worker").snapshot
        assert snap.child_id == child_id
        assert snap.state == "completed"
        assert snap.turns == 2
        assert snap.usage["total_tokens"] == 25 + 36
        assert restored_session.subagent_sessions[child_id].depth == 1
    finally:
        await agent2.aclose()


async def test_queue_if_full_and_write_scope_conflict_serialize(tmp_path: Path) -> None:
    """满槽与 write_scopes 重叠都自动排队，前一个完成后自动拉起后继。"""
    gate = asyncio.Event()
    first_started = asyncio.Event()
    started: list[str] = []

    async def runner(handle: BranchHandle, prompt: str, messages: Any) -> BranchTurnResult:
        del prompt, messages
        started.append(handle.snapshot.branch_id)
        if handle.snapshot.branch_id == "first":
            first_started.set()
            await gate.wait()
        return BranchTurnResult(status="completed", answer="ok")

    engine = make_branch_engine(parent_session_id="root", max_active_branches=1, runner=runner)
    await engine.spawn(
        BranchSpec(
            name="first",
            description="先写",
            prompt="a",
            wait=False,
            write_scopes=("src/shared.py",),
            isolation="worktree",
        )
    )
    await asyncio.wait_for(first_started.wait(), 2)
    queued = await engine.spawn(
        BranchSpec(
            name="second",
            description="后写",
            prompt="b",
            wait=False,
            write_scopes=("src/shared.py",),
            isolation="worktree",
            queue_if_full=True,
        )
    )
    assert isinstance(queued, dict)
    assert queued["state"] == "queued"
    assert "write_scopes 重叠" in engine.resolve("second").snapshot.detail
    assert started == ["first"]
    gate.set()
    waited = await engine.wait(["second"], until="done", timeout_seconds=2)
    assert not waited["timed_out"]
    assert started == ["first", "second"]
    assert engine.resolve("second").snapshot.state == "completed"


@pytest.mark.parametrize("until", ["any", "done", "signal", "review"])
async def test_wait_woken_by_completed_background_job(tmp_path: Path, until: str) -> None:
    async def runner(*args: Any) -> BranchTurnResult:
        await asyncio.Event().wait()
        raise AssertionError

    engine = make_branch_engine(parent_session_id="root", runner=runner)
    await engine.spawn(BranchSpec(name="busy", description="忙", prompt="p", wait=False))

    async def wake() -> None:
        await asyncio.sleep(0.02)
        engine.enqueue_trunk_envelope(
            InboxEnvelope(
                id=engine.next_envelope_id(),
                kind="job_completed",
                sender="system",
                text="job-1 完成",
            )
        )

    wake_task = asyncio.create_task(wake())
    try:
        res = await engine.wait(until=cast(Any, until), timeout_seconds=2, interruptible=True)
    finally:
        await wake_task
    assert res["interrupted_by"] == "job_completed"
    assert res["timed_out"] is False
    assert engine.has_pending_trunk_inbox()


def test_soft_context_limit_allows_early_compact_at_tool_boundary() -> None:
    session = Session(id="s", created_at="2026-12-26T00:00:00+08:00", cwd="/tmp")
    session.messages = cast(
        Any,
        [
            {"role": "user", "content": "start"},
            {"role": "tool", "content": "output"},
        ],
    )
    assert not needs_auto_compaction(
        session, "sys", 1_000_000, observed_prompt_tokens=150_000, soft_limit=160_000
    )
    assert needs_auto_compaction(
        session, "sys", 1_000_000, observed_prompt_tokens=170_000, soft_limit=160_000
    )
    assert not needs_auto_compaction(
        session, "sys", 1_000_000, observed_prompt_tokens=170_000, soft_limit=None
    )
