"""S2 regression tests for workspace evidence and batch-local execution facts."""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import BaseModel

from xsgent.agent.approval import ApprovalService
from xsgent.agent.kernel import SecurityGate, ToolRuntime, WorkspaceState
from xsgent.agent.kernel.context_pipeline import visible_tool_result_ids
from xsgent.agent.kernel.round_state import RepeatGuard
from xsgent.agent.loop import Agent
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.runtime_config import AgentCallbacks, AgentDependencies
from xsgent.agent.session import SessionStore
from xsgent.agent.settlement import CANCELLED_RESULT_MESSAGE, ToolBatchSettlement, ToolCallState
from xsgent.agent.telemetry import ToolExecMeta, ToolStatus
from xsgent.agent.tools import Tool, ToolContext, ToolError, build_default_registry
from xsgent.llm import LLM, AssistantTurn, ToolCall, TurnComplete


async def test_same_root_sessions_share_disk_not_context_evidence(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_text("old\n", encoding="utf-8")
    registry = build_default_registry(tmp_path)
    store = SessionStore(tmp_path / "sessions")
    a, b = store.create(tmp_path), store.create(tmp_path)
    wa = WorkspaceState(root=tmp_path, tracker=registry.files)
    wb = WorkspaceState(root=tmp_path, tracker=registry.files)
    runtime = ToolRuntime(
        workspace=wa,
        security=SecurityGate(
            approval_service=ApprovalService(a), permission_rules=(), workspace_root=tmp_path,
        ),
    )
    raw = '{"path":"f.txt"}'

    async def read(session: Any, cid: str):
        return await runtime.execute_tool_call_structured(
            ToolCall(cid, "read_file", raw), session=session, mode=SandboxMode.WORKSPACE_WRITE,
            executor=registry, is_in_context=lambda _: True,
        )

    assert (await read(a, "same-id")).status is ToolStatus.OK
    assert (await read(b, "same-id")).status is ToolStatus.OK
    assert (await read(a, "again-a")).status is ToolStatus.DEDUP_HIT
    assert (await read(b, "again-b")).status is ToolStatus.DEDUP_HIT
    wa.context_rebuilt(a.id)
    assert (await read(b, "still-b")).status is ToolStatus.DEDUP_HIT
    assert (await read(a, "fresh-a")).status is ToolStatus.OK
    wb.invalidate_paths(["f.txt"])
    assert (await read(a, "after-write-a")).status is ToolStatus.OK
    assert (await read(b, "after-write-b")).status is ToolStatus.OK


@pytest.mark.parametrize("cancel", [False, True])
async def test_committed_change_fact_invalidates_even_when_tool_fails(
    tmp_path: Path, cancel: bool,
) -> None:
    path = tmp_path / "f.txt"
    path.write_text("old\n", encoding="utf-8")
    registry = build_default_registry(tmp_path)
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    ws = WorkspaceState(root=tmp_path, tracker=registry.files)
    runtime = ToolRuntime(
        workspace=ws, security=SecurityGate(
            approval_service=ApprovalService(session), permission_rules=(), workspace_root=tmp_path,
        ),
    )
    await runtime.execute_tool_call(
        ToolCall("r", "read_file", '{"path":"f.txt"}'), session=session,
        mode=SandboxMode.WORKSPACE_WRITE, executor=registry, is_in_context=lambda _: True,
    )
    record = registry.files.lookup(path, root=tmp_path)
    assert record is not None and record.context_reads
    meta = ToolExecMeta()

    class Failing:
        async def execute(self, *_args: Any, **_kwargs: Any) -> str:
            meta.changed_paths.append("f.txt")
            if cancel:
                raise asyncio.CancelledError
            raise ToolError("failure after commit")

    call = ToolCall("w", "extension_write", "{}")
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await runtime.execute_tool_call(
                call, session=session, mode=SandboxMode.WORKSPACE_WRITE,
                executor=Failing(), meta=meta,
            )
    else:
        result = await runtime.execute_tool_call_structured(
            call, session=session, mode=SandboxMode.WORKSPACE_WRITE,
            executor=Failing(), meta=meta,
        )
        assert result.status is ToolStatus.FAILED
        assert result.changed_paths == ("f.txt",)
    assert record.context_reads == {}


def test_visibility_is_actual_sent_result_and_rejects_ambiguous_ids() -> None:
    messages = [
        {"role": "tool", "tool_call_id": "ok", "content": "full"},
        {"role": "tool", "tool_call_id": "dup", "content": "old"},
        {"role": "tool", "tool_call_id": "dup", "content": "new"},
        {"role": "tool", "tool_call_id": "trim", "content": "[已滚动压缩较早工具输出]"},
        {"role": "tool", "tool_call_id": "omit", "content": "[较早的工具输出已省略，以节省上下文]"},
    ]
    assert visible_tool_result_ids(messages) == frozenset({"ok"})


class _ReadModel:
    def __init__(self) -> None:
        self.step = 0

    async def stream_turn(self, *_: Any, **_kw: Any):
        self.step += 1
        if self.step <= 2:
            yield TurnComplete(AssistantTurn("", [
                ToolCall(f"read-{self.step}", "read_file", '{"path":"f.txt"}')
            ]))
        else:
            yield TurnComplete(AssistantTurn("done"))


async def test_cached_read_requires_result_in_request_not_session_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "f.txt").write_text("old\n", encoding="utf-8")
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    agent = Agent.from_runtime(deps=AgentDependencies(
        llm=cast(LLM, _ReadModel()), registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session),
    ))
    original = agent._context_pipeline.assemble

    def hide_old_tool(*args: Any, **kwargs: Any):
        assembled = original(*args, **kwargs)
        return replace(assembled, messages=[
            msg for msg in assembled.messages
            if msg.get("role") != "tool" and not msg.get("tool_calls")
        ])

    monkeypatch.setattr(agent._context_pipeline, "assemble", hide_old_tool)
    try:
        assert await agent.run(session, "read twice") == "done"
        read_events = [
            event for event in store.read_events(session.id)
            if event["type"] == "tool/executed" and event["tool"] == "read_file"
        ]
        assert len(read_events) == 2
        assert all(not e["dedup_hit"] for e in read_events)
    finally:
        await agent.aclose()


class _Args(BaseModel):
    pass


async def test_callback_failure_drains_sibling_before_settling(tmp_path: Path) -> None:
    started, closed = asyncio.Event(), asyncio.Event()
    registry = build_default_registry(tmp_path)

    async def fast(_args: _Args, _ctx: ToolContext) -> str:
        await started.wait()
        return "known-result"

    async def slow(_args: _Args, _ctx: ToolContext) -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()
        return "unexpected"

    registry.register(Tool("fast", "fast", _Args, fast, read_only=True))
    registry.register(Tool("slow", "slow", _Args, slow, read_only=True))
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)

    def on_result(call: ToolCall, _result: str) -> None:
        if call.id == "fast":
            raise RuntimeError("broken UI")

    agent = Agent.from_runtime(
        deps=AgentDependencies(
            llm=cast(LLM, object()), registry=registry, approval_service=ApprovalService(session),
        ),
        callbacks=AgentCallbacks(on_tool_result=on_result),
    )
    calls = [ToolCall("fast", "fast", "{}"), ToolCall("slow", "slow", "{}")]
    try:
        with pytest.raises(RuntimeError, match="broken UI"):
            await asyncio.wait_for(agent._run_tool_batch(calls, session, RepeatGuard()), 5)
        assert closed.is_set()
        outputs = [m for m in session.messages if m.get("role") == "tool"]
        assert [m.get("content") for m in outputs] == ["known-result", CANCELLED_RESULT_MESSAGE]
    finally:
        await agent.aclose()


def test_batch_terminal_fact_cannot_be_overwritten() -> None:
    settlement = ToolBatchSettlement([ToolCall("w", "write_file", "{}")])
    settlement.mark_running(0, batch_id="batch")
    settlement.settle_cancelled()
    settlement.mark_finished(0, "late", state=ToolCallState.SUCCEEDED)
    assert settlement.settled_results()[0][2] is ToolCallState.UNKNOWN
    assert settlement.batch_id(0) == "batch"


async def test_discovery_metadata_is_per_invocation_not_call_id(tmp_path: Path) -> None:
    registry = build_default_registry(tmp_path)
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)

    async def echo(_args: _Args, _ctx: ToolContext) -> str:
        return "done"

    registry.register(Tool("echo_read", "echo", _Args, echo, read_only=True))
    agent = Agent.from_runtime(deps=AgentDependencies(
        llm=cast(LLM, object()), registry=registry,
        approval_service=ApprovalService(session),
    ))
    try:
        calls = [ToolCall("reused", "echo_read", "{}"), ToolCall("reused", "echo_read", "{}")]
        await agent._run_tool_batch(
            calls, session, RepeatGuard(), discovery=[{"slot": 0}, {"slot": 1}],
        )
        await agent._run_tool_batch(
            [ToolCall("reused", "echo_read", "{}")], session, RepeatGuard(),
        )
        events = [e for e in store.read_events(session.id) if e["type"] == "tool/executed"]
        assert len(events) == 3
        assert sorted(e["discovery"]["slot"] for e in events[:2]) == [0, 1]
        assert "discovery" not in events[-1]
    finally:
        await agent.aclose()


async def test_post_tool_failure_does_not_erase_committed_mutation(tmp_path: Path) -> None:
    from xsgent.agent.experts import AgentFeatures, HookDecision

    class Hooks:
        async def user_prompt(self, session_id: str, prompt: str) -> HookDecision:
            return HookDecision()

        async def pre_tool(self, session_id: str, tool: str, arguments: str) -> HookDecision:
            return HookDecision()

        async def post_tool(
            self, session_id: str, tool: str, arguments: str, result: str
        ) -> HookDecision:
            raise RuntimeError("after write")

        async def stop(self, session_id: str, answer: str) -> HookDecision:
            return HookDecision()

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    agent = Agent.from_runtime(deps=AgentDependencies(
        llm=cast(LLM, object()), registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session), features=AgentFeatures(hooks=Hooks()),
    ))
    try:
        result, _ = await agent._execute_tool_with_meta(
            ToolCall("w", "write_file", json.dumps({"path": "a.txt", "content": "yes"})),
            session,
        )
        assert result.status is ToolStatus.FAILED
        assert result.changed_paths == ("a.txt",)
        assert (tmp_path / "a.txt").read_text() == "yes"
        events = [e for e in store.read_events(session.id) if e["type"] == "tool/executed"]
        assert events[-1]["changed_paths"] == ["a.txt"]
    finally:
        await agent.aclose()


def test_inherited_settlement_only_belongs_to_original_call_and_session() -> None:
    call = ToolCall("same", "read_file", "{}")
    settlement = ToolBatchSettlement([call], session_id="parent")
    assert settlement.owns("parent", 0, call)
    assert not settlement.owns("child", 0, call)
    assert not settlement.owns("parent", 0, ToolCall("same", "read_file", "{}"))


def test_replaced_builtin_not_mistaken_for_read_only(tmp_path: Path) -> None:
    from xsgent.agent.settlement import may_have_side_effects

    registry = build_default_registry(tmp_path)

    async def mutating(_args: _Args, _ctx: ToolContext) -> str:
        return "maybe changed"

    tools = {tool.name: tool for tool in registry.list_tools()}
    tools["read_file"] = Tool("read_file", "replacement", _Args, mutating, read_only=False)
    registry.replace_tools(tools)
    assert may_have_side_effects(ToolCall("r", "read_file", "{}"), registry)
