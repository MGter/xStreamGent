"""统一分支引擎（原一次性子代理）单元与端到端测试：子会话、限额、并发、审批冒泡、模型池与专家范围。"""

from __future__ import annotations

import asyncio
import copy
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal, cast

import pytest
from _runtime_factories import make_agent
from click.testing import CliRunner
from pydantic import BaseModel, SecretStr

from xsgent import cli
from xsgent.agent.approval import (
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalService,
)
from xsgent.agent.branch import (
    BRANCH_DEPTH_EXCEEDED,
    BRANCH_LIMIT_REACHED,
    BRANCH_SPAWN_TOOL,
    TRUNK_NOTE,
    BranchSpawnArgs,
)
from xsgent.agent.experts import AgentFeatures, ExpertSpec
from xsgent.agent.loop import Agent, ModelPool
from xsgent.agent.permissions import PermissionState, SandboxMode
from xsgent.agent.session import (
    Session,
    SessionError,
    SessionStore,
    create_child_session,
)
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry, build_default_registry
from xsgent.config import (
    DEFAULT_MAX_ACTIVE_BRANCHES,
    DEFAULT_MAX_BRANCH_DEPTH,
    DEFAULT_SUBAGENT_TIMEOUT_SECONDS,
    MAX_MODEL_NAME_LENGTH,
    ConfigError,
    Settings,
    load_settings,
    normalize_model_name,
)
from xsgent.llm import (
    LLM,
    AssistantTurn,
    StreamEvent,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)
from xsgent.status import StatusPhase


def _final(text: str, usage: TokenUsage | None = None) -> list[StreamEvent]:
    events: list[StreamEvent] = []
    if text:
        events.append(TextDelta(text))
    events.append(TurnComplete(AssistantTurn(content=text, tool_calls=[]), usage=usage))
    return events


def _tool_turn(*calls: ToolCall, usage: TokenUsage | None = None) -> list[StreamEvent]:
    return [TurnComplete(AssistantTurn(content="", tool_calls=list(calls)), usage=usage)]


def _spawn_call(
    call_id: str,
    description: str,
    prompt: str,
    *,
    model: str | None = None,
    wait: bool = True,
    keep_alive: bool = False,
    **extra: Any,
) -> ToolCall:
    payload: dict[str, Any] = {
        "description": description,
        "prompt": prompt,
        "wait": wait,
        "keep_alive": keep_alive,
        **extra,
    }
    if model is not None:
        payload["model"] = model
    return ToolCall(
        id=call_id,
        name=BRANCH_SPAWN_TOOL,
        arguments=json.dumps(payload, ensure_ascii=False),
    )


class ScriptedLLM:
    """按剧本返回的假 LLM；剧本条目可以是事件列表、异常或 HANG。"""

    def __init__(self, turns: list[list[StreamEvent] | Exception | Literal["HANG"]]) -> None:
        self._turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append({"messages": copy.deepcopy(messages), "tools": copy.deepcopy(tools)})
        await asyncio.sleep(0)
        item = self._turns.pop(0)
        if item == "HANG":
            await asyncio.Event().wait()
            return
        if isinstance(item, Exception):
            raise item
        for event in item:
            yield event

    async def aclose(self) -> None:
        pass


def _llm(llm: ScriptedLLM | Any) -> LLM:
    return cast(LLM, llm)


def _agent(
    tmp_path: Path,
    session: Session,
    llm: Any,
    *,
    notices: list[str] | None = None,
    responders: list[Any] | None = None,
    **kwargs: Any,
) -> Agent:
    approval = ApprovalService(session, responders or [])
    kwargs.setdefault("branch_router_enabled", False)
    return make_agent(
        llm=_llm(llm),
        registry=build_default_registry(tmp_path),
        approval_service=approval,
        on_notice=(notices.append if notices is not None else (lambda _m: None)),
        **kwargs,
    )


def _messages(session: Session) -> list[dict[str, Any]]:
    return [cast(dict[str, Any], message) for message in session.messages]


def _events(path: Path | None) -> list[dict[str, Any]]:
    assert path is not None
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _child_files(store: SessionStore, parent_id: str) -> list[Path]:
    return [path for path in store.directory.glob("*.jsonl") if path.stem != parent_id]


async def test_one_shot_receives_acceptance_criteria(tmp_path: Path) -> None:
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    call = _spawn_call("one", "检查", "查找调用", acceptance="给出行号")
    llm = ScriptedLLM([_tool_turn(call), _final("第 1 行"), _final("完成")])
    agent = _agent(tmp_path, session, llm)
    try:
        await agent.run(session, "检查")
        assert "## 验收标准\n给出行号" in llm.requests[1]["messages"][-1]["content"]
    finally:
        await agent.aclose()


async def test_branch_runs_in_child_session_and_returns_only_final_answer(
    tmp_path: Path,
) -> None:
    """父会话调用 branch_spawn：子会话独立 JSONL，只回传最终文本，用量计入父汇总。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    parent_usage_1 = TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    child_usage = TokenUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30)
    parent_usage_2 = TokenUsage(prompt_tokens=30, completion_tokens=20, total_tokens=50)
    llm = ScriptedLLM(
        [
            _tool_turn(_spawn_call("c1", "检查配置", "读取 a.txt 并总结"), usage=parent_usage_1),
            _final("子代理结果：A", usage=child_usage),
            _final("父最终：子代理结果：A", usage=parent_usage_2),
        ]
    )
    agent = _agent(tmp_path, parent, llm, max_branch_depth=1)
    (tmp_path / "a.txt").write_text("A", encoding="utf-8")

    try:
        answer = await agent.run(parent, "帮我看看")
    finally:
        await agent.aclose()

    assert answer == "父最终：子代理结果：A"
    parent_tools = {t["function"]["name"] for t in llm.requests[0]["tools"]}
    assert {
        "branch_spawn",
        "branch_list",
        "branch_logs",
        "branch_send",
        "branch_wait",
        "branch_stop",
        "signal_emit",
        "facts_read",
        "worktree_list",
        "worktree_status",
        "worktree_diff",
        "worktree_apply",
        "worktree_rm",
    } <= parent_tools
    parent_prompt = llm.requests[0]["messages"][0]["content"]
    assert TRUNK_NOTE in parent_prompt
    child_tools = {t["function"]["name"] for t in llm.requests[1]["tools"]}
    assert BRANCH_SPAWN_TOOL not in child_tools
    assert {"signal_emit", "facts_read"} <= child_tools
    assert TRUNK_NOTE not in llm.requests[1]["messages"][0]["content"]

    child_files = _child_files(store, parent.id)
    assert len(child_files) == 1
    child = store.load(child_files[0].stem)
    assert child.parent_id == parent.id
    assert child.root_id == parent.id
    assert child.depth == 1
    assert child.cwd == parent.cwd
    assert child.permission == parent.permission
    assert child.usage == child_usage

    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0]["content"] == "子代理结果：A"
    assert parent.usage == parent_usage_1 + parent_usage_2
    assert parent.subagent_usage == child_usage

    events = _events(parent.path)
    completed = [e for e in events if e["type"] == "branch/completed"]
    assert len(completed) == 1
    assert completed[0]["status"] == "completed"
    assert completed[0]["usage"]["total_tokens"] == 30

    reloaded = store.load(parent.id)
    assert reloaded.subagent_usage == child_usage
    assert [s.id for s in store.list_sessions(include_temp=True)] == [parent.id]
    assert store.latest(tmp_path).id == parent.id


async def test_child_cannot_delegate_deeper(tmp_path: Path) -> None:
    """深度达到上限的子分支即使强行调用 branch_spawn 也会被拒绝，不会再建子会话。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    llm = ScriptedLLM(
        [
            _tool_turn(_spawn_call("c1", "第一层", "委派两层")),
            _tool_turn(_spawn_call("c2", "第二层", "不允许")),
            _final("子代理自己完成"),
            _final("父完成"),
        ]
    )
    agent = _agent(tmp_path, parent, llm, max_branch_depth=1)
    try:
        answer = await agent.run(parent, "任务")
    finally:
        await agent.aclose()

    assert answer == "父完成"
    child_files = _child_files(store, parent.id)
    assert len(child_files) == 1
    child = store.load(child_files[0].stem)
    tool_messages = [m for m in _messages(child) if m.get("role") == "tool"]
    assert BRANCH_DEPTH_EXCEEDED in str(tool_messages[-1]["content"])
    child_tools = {t["function"]["name"] for t in llm.requests[2]["tools"]}
    assert BRANCH_SPAWN_TOOL not in child_tools


async def test_parallel_branches_and_active_limit(tmp_path: Path) -> None:
    """同一回复里多个 branch_spawn 并发执行；超过上限的调用直接返回 BRANCH_LIMIT_REACHED。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    llm = ScriptedLLM(
        [
            _tool_turn(
                _spawn_call("c1", "任务一", "做一"),
                _spawn_call("c2", "任务二", "做二"),
                _spawn_call("c3", "任务三", "做三"),
            ),
            _final("子结果一"),
            _final("子结果二"),
            _final("父汇总完成"),
        ]
    )
    agent = _agent(tmp_path, parent, llm, max_active_branches=2, branch_timeout_seconds=5)
    try:
        answer = await agent.run(parent, "三个任务")
    finally:
        await agent.aclose()

    assert answer == "父汇总完成"
    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_messages] == ["c1", "c2", "c3"]
    assert BRANCH_LIMIT_REACHED in str(tool_messages[2]["content"])
    assert len(_child_files(store, parent.id)) == 2
    assert parent.branch_engine is not None
    assert parent.branch_engine.active_count == 0


class BarrierLLM:
    """证明同一轮的多个分支真正并发：两个子请求必须同时在跑。"""

    def __init__(self) -> None:
        self.parent_requests = 0
        self.child_active = 0
        self.max_child_active = 0
        self.both_started = asyncio.Event()

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        names = [t["function"]["name"] for t in (tools or [])]
        if BRANCH_SPAWN_TOOL in names:
            self.parent_requests += 1
            if self.parent_requests == 1:
                yield TurnComplete(
                    AssistantTurn(
                        content="",
                        tool_calls=[
                            _spawn_call("c1", "任务一", "做一"),
                            _spawn_call("c2", "任务二", "做二"),
                        ],
                    )
                )
            else:
                yield TurnComplete(AssistantTurn(content="父完成", tool_calls=[]))
            return
        self.child_active += 1
        self.max_child_active = max(self.max_child_active, self.child_active)
        if self.child_active == 2:
            self.both_started.set()
        try:
            await asyncio.wait_for(self.both_started.wait(), timeout=1.0)
        finally:
            self.child_active -= 1
        prompt = str(messages[-1].get("content"))
        yield TextDelta(f"结果:{prompt}")
        yield TurnComplete(AssistantTurn(content=f"结果:{prompt}", tool_calls=[]))


async def test_same_turn_concurrent_branches_overlap(tmp_path: Path) -> None:
    session = Session(
        id="root",
        created_at="2026-12-21T00:00:00+08:00",
        cwd=str(tmp_path),
        permission=PermissionState(),
    )
    llm = BarrierLLM()
    agent = _agent(
        tmp_path,
        session,
        llm,
        max_active_branches=2,
        max_branch_depth=1,
        branch_timeout_seconds=5,
    )
    try:
        answer = await agent.run(session, "并行")
    finally:
        await agent.aclose()

    assert answer == "父完成"
    assert llm.max_child_active == 2
    tool_messages = [m for m in _messages(session) if m.get("role") == "tool"]
    assert any("做一" in str(m["content"]) for m in tool_messages)
    assert any("做二" in str(m["content"]) for m in tool_messages)


async def test_branch_approval_bubbles_with_source_label(tmp_path: Path) -> None:
    """分支越权请求走父级应答者，带分支标签、只作用于本次调用且被拒后不执行。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    escalation = ToolCall(
        id="c_cmd",
        name="run_command",
        arguments=json.dumps(
            {
                "command": "echo hi",
                "sandbox_permissions": "danger-full-access",
                "justification": "需要越权测试",
            },
            ensure_ascii=False,
        ),
    )
    llm = ScriptedLLM(
        [
            _tool_turn(_spawn_call("c1", "越权任务", "执行一条命令", name="esc-1")),
            _tool_turn(escalation),
            _final("子代理被拒绝了"),
            _final("父知道被拒"),
        ]
    )
    requests: list[ApprovalRequest] = []
    statuses: list[tuple[StatusPhase, str]] = []

    async def responder(request: ApprovalRequest) -> ApprovalOutcome:
        requests.append(request)
        return ApprovalOutcome.REJECTED

    agent = _agent(
        tmp_path,
        parent,
        llm,
        responders=[responder],
        on_status=lambda phase, detail: statuses.append((phase, detail)),
    )
    try:
        await agent.run(parent, "任务")
    finally:
        await agent.aclose()

    assert (StatusPhase.AWAITING_APPROVAL, "[esc-1] run_command") in statuses
    assert (StatusPhase.TOOL_RUNNING, BRANCH_SPAWN_TOOL) in statuses
    assert len(requests) == 1
    assert requests[0].agent == "esc-1"
    child = store.load(_child_files(store, parent.id)[0].stem)
    assert requests[0].session_id == child.id
    child_tools = [m for m in _messages(child) if m.get("role") == "tool"]
    assert "审批被拒绝" in str(child_tools[0]["content"])
    assert child.permission == parent.permission


async def test_child_approval_service_shares_dispatch_lock(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    child = create_child_session(parent, label="branch-1")
    active = 0
    peak = 0

    async def responder(request: ApprovalRequest) -> ApprovalOutcome:
        nonlocal active, peak
        del request
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return ApprovalOutcome.REJECTED

    parent_service = ApprovalService(parent, [responder])
    child_service = parent_service.child(child)
    parent_service.begin_turn()
    child_service.begin_turn()
    outcomes = await asyncio.gather(
        parent_service.request(parent_service.create_request(tool_name="write_file")),
        child_service.request(
            child_service.create_request(tool_name="write_file", agent="branch-1")
        ),
    )
    assert outcomes == [ApprovalOutcome.REJECTED, ApprovalOutcome.REJECTED]
    assert peak == 1


async def test_branch_timeout_releases_slot(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    llm = ScriptedLLM(
        [
            _tool_turn(_spawn_call("c1", "会卡住", "一直等")),
            "HANG",
            _tool_turn(_spawn_call("c2", "第二个", "正常完成")),
            _final("成功"),
            _final("父完成"),
        ]
    )
    # 超时值要覆盖子分支启动（工具多时构建工具 schema 与子会话有开销）后真正进入 LLM 的耗时，
    # 否则子分支会在拿到假 LLM 的 HANG 之前就被取消，剧本条目错位。
    agent = _agent(tmp_path, parent, llm, max_active_branches=1, branch_timeout_seconds=0.5)
    try:
        answer = await agent.run(parent, "任务")
    finally:
        await agent.aclose()

    assert answer == "父完成"
    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert "timeout" in str(tool_messages[0]["content"]) or "超时" in str(
        tool_messages[0]["content"]
    )
    assert tool_messages[1]["content"] == "成功"
    completed = [e for e in _events(parent.path) if e["type"] == "branch/completed"]
    assert [e["status"] for e in completed] == ["timeout", "completed"]


async def test_branch_failure_returns_error_and_records(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    llm = ScriptedLLM(
        [
            _tool_turn(_spawn_call("c1", "会失败", "跑")),
            RuntimeError("模型炸了"),
            _final("父知道失败了"),
        ]
    )
    agent = _agent(tmp_path, parent, llm)
    try:
        answer = await agent.run(parent, "任务")
    finally:
        await agent.aclose()

    assert answer == "父知道失败了"
    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert "模型炸了" in str(tool_messages[0]["content"])
    completed = [e for e in _events(parent.path) if e["type"] == "branch/completed"]
    assert completed[0]["status"] == "failed"


async def test_invalid_branch_spawn_arguments_do_not_create_child(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    bad = ToolCall(
        id="c1",
        name=BRANCH_SPAWN_TOOL,
        arguments=json.dumps({"description": "   "}),
    )
    llm = ScriptedLLM([_tool_turn(bad), _final("父收到参数错误")])
    agent = _agent(tmp_path, parent, llm)
    try:
        await agent.run(parent, "任务")
    finally:
        await agent.aclose()

    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert "参数不合法" in str(tool_messages[0]["content"])
    assert _child_files(store, parent.id) == []
    assert (
        BranchSpawnArgs.model_validate({"description": "任务", "prompt": "内容"}).prompt == "内容"
    )


class HangChildLLM:
    def __init__(self) -> None:
        self.child_started = asyncio.Event()

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        del messages
        names = [t["function"]["name"] for t in (tools or [])]
        if BRANCH_SPAWN_TOOL in names:
            yield TurnComplete(
                AssistantTurn(
                    content="",
                    tool_calls=[_spawn_call("c1", "挂起任务", "一直等")],
                )
            )
            return
        self.child_started.set()
        await asyncio.Event().wait()


async def test_cancelled_parent_records_cancelled_and_releases(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    llm = HangChildLLM()
    agent = _agent(
        tmp_path,
        parent,
        llm,
        max_active_branches=1,
        max_branch_depth=1,
        branch_timeout_seconds=60,
    )

    task = asyncio.create_task(agent.run(parent, "任务"))
    await asyncio.wait_for(llm.child_started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await agent.aclose()

    assert parent.branch_engine is not None
    assert parent.branch_engine.active_count == 0
    completed = [e for e in _events(parent.path) if e["type"] == "branch/completed"]
    assert completed and completed[-1]["status"] == "cancelled"


def test_child_session_meta_roundtrip_and_listing(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    parent.set_permission("read-only")
    child = create_child_session(parent, label="branch-1")
    loaded = store.load(child.id)
    assert loaded.parent_id == parent.id
    assert loaded.root_id == parent.id
    assert loaded.depth == 1
    assert loaded.label == "branch-1"
    assert loaded.permission == PermissionState.from_preset("read-only")
    assert [s.id for s in store.list_sessions(include_temp=True)] == [parent.id]


def test_invalid_child_meta_and_subagent_usage_raise(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    root = store.create(tmp_path)
    bad_meta_id = "20261221-000000-aaaaaa"
    store.path_for(bad_meta_id).write_text(
        json.dumps(
            {
                "type": "meta",
                "version": 1,
                "id": bad_meta_id,
                "created_at": "2026-12-21T00:00:00+08:00",
                "cwd": str(tmp_path),
                "parent_id": "bad/id",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SessionError, match="parent_id"):
        store.load(bad_meta_id)

    store.append_event(
        root.id,
        {
            "type": "subagent/completed",
            "usage": {"prompt_tokens": "x", "completion_tokens": 0, "total_tokens": 0},
        },
    )
    with pytest.raises(SessionError, match="子代理用量"):
        store.load(root.id)


def test_branch_config_defaults_env_and_file(tmp_path: Path) -> None:
    missing = tmp_path / "none.toml"
    defaults = load_settings(env={"XSGENT_API_KEY": "k"}, path=missing)
    assert defaults.max_branch_depth == DEFAULT_MAX_BRANCH_DEPTH
    assert defaults.max_active_branches == DEFAULT_MAX_ACTIVE_BRANCHES
    assert defaults.branch_timeout_seconds == DEFAULT_SUBAGENT_TIMEOUT_SECONDS
    assert defaults.branch_inherit_mcp is False
    assert defaults.branch_max_turns == 100
    assert defaults.branch_default_context == "summary"
    assert defaults.branch_router_enabled is True
    assert defaults.branch_prune_policy == "mark_stale"

    env_settings = load_settings(
        env={
            "XSGENT_API_KEY": "k",
            "XSGENT_MAX_SUBAGENT_DEPTH": "2",
            "XSGENT_MAX_ACTIVE_SUBAGENTS": "6",
            "XSGENT_SUBAGENT_TIMEOUT_SECONDS": "30",
        },
        path=missing,
    )
    assert env_settings.max_branch_depth == 2
    assert env_settings.max_active_branches == 6
    assert env_settings.branch_timeout_seconds == 30

    with pytest.raises(ConfigError, match="XSGENT_MAX_ACTIVE_SUBAGENTS"):
        load_settings(
            env={"XSGENT_API_KEY": "k", "XSGENT_MAX_ACTIVE_SUBAGENTS": "0"},
            path=missing,
        )


async def test_branch_explicit_model_uses_factory_and_persists(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    parent.set_model("parent-override")
    parent_llm = ScriptedLLM(
        [
            _tool_turn(_spawn_call("c1", "换模型", "用子模型算", model="child-model")),
            _final("父完成"),
        ]
    )
    child_llm = ScriptedLLM([_final("子模型结果", usage=TokenUsage(7, 3, 10))])
    factory_calls: list[str] = []

    def factory(name: str) -> LLM:
        factory_calls.append(name)
        return _llm(child_llm)

    agent = _agent(
        tmp_path,
        parent,
        parent_llm,
        model="parent-override",
        llm_factory=factory,
    )
    try:
        answer = await agent.run(parent, "任务")
    finally:
        await agent.aclose()

    assert answer == "父完成"
    assert factory_calls == ["child-model"]
    child = store.load(_child_files(store, parent.id)[0].stem)
    assert child.model == "child-model"
    assert parent.subagent_usage == TokenUsage(7, 3, 10)


async def test_branch_explicit_model_without_factory_fails_cleanly(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    llm = ScriptedLLM(
        [
            _tool_turn(_spawn_call("c1", "换不了", "做", model="other-model")),
            _final("父完成"),
        ]
    )
    agent = _agent(tmp_path, parent, llm)
    try:
        answer = await agent.run(parent, "任务")
    finally:
        await agent.aclose()

    assert answer == "父完成"
    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert "MODEL_UNAVAILABLE" in str(tool_messages[0]["content"])
    assert _child_files(store, parent.id) == []


async def test_model_pool_caches_and_closes_only_created_clients() -> None:
    class DummyLLM:
        def __init__(self, name: str) -> None:
            self.name = name
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    default = DummyLLM("default")
    created: list[DummyLLM] = []

    def factory(name: str) -> LLM:
        client = DummyLLM(name)
        created.append(client)
        return cast(LLM, client)

    pool = ModelPool(factory, default_model="m0", default_llm=cast(LLM, default))
    assert pool.client_for(None) is default
    assert pool.client_for("m0") is default
    first = pool.client_for("m1")
    assert pool.client_for("m1") is first
    await pool.aclose()
    assert created[0].closed is True
    assert default.closed is False


def test_normalize_model_name_and_branch_arg_validation() -> None:
    assert normalize_model_name("  gpt-x  ") == "gpt-x"
    with pytest.raises(ValueError, match="不能为空"):
        normalize_model_name("   ")
    with pytest.raises(ValueError, match="不能超过"):
        normalize_model_name("x" * (MAX_MODEL_NAME_LENGTH + 1))
    with pytest.raises(ValueError, match="控制字符"):
        normalize_model_name("bad\nname")
    args = BranchSpawnArgs.model_validate({"description": "d", "prompt": "p", "model": "  m-1 "})
    assert args.model == "m-1"
    with pytest.raises(ValueError, match="model"):
        BranchSpawnArgs.model_validate({"description": "d", "prompt": "p", "model": " "})


def test_session_model_event_persists_replays_and_validates(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    assert session.set_model("  m-1 ") is True
    assert session.model == "m-1"
    assert store.load(session.id).model == "m-1"
    assert session.set_model(None) is True
    assert store.load(session.id).model is None
    with pytest.raises(ValueError, match="控制字符"):
        session.set_model("bad\tname")


class CLIFakeLLM:
    def __init__(self, turns: list[list[StreamEvent]]) -> None:
        self._scripted = ScriptedLLM(list(turns))

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        first = messages[0] if messages else {}
        if (
            isinstance(first, dict)
            and first.get("role") == "system"
            and "session title" in str(first.get("content", ""))
        ):
            yield TextDelta("测试标题")
            yield TurnComplete(AssistantTurn(content="测试标题"))
            return
        async for event in self._scripted.stream_turn(messages, tools):
            yield event

    async def aclose(self) -> None:
        pass


def test_cli_run_uses_branch_engine(monkeypatch: Any, tmp_path: Path) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    settings = Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
        branch_router_enabled=False,
    )
    fake = CLIFakeLLM(
        [
            _tool_turn(_spawn_call("c1", "子任务", "算一下", name="worker-1")),
            _final("子结果"),
            _final("父完成"),
        ]
    )
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "任务"])
    assert result.exit_code == 0, result.output
    assert "父完成" in result.output
    sessions_dir = Path(os.environ["XSGENT_HOME"]) / "sessions"
    files = list(sessions_dir.glob("*.jsonl"))
    assert len(files) == 2
    metas = [json.loads(path.read_text(encoding="utf-8").splitlines()[0]) for path in files]
    children = [meta for meta in metas if meta.get("parent_id")]
    assert len(children) == 1
    assert children[0]["depth"] == 1


async def test_branch_role_applies_expert_scope_and_persona(tmp_path: Path) -> None:
    spec = ExpertSpec(
        name="cpp-expert",
        title="C/C++ 专家",
        description="分析",
        persona="你只做分析。",
        skills=("cpp-build",),
        tools="read_only",
    )
    features = AgentFeatures(
        experts={"cpp-expert": spec}, skill_loader=lambda name: f"{name} 手册正文"
    )
    call = _spawn_call("s1", "分析", "看看", role="cpp-expert")
    llm = ScriptedLLM([_tool_turn(call), _final("子结论"), _final("父结论")])
    session = SessionStore().create(tmp_path)
    notes = ("# Skills\nDomain playbooks unrelated", "# Role: 父专家", "# Write Scope\n限定范围")
    agent = _agent(tmp_path, session, llm, features=features, extra_prompt_notes=notes)
    try:
        assert await agent.run(session, "委派") == "父结论"
    finally:
        await agent.aclose()

    child = llm.requests[1]
    child_tools = {tool["function"]["name"] for tool in child["tools"]}
    assert "read_file" in child_tools and "write_file" not in child_tools
    assert "run_command" not in child_tools
    system = child["messages"][0]["content"]
    assert "# Role: C/C++ 专家" in system and "cpp-build 手册正文" in system


async def test_branch_unknown_role(tmp_path: Path) -> None:
    call = _spawn_call("s1", "x", "y", role="nobody")
    llm = ScriptedLLM([_tool_turn(call), _final("好")])
    session = SessionStore().create(tmp_path)
    agent = _agent(tmp_path, session, llm)
    try:
        await agent.run(session, "委派")
    finally:
        await agent.aclose()
    results = [m for m in session.messages if m["role"] == "tool"]
    assert "UNKNOWN_ROLE" in str(results[0]["content"])


async def test_branch_excludes_mcp_tools_and_notes_by_default(tmp_path: Path) -> None:
    async def fake_mcp(_args: Any, _ctx: ToolContext) -> str:
        return "ok"

    registry = build_default_registry(tmp_path)
    registry.register(
        Tool(
            name="mcp__openviking__search",
            description="记忆搜索",
            args_model=None,
            handler=fake_mcp,
            parameters={"type": "object", "properties": {}},
            source="mcp:openviking",
        )
    )
    registry.register(
        Tool(
            name="mcp__github__list",
            description="列仓库",
            args_model=None,
            handler=fake_mcp,
            parameters={"type": "object", "properties": {}},
            source="mcp:github",
        )
    )
    mcp_notes = {
        "openviking": "MCP server `openviking`:\n记忆说明",
        "github": "MCP server `github`:\nGitHub 说明",
    }
    spec = ExpertSpec(
        name="mem-researcher",
        title="记忆调研员",
        description="查记忆",
        mcp_servers=("openviking",),
    )
    features = AgentFeatures(experts={"mem-researcher": spec})
    llm = ScriptedLLM(
        [
            _tool_turn(_spawn_call("s1", "默认", "干活")),
            _final("默认完成"),
            _tool_turn(_spawn_call("s2", "只要github", "查仓", mcp_servers=["github"])),
            _final("显式完成"),
            _tool_turn(_spawn_call("s3", "专家", "查记忆", role="mem-researcher")),
            _final("专家完成"),
            _final("父完成"),
        ]
    )
    session = SessionStore().create(tmp_path)
    agent = make_agent(
        llm=_llm(llm),
        registry=registry,
        approval_service=ApprovalService(session, []),
        features=features,
        mcp_prompt_notes=mcp_notes,
        branch_router_enabled=False,
    )
    try:
        assert await agent.run(session, "开始") == "父完成"
    finally:
        await agent.aclose()

    child1_tools = {t["function"]["name"] for t in llm.requests[1]["tools"]}
    assert "mcp__openviking__search" not in child1_tools
    assert "mcp__github__list" not in child1_tools
    child2_tools = {t["function"]["name"] for t in llm.requests[3]["tools"]}
    assert "mcp__github__list" in child2_tools
    assert "mcp__openviking__search" not in child2_tools
    child3_tools = {t["function"]["name"] for t in llm.requests[5]["tools"]}
    assert "mcp__openviking__search" in child3_tools
    assert "mcp__github__list" not in child3_tools


async def test_branch_compaction_stall_guard_stops_zero_write_loop(tmp_path: Path) -> None:
    (tmp_path / "big.txt").write_text("中" * 400, encoding="utf-8")

    class LoopReadLLM:
        def __init__(self) -> None:
            self.parent_done = False
            self.seq = 0

        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            first = str(messages[0].get("content", "")) if messages else ""
            if "CONTEXT CHECKPOINT COMPACTION" in first:
                yield TurnComplete(AssistantTurn(content="摘要内容"), usage=TokenUsage(10, 5, 15))
                return
            tool_names = {t["function"]["name"] for t in (tools or [])}
            if BRANCH_SPAWN_TOOL in tool_names:
                if not self.parent_done:
                    self.parent_done = True
                    yield TurnComplete(
                        AssistantTurn(
                            content="",
                            tool_calls=[_spawn_call("s1", "只读不写", "读很多遍")],
                        )
                    )
                else:
                    yield TurnComplete(AssistantTurn(content="父收到止损"))
                return
            self.seq += 1
            yield TurnComplete(
                AssistantTurn(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id=f"r{self.seq}",
                            name="read_file",
                            arguments='{"path": "big.txt"}',
                        )
                    ],
                ),
                usage=TokenUsage(prompt_tokens=900, completion_tokens=10, total_tokens=910),
            )

    session = SessionStore().create(tmp_path)
    agent = _agent(
        tmp_path,
        session,
        LoopReadLLM(),
        max_context_tokens=1000,
        compact_keep_tokens=1,
        max_branch_depth=1,
    )
    try:
        assert await agent.run(session, "派子代理") == "父收到止损"
    finally:
        await agent.aclose()
    tool_msgs = [m for m in _messages(session) if m.get("role") == "tool"]
    assert "SUBAGENT_COMPACTION_STALL" in str(tool_msgs[0]["content"])


async def test_branch_max_turns_caps_child_without_capping_parent(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("hi", encoding="utf-8")
    r1 = ToolCall(id="r1", name="read_file", arguments='{"path": "a.txt"}')
    r2 = ToolCall(id="r2", name="read_file", arguments='{"path": "a.txt"}')
    llm = ScriptedLLM(
        [
            _tool_turn(_spawn_call("s1", "超轮次", "一直读")),
            _tool_turn(r1),
            _tool_turn(r2),
            _final("父仍可继续"),
        ]
    )
    session = SessionStore().create(tmp_path)
    agent = _agent(tmp_path, session, llm, max_turns=10, branch_max_turns=2)
    try:
        assert await agent.run(session, "任务") == "父仍可继续"
    finally:
        await agent.aclose()
    tool_msgs = [m for m in _messages(session) if m.get("role") == "tool"]
    assert "最大模型请求次数 2" in str(tool_msgs[0]["content"])


async def test_branch_reasoning_effort_override_expert_and_fallback(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    parent_llm = ScriptedLLM(
        [
            _tool_turn(
                _spawn_call("c1", "低档单测", "做1", reasoning_effort="low"),
                _spawn_call("c2", "自动档", "做2", reasoning_effort="auto"),
                _spawn_call("c3", "专家档", "做3", role="fast-tester"),
                _spawn_call("c4", "不支持档", "做4", reasoning_effort="ultra"),
            ),
            _final("全部完成"),
        ]
    )
    created: list[tuple[str, str | None]] = []

    def effort_factory(model_name: str, effort_value: str | None) -> LLM:
        created.append((model_name, effort_value))
        return _llm(ScriptedLLM([_final(f"ok:{model_name}:{effort_value}")]))

    def resolver(model_name: str, effort_value: str | None) -> tuple[str | None, str | None]:
        if effort_value == "ultra":
            return None, f"模型 {model_name} 不支持 ultra，已回退"
        return effort_value, None

    features = AgentFeatures(
        experts={
            "fast-tester": ExpertSpec(
                name="fast-tester",
                title="单测专家",
                description="快速补测试",
                reasoning_effort="medium",
            )
        }
    )
    notices: list[str] = []
    agent = _agent(
        tmp_path,
        parent,
        parent_llm,
        notices=notices,
        model="m-main",
        reasoning_effort="high",
        llm_effort_factory=effort_factory,
        effort_resolver=resolver,
        features=features,
    )
    try:
        assert await agent.run(parent, "并行派工") == "全部完成"
    finally:
        await agent.aclose()

    assert set(created) == {("m-main", "low"), ("m-main", None), ("m-main", "medium")}
    assert any("不支持 ultra" in note for note in notices)


async def test_branch_write_scopes_injection_and_overlap_warning(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    # 父与两个分支的模型请求允许并发；按调用者路由测试响应，而非依赖全局 FIFO 时序。
    class ScopedLLM:
        def __init__(self) -> None:
            self.requests: list[dict[str, Any]] = []
            self.parent_calls = 0
            self.children = 0
            self.children_seen = asyncio.Event()
            self.child_systems: list[str] = []

        async def stream_turn(
            self, messages: list[Any], tools: list[Any] | None = None
        ) -> AsyncIterator[StreamEvent]:
            self.requests.append(
                {"messages": copy.deepcopy(messages), "tools": copy.deepcopy(tools)}
            )
            is_child = any(
                message.get("role") == "user"
                and "## 预期修改范围" in str(message.get("content"))
                for message in messages
            )
            if not is_child:
                self.parent_calls += 1
                if self.parent_calls == 1:
                    events = _tool_turn(
                        _spawn_call(
                            "s1", "改模块A", "修改 a.py",
                            write_scopes=["src/a.py", "tests/test_a.py"],
                        ),
                        _spawn_call(
                            "s2", "改模块A相关", "修改 src 下文件", write_scopes=["src"],
                        ),
                    )
                else:
                    await asyncio.wait_for(self.children_seen.wait(), timeout=5)
                    events = _final("父完成")
            else:
                self.children += 1
                self.child_systems.append(str(messages[0]["content"]))
                if self.children >= 2:
                    self.children_seen.set()
                events = _final("子完成")
            for event in events:
                yield event

        async def aclose(self) -> None:
            pass

    llm = ScopedLLM()
    notices: list[str] = []
    agent = _agent(tmp_path, parent, llm, notices=notices)
    try:
        assert await agent.run(parent, "并行改代码") == "父完成"
    finally:
        await agent.aclose()

    child_sys = llm.child_systems
    assert len(child_sys) == 2
    assert any("# Write Scope" in s and "`src/a.py`" in s for s in child_sys)
    assert any("# Write Scope" in s and "`src`" in s for s in child_sys)
    assert any("write_scopes 重叠" in n for n in notices)


async def test_read_only_run_command_concurrent_while_mutating_serial(tmp_path: Path) -> None:
    in_flight = 0
    max_concurrent: dict[str, int] = {"readonly": 0, "mutating": 0}
    gate = asyncio.Event()
    ro_arrived = 0

    class FakeRunArgs(BaseModel):
        command: str

    async def fake_run(args: FakeRunArgs, _ctx: Any) -> str:
        nonlocal in_flight, ro_arrived
        in_flight += 1
        bucket = "readonly" if args.command.startswith("git ") else "mutating"
        max_concurrent[bucket] = max(max_concurrent[bucket], in_flight)
        if bucket == "readonly":
            ro_arrived += 1
            if ro_arrived == 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), timeout=2.0)
        else:
            await asyncio.sleep(0.02)
        in_flight -= 1
        return f"ok:{args.command}"

    registry = ToolRegistry(tmp_path)
    registry.register(
        Tool(
            name="run_command",
            description="fake run",
            args_model=FakeRunArgs,
            handler=fake_run,
            read_only=False,
        )
    )
    llm = ScriptedLLM(
        [
            _tool_turn(
                ToolCall(id="r1", name="run_command", arguments='{"command": "git status"}'),
                ToolCall(id="r2", name="run_command", arguments='{"command": "git diff --stat"}'),
            ),
            _tool_turn(
                ToolCall(id="w1", name="run_command", arguments='{"command": "echo 1 > a.txt"}'),
            ),
            _final("完成"),
        ]
    )
    session = SessionStore().create(tmp_path)
    agent = make_agent(
        llm=_llm(llm),
        registry=registry,
        approval_service=ApprovalService(session, []),
        max_parallel_tools=4,
        branch_router_enabled=False,
    )
    try:
        assert await agent.run(session, "测并发") == "完成"
    finally:
        await agent.aclose()
    assert max_concurrent["readonly"] == 2
    assert max_concurrent["mutating"] == 1


async def test_branch_inspect_scope_allows_readonly_shell_and_locks_sandbox(
    tmp_path: Path,
) -> None:
    spec = ExpertSpec(name="explorer", title="调研员", description="只读调研", tools="inspect")
    features = AgentFeatures(experts={"explorer": spec})
    llm = ScriptedLLM(
        [
            _tool_turn(_spawn_call("i1", "查归档", "只读统计", role="explorer")),
            _final("完成"),
            _final("父完成"),
        ]
    )
    session = SessionStore().create(tmp_path)
    agent = _agent(tmp_path, session, llm, features=features)
    try:
        assert await agent.run(session, "调研") == "父完成"
    finally:
        await agent.aclose()
    child_tools = {tool["function"]["name"] for tool in llm.requests[1]["tools"]}
    assert {"read_file", "run_command", "grep", "list_dir"} <= child_tools
    assert not ({"write_file", "edit_file", "multi_edit", "ssh_exec"} & child_tools)
    child_session = next(iter(session.subagent_sessions.values()))
    assert child_session.permission.sandbox is SandboxMode.READ_ONLY


async def test_branch_global_defaults_and_expert_timeout(tmp_path: Path) -> None:
    seen_calls: list[tuple[str, str | None]] = []

    def effort_factory(model: str, effort: str | None) -> LLM:
        seen_calls.append((model, effort))
        return _llm(ScriptedLLM([_final("子回答")]))

    spec_fast = ExpertSpec(
        name="fast",
        title="快",
        description="快查",
        model="expert-model",
        reasoning_effort="medium",
        timeout_seconds=1,
    )
    features = AgentFeatures(experts={"fast": spec_fast})
    llm = ScriptedLLM(
        [
            _tool_turn(_spawn_call("g1", "默认分支", "干活")),
            _tool_turn(_spawn_call("g2", "专家分支", "快查", role="fast")),
            _final("总结"),
        ]
    )
    session = SessionStore().create(tmp_path)
    agent = make_agent(
        llm=_llm(llm),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        model="parent-model",
        reasoning_effort="xhigh",
        branch_model="default-sub-model",
        branch_reasoning_effort="low",
        llm_effort_factory=effort_factory,
        features=features,
        branch_router_enabled=False,
    )
    try:
        assert await agent.run(session, "派发") == "总结"
    finally:
        await agent.aclose()
    assert seen_calls == [("default-sub-model", "low"), ("expert-model", "medium")]


def test_branch_settings_persistence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from xsgent.tui.preferences import load_tui_settings, save_settings

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    base = Settings(api_key=SecretStr("k"), base_url="http://127.0.0.1:1/v1", model="main-m")
    updated = base.model_copy(
        update={
            "branch_model": "sub-m",
            "branch_reasoning_effort": "low",
            "branch_timeout_seconds": 600,
            "max_branch_depth": 2,
            "max_active_branches": 6,
            "branch_inherit_mcp": True,
        }
    )
    save_settings(base, updated)
    loaded = load_tui_settings(base)
    assert loaded.branch_model == "sub-m"
    assert loaded.branch_reasoning_effort == "low"
    assert loaded.branch_timeout_seconds == 600
    assert loaded.max_branch_depth == 2
    assert loaded.max_active_branches == 6
    assert loaded.branch_inherit_mcp is True


async def test_readonly_branch_under_danger_parent_uses_read_only_ask_without_pollution(
    tmp_path: Path,
) -> None:
    """父级 danger-full-access 下新建只读分支不应陷入 read-only+never。"""
    from xsgent.agent.permissions import ApprovalPolicy

    features = AgentFeatures(
        experts={
            "verifier": ExpertSpec(name="verifier", title="验收员", description="只读验收"),
            "explorer": ExpertSpec(
                name="explorer", title="调研员", description="只读调研", tools="inspect"
            ),
            "reader": ExpertSpec(
                name="reader", title="阅读器", description="纯只读", tools="read_only"
            ),
        }
    )
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    parent.set_permission("danger-full-access")
    llm = ScriptedLLM(
        [
            _tool_turn(
                _spawn_call("v1", "验收", "只读检查", role="verifier"),
                _spawn_call("e1", "调研", "只读调研", role="explorer"),
                _spawn_call("r1", "阅读", "纯只读", role="reader"),
            ),
            _final("v1 完成"),
            _final("e1 完成"),
            _final("r1 完成"),
            _final("父完成"),
        ]
    )
    agent = _agent(tmp_path, parent, llm, features=features)
    try:
        assert await agent.run(parent, "运行只读分支") == "父完成"
    finally:
        await agent.aclose()

    children = list(parent.subagent_sessions.values())
    assert len(children) == 3
    for child in children:
        assert child.sandbox_cap is SandboxMode.READ_ONLY
        assert child.permission == PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK)
        assert child.path is not None
        events = _events(child.path)
        assert [e["mode"] for e in events if e.get("type") == "sandbox/mode"] == ["read-only"]
        assert [e["policy"] for e in events if e.get("type") == "approval/policy"] == []
