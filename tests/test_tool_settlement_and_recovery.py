"""工具批次结算与取消/崩溃自动补尾的故障注入测试。"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from _runtime_factories import make_agent
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel, SecretStr

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest, ApprovalService
from xsgent.agent.context import build_request_messages
from xsgent.agent.permissions import ApprovalPolicy, PermissionState, SandboxMode
from xsgent.agent.recovery import (
    RECOVERED_READ_ONLY_MESSAGE,
    RECOVERED_UNKNOWN_MESSAGE,
    ensure_messages_paired,
    recover_interrupted_session,
)
from xsgent.agent.session import Session, SessionStore
from xsgent.agent.settlement import (
    ABORTED_RESULT_MESSAGE,
    CANCELLED_RESULT_MESSAGE,
    UNKNOWN_RESULT_MESSAGE,
    ToolBatchSettlement,
    ToolCallState,
    may_have_side_effects,
    tool_call_may_have_side_effects,
)
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry
from xsgent.config import Settings
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TextDelta, ToolCall, TurnComplete


class _EmptyArgs(BaseModel):
    label: str = ""


class _ScriptedLLM:
    def __init__(self, turns: list[list[StreamEvent]]) -> None:
        self._turns = list(turns)
        self.requests: list[list[dict[str, Any]]] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append(copy.deepcopy(messages))
        for event in self._turns.pop(0):
            yield event


def _turn(text: str = "", tool_calls: list[ToolCall] | None = None) -> list[StreamEvent]:
    events: list[StreamEvent] = []
    if text:
        events.append(TextDelta(text))
    events.append(TurnComplete(AssistantTurn(content=text, tool_calls=tool_calls or [])))
    return events


def _approval_service(session: Session) -> ApprovalService:
    async def _approve(request: ApprovalRequest) -> ApprovalOutcome:
        del request
        return ApprovalOutcome.ALLOWED_ONCE

    return ApprovalService(session=session, responders=[_approve])


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _make_registry(tmp_path: Path, tools: list[Tool]) -> ToolRegistry:
    registry = ToolRegistry(tmp_path, confine_to_root=False)
    for tool in tools:
        registry.register(tool)
    return registry


def _tool_messages(messages: list[ChatCompletionMessageParam]) -> list[dict[str, Any]]:
    return [
        cast(dict[str, Any], msg)
        for msg in messages
        if cast(dict[str, Any], msg).get("role") == "tool"
    ]


def _assistant_tool_msg(calls: list[ToolCall]) -> ChatCompletionMessageParam:
    return cast(
        "ChatCompletionMessageParam",
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in calls
            ],
        },
    )


def test_side_effect_classification_conservative_defaults() -> None:
    """只读内置工具与纯只读命令返回 False；写/后台/升权/ssh/MCP/未知一律保守返回 True。"""
    assert not tool_call_may_have_side_effects("read_file", '{"path": "a.py"}')
    assert not tool_call_may_have_side_effects("grep", '{"pattern": "foo"}')
    assert not tool_call_may_have_side_effects("schedule", '{"action": "list"}')
    assert tool_call_may_have_side_effects("schedule", '{"action": "create", "name": "x"}')
    assert not tool_call_may_have_side_effects("run_command", '{"command": "ls -la"}')
    assert tool_call_may_have_side_effects(
        "run_command", '{"command": "ls -la", "background": true}'
    )
    assert tool_call_may_have_side_effects(
        "run_command",
        '{"command": "ls -la", "sandbox_permissions": "danger-full-access"}',
    )
    assert tool_call_may_have_side_effects("run_command", '{"command": "rm -rf tmp"}')
    assert tool_call_may_have_side_effects("run_command", "{bad json")
    assert tool_call_may_have_side_effects("write_file", '{"path": "a.py", "content": "1"}')
    assert tool_call_may_have_side_effects("ssh_exec", '{"host": "h1", "command": "uptime"}')
    assert tool_call_may_have_side_effects("mcp__github__create_issue", "{}")
    assert tool_call_may_have_side_effects("completely_unknown_tool", "{}")


async def test_five_tool_batch_cancelled_on_third_write_tool_settles_all_in_order(
    tmp_path: Path,
) -> None:
    """5 个工具（2 只读 + 1 写 + 2 后续）执行到第 3 个取消时，全部按原序落盘并准确结算。"""
    entered_write = asyncio.Event()
    executed: list[str] = []

    async def fast_read(args: _EmptyArgs, _ctx: ToolContext) -> str:
        executed.append(args.label)
        return f"read:{args.label}"

    async def slow_write(args: _EmptyArgs, _ctx: ToolContext) -> str:
        executed.append(args.label)
        entered_write.set()
        await asyncio.sleep(60)
        return "unreachable"

    registry = _make_registry(
        tmp_path,
        [
            Tool("read_file", "read", _EmptyArgs, fast_read, read_only=True),
            Tool("write_file", "write", _EmptyArgs, slow_write, read_only=False),
        ],
    )
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.permission = PermissionState(
        sandbox=SandboxMode.DANGER_FULL_ACCESS,
        approval=ApprovalPolicy.NEVER,
    )

    calls = [
        ToolCall("c1", "read_file", '{"label": "r1"}'),
        ToolCall("c2", "read_file", '{"label": "r2"}'),
        ToolCall("c3", "write_file", '{"label": "w3"}'),
        ToolCall("c4", "read_file", '{"label": "r4"}'),
        ToolCall("c5", "write_file", '{"label": "w5"}'),
    ]
    ui_results: list[tuple[str, str]] = []
    llm = _ScriptedLLM([_turn(tool_calls=calls)])
    agent = make_agent(
        llm=cast(LLM, llm),
        registry=registry,
        approval_service=_approval_service(session),
        on_tool_result=lambda call, res: ui_results.append((call.id, res)),
    )

    task = asyncio.create_task(agent.run(session, "执行五步"))
    await entered_write.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert executed == ["r1", "r2", "w3"]
    tool_msgs = _tool_messages(session.messages)
    assert [m["tool_call_id"] for m in tool_msgs] == ["c1", "c2", "c3", "c4", "c5"]
    assert tool_msgs[0]["content"] == "read:r1"
    assert tool_msgs[1]["content"] == "read:r2"
    assert tool_msgs[2]["content"] == UNKNOWN_RESULT_MESSAGE
    assert "结果未知" in tool_msgs[2]["content"]
    assert "切勿盲目重复执行" in tool_msgs[2]["content"]
    assert tool_msgs[3]["content"] == ABORTED_RESULT_MESSAGE
    assert tool_msgs[4]["content"] == ABORTED_RESULT_MESSAGE
    assert [cid for cid, _ in ui_results] == ["c1", "c2", "c3", "c4", "c5"]

    events = _read_jsonl(store.path_for(session.id))
    jsonl_tools = [
        e["message"]
        for e in events
        if e.get("type") == "message" and e["message"].get("role") == "tool"
    ]
    assert [m["tool_call_id"] for m in jsonl_tools] == ["c1", "c2", "c3", "c4", "c5"]
    settled_events = [e for e in events if e.get("type") == "tool/batch_settled"]
    assert len(settled_events) == 1
    assert settled_events[0]["unknown_call_ids"] == ["c3"]
    assert settled_events[0]["aborted_call_ids"] == ["c4", "c5"]
    turn_done = [e for e in events if e.get("type") == "turn/completed"]
    assert turn_done[-1]["status"] == "cancelled"


@pytest.mark.parametrize(
    ("tool_name", "arguments", "read_only", "expected_state", "expected_msg"),
    [
        (
            "read_file",
            '{"label": "r"}',
            True,
            ToolCallState.CANCELLED,
            CANCELLED_RESULT_MESSAGE,
        ),
        (
            "ssh_exec",
            '{"label": "s"}',
            False,
            ToolCallState.UNKNOWN,
            UNKNOWN_RESULT_MESSAGE,
        ),
        (
            "run_command",
            '{"command": "rm -rf foo"}',
            False,
            ToolCallState.UNKNOWN,
            UNKNOWN_RESULT_MESSAGE,
        ),
        (
            "write_file",
            '{"label": "w"}',
            False,
            ToolCallState.UNKNOWN,
            UNKNOWN_RESULT_MESSAGE,
        ),
    ],
)
async def test_running_cancellation_distinguishes_read_only_vs_side_effect(
    tmp_path: Path,
    tool_name: str,
    arguments: str,
    read_only: bool,
    expected_state: ToolCallState,
    expected_msg: str,
) -> None:
    """只读工具取消标 cancelled；ssh_exec / 写命令 / write_file 取消标 unknown。"""
    call = ToolCall("cx", tool_name, arguments)
    registry = _make_registry(
        tmp_path, [Tool(tool_name, "t", _EmptyArgs, _noop, read_only=read_only)]
    )
    assert may_have_side_effects(call, registry) is (expected_state is ToolCallState.UNKNOWN)

    settlement = ToolBatchSettlement([call], registry=registry)
    settlement.mark_running(0)
    settled = settlement.settle_cancelled()
    assert settled == [(call, expected_msg, expected_state)]


async def _noop(_args: _EmptyArgs, _ctx: ToolContext) -> str:
    return "ok"


async def test_parallel_read_only_batch_preserves_finished_sibling_on_cancel(
    tmp_path: Path,
) -> None:
    """并发只读批次中第 1 个已结束、第 2 个阻塞时取消：保留第 1 个结果，第 2 个标 cancelled。"""
    first_done = asyncio.Event()
    second_started = asyncio.Event()

    async def mixed_read(args: _EmptyArgs, _ctx: ToolContext) -> str:
        if args.label == "fast":
            first_done.set()
            return "fast-result"
        second_started.set()
        await asyncio.sleep(60)
        return "slow-unreachable"

    registry = _make_registry(
        tmp_path,
        [Tool("read_file", "read", _EmptyArgs, mixed_read, read_only=True)],
    )
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    calls = [
        ToolCall("p1", "read_file", '{"label": "fast"}'),
        ToolCall("p2", "read_file", '{"label": "slow"}'),
    ]
    ui_results: dict[str, str] = {}
    llm = _ScriptedLLM([_turn(tool_calls=calls)])
    agent = make_agent(
        llm=cast(LLM, llm),
        registry=registry,
        approval_service=_approval_service(session),
        on_tool_result=lambda call, res: ui_results.__setitem__(call.id, res),
    )

    task = asyncio.create_task(agent.run(session, "并发读"))
    await first_done.wait()
    await second_started.wait()
    # 让 fast 的 gather 子任务完成并同步写入 settlement
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    tool_msgs = _tool_messages(session.messages)
    assert [m["tool_call_id"] for m in tool_msgs] == ["p1", "p2"]
    assert tool_msgs[0]["content"] == "fast-result"
    assert tool_msgs[1]["content"] == CANCELLED_RESULT_MESSAGE
    assert ui_results["p1"] == "fast-result"
    assert ui_results["p2"] == CANCELLED_RESULT_MESSAGE


async def test_cancellation_during_approval_wait_settles_as_aborted(tmp_path: Path) -> None:
    """审批等待期间被取消时尚未真正执行，应结算为 aborted 而非 unknown。"""
    asking = asyncio.Event()

    async def slow_approve(request: ApprovalRequest) -> ApprovalOutcome:
        del request
        asking.set()
        await asyncio.sleep(60)
        return ApprovalOutcome.ALLOWED_ONCE

    registry = _make_registry(
        tmp_path,
        [Tool("ssh_exec", "ssh", _EmptyArgs, _noop, requires_approval=True)],
    )
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.permission = PermissionState(
        sandbox=SandboxMode.WORKSPACE_WRITE,
        approval=ApprovalPolicy.ASK,
    )
    call = ToolCall("ap1", "ssh_exec", '{"label": "remote"}')
    llm = _ScriptedLLM([_turn(tool_calls=[call])])
    agent = make_agent(
        llm=cast(LLM, llm),
        registry=registry,
        approval_service=ApprovalService(session=session, responders=[slow_approve]),
    )

    task = asyncio.create_task(agent.run(session, "审批测试"))
    await asking.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    tool_msgs = _tool_messages(session.messages)
    assert len(tool_msgs) == 1
    assert tool_msgs[0]["tool_call_id"] == "ap1"
    assert tool_msgs[0]["content"] == ABORTED_RESULT_MESSAGE
    settled_events = [
        e for e in _read_jsonl(store.path_for(session.id)) if e.get("type") == "tool/batch_settled"
    ]
    assert settled_events[-1]["aborted_call_ids"] == ["ap1"]
    assert settled_events[-1]["unknown_call_ids"] == []


def test_crash_recovery_repairs_dangling_tail_and_is_idempotent(tmp_path: Path) -> None:
    """手动构造以 assistant(tool_calls=[A,B])+tool(A) 结尾的 JSONL，恢复补齐 B 且幂等。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    call_a = ToolCall("A", "read_file", '{"path": "a.py"}')
    call_b = ToolCall("B", "write_file", '{"path": "b.py", "content": "hi"}')
    session.append_message({"role": "user", "content": "开始"})
    session.append_message(_assistant_tool_msg([call_a, call_b]))
    session.append_message({"role": "tool", "tool_call_id": "A", "content": "ok-A"})

    reloaded = store.load(session.id)
    report1 = recover_interrupted_session(reloaded, persist=True, check_lease=True)
    assert report1.had_dangling is True
    assert report1.persisted is True
    assert report1.repaired_call_ids == ("B",)
    assert report1.unknown_call_ids == ("B",)

    after_first = store.load(session.id)
    tool_msgs = _tool_messages(after_first.messages)
    assert [m["tool_call_id"] for m in tool_msgs] == ["A", "B"]
    assert tool_msgs[0]["content"] == "ok-A"
    assert tool_msgs[1]["content"] == RECOVERED_UNKNOWN_MESSAGE

    # 幂等：重复调用不会再追加
    report2 = recover_interrupted_session(after_first, persist=True, check_lease=True)
    assert report2.had_dangling is False
    assert report2.repaired_call_ids == ()
    assert report2.persisted is False

    events = _read_jsonl(store.path_for(session.id))
    rec_events = [e for e in events if e.get("type") == "session/recovered"]
    assert len(rec_events) == 1
    assert rec_events[0]["repaired_call_ids"] == ["B"]
    assert rec_events[0]["unknown_call_ids"] == ["B"]
    assert rec_events[0]["reason"] == "interrupted"


def test_crash_recovery_skips_persist_when_lease_is_held(tmp_path: Path) -> None:
    """活跃会话租约被他处持有时，is_lease_held 为 True，恢复跳过落盘保护活跃会话。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.append_message(_assistant_tool_msg([ToolCall("X", "read_file", "{}")]))
    raw_before = store.path_for(session.id).read_text(encoding="utf-8")

    with store.acquire_lease(session, activity="测试回合"):
        assert store.is_lease_held(session.id) is True
        observer = store.load(session.id)
        report = recover_interrupted_session(observer, persist=True, check_lease=True)
        assert report.had_dangling is True
        assert report.persisted is False
        assert report.repaired_call_ids == ()
        assert store.path_for(session.id).read_text(encoding="utf-8") == raw_before

    assert store.is_lease_held(session.id) is False


async def test_mid_history_dangling_tool_call_repaired_in_context_and_llm_chat(
    tmp_path: Path,
) -> None:
    """历史中段遗留悬空 assistant(tool_calls) 后直接跟 user：纯函数与 Chat 请求路径都自动配对。"""
    calls = [
        ToolCall("m1", "read_file", '{"path": "a.py"}'),
        ToolCall("m2", "write_file", '{"path": "b.py", "content": "x"}'),
    ]
    already_paired: list[ChatCompletionMessageParam] = [
        {"role": "user", "content": "hi"},
        _assistant_tool_msg([calls[0]]),
        {"role": "tool", "tool_call_id": "m1", "content": "ok"},
        {"role": "user", "content": "继续"},
    ]
    same, repaired_empty = ensure_messages_paired(already_paired)
    assert same is already_paired
    assert repaired_empty == []

    broken: list[ChatCompletionMessageParam] = [
        {"role": "user", "content": "开始"},
        _assistant_tool_msg(calls),
        {"role": "user", "content": "继续"},
    ]
    fixed, repaired = ensure_messages_paired(broken)
    assert repaired == ["m1", "m2"]
    assert [cast(dict[str, Any], m)["role"] for m in fixed] == [
        "user",
        "assistant",
        "tool",
        "tool",
        "user",
    ]
    assert cast(dict[str, Any], fixed[2])["content"] == RECOVERED_READ_ONLY_MESSAGE
    assert cast(dict[str, Any], fixed[3])["content"] == RECOVERED_UNKNOWN_MESSAGE

    # build_request_messages 同样保证紧邻配对
    trimmed = build_request_messages("sys", broken, 50_000)
    assert [cast(dict[str, Any], m)["role"] for m in trimmed.messages] == [
        "system",
        "user",
        "assistant",
        "tool",
        "tool",
        "user",
    ]

    # 直接调用 LLM.stream_turn（OpenAI Chat Completions 路径）也不发出非法悬空序列
    captured: list[dict[str, Any]] = []

    class _FakeStream:
        async def __aiter__(self) -> AsyncIterator[Any]:
            delta = SimpleNamespace(content="ok", tool_calls=None)
            yield SimpleNamespace(choices=[SimpleNamespace(delta=delta)], usage=None)

        async def close(self) -> None:
            return None

    class _FakeCompletions:
        async def create(self, **kwargs: Any) -> _FakeStream:
            captured.append(kwargs)
            return _FakeStream()

    settings = Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    llm = LLM(settings, client=cast(AsyncOpenAI, fake_client))
    events = [event async for event in llm.stream_turn(broken)]
    assert isinstance(events[-1], TurnComplete)
    sent_msgs = captured[0]["messages"]
    assert [m["role"] for m in sent_msgs] == ["user", "assistant", "tool", "tool", "user"]
    assert [m["tool_call_id"] for m in sent_msgs[2:4]] == ["m1", "m2"]


async def test_next_turn_after_cancel_receives_fully_paired_history(tmp_path: Path) -> None:
    """取消后紧接着发下一轮新消息，模型可收到完整配对的历史并正常完成回答。"""
    entered = asyncio.Event()

    async def slow_write(args: _EmptyArgs, _ctx: ToolContext) -> str:
        entered.set()
        await asyncio.sleep(60)
        return "unreachable"

    registry = _make_registry(
        tmp_path,
        [Tool("write_file", "write", _EmptyArgs, slow_write, read_only=False)],
    )
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.permission = PermissionState(
        sandbox=SandboxMode.DANGER_FULL_ACCESS,
        approval=ApprovalPolicy.NEVER,
    )
    calls = [
        ToolCall("n1", "write_file", '{"label": "a"}'),
        ToolCall("n2", "write_file", '{"label": "b"}'),
    ]
    notices: list[str] = []
    llm = _ScriptedLLM([_turn(tool_calls=calls), _turn(text="已继续完成")])
    agent = make_agent(
        llm=cast(LLM, llm),
        registry=registry,
        approval_service=_approval_service(session),
        on_notice=notices.append,
    )

    task = asyncio.create_task(agent.run(session, "第一轮"))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    answer = await agent.run(session, "继续")
    assert answer == "已继续完成"

    sent = llm.requests[1]
    roles = [m["role"] for m in sent]
    assert roles == ["system", "user", "assistant", "tool", "tool", "user"]
    assert sent[3]["tool_call_id"] == "n1"
    assert sent[3]["content"] == UNKNOWN_RESULT_MESSAGE
    assert sent[4]["tool_call_id"] == "n2"
    assert sent[4]["content"] == ABORTED_RESULT_MESSAGE
    # 因取消时已完整结算，下一轮恢复不会误报悬空
    assert not any("自动补齐上次中断遗留" in n for n in notices)
