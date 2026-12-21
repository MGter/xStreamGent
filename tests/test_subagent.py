"""一次性子代理（S0）的单元测试：子会话、限额、并发、审批冒泡、超时与持久化。"""

from __future__ import annotations

import asyncio
import copy
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal, cast

import pytest
from click.testing import CliRunner
from pydantic import SecretStr

from xsgent import cli
from xsgent.agent.approval import (
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalService,
)
from xsgent.agent.loop import Agent, ModelPool
from xsgent.agent.permissions import PermissionState
from xsgent.agent.session import (
    Session,
    SessionError,
    SessionStore,
    create_child_session,
)
from xsgent.agent.subagent import (
    SUBAGENT_SYSTEM_NOTE,
    SUBAGENT_TOOL_NAME,
    SubagentArgs,
    SubagentManager,
)
from xsgent.agent.tools import build_default_registry
from xsgent.config import (
    DEFAULT_MAX_ACTIVE_SUBAGENTS,
    DEFAULT_MAX_SUBAGENT_DEPTH,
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


def _sub_call(
    call_id: str,
    description: str,
    prompt: str,
    *,
    model: str | None = None,
) -> ToolCall:
    payload: dict[str, str] = {"description": description, "prompt": prompt}
    if model is not None:
        payload["model"] = model
    return ToolCall(
        id=call_id,
        name=SUBAGENT_TOOL_NAME,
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
        await asyncio.sleep(0)  # 让并发任务有机会在取剧本前交错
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
    return Agent(
        llm=_llm(llm),
        registry=build_default_registry(tmp_path),
        approval_service=approval,
        on_notice=(notices.append if notices is not None else (lambda _m: None)),
        **kwargs,
    )


def _messages(session: Session) -> list[dict[str, Any]]:
    """把会话消息当普通字典访问（测试断言用）。"""
    return [cast(dict[str, Any], message) for message in session.messages]


def _events(path: Path | None) -> list[dict[str, Any]]:
    assert path is not None
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _child_files(store: SessionStore, parent_id: str) -> list[Path]:
    return [path for path in store.directory.glob("*.jsonl") if path.stem != parent_id]


async def test_subagent_runs_in_child_session_and_returns_only_final_answer(
    tmp_path: Path,
) -> None:
    """父会话调用 subagent：子会话独立 JSONL，只回传最终文本，用量计入父汇总。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    parent_usage_1 = TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    child_usage = TokenUsage(prompt_tokens=20, completion_tokens=10, total_tokens=30)
    parent_usage_2 = TokenUsage(prompt_tokens=30, completion_tokens=20, total_tokens=50)
    llm = ScriptedLLM(
        [
            _tool_turn(_sub_call("c1", "检查配置", "读取 a.txt 并总结"), usage=parent_usage_1),
            _final("子代理结果：A", usage=child_usage),
            _final("父最终：子代理结果：A", usage=parent_usage_2),
        ]
    )
    notices: list[str] = []
    agent = _agent(tmp_path, parent, llm, notices=notices)
    (tmp_path / "a.txt").write_text("A", encoding="utf-8")

    answer = await agent.run(parent, "帮我看看")

    assert answer == "父最终：子代理结果：A"
    assert any("子代理 subagent-1 开始：检查配置" in n for n in notices)
    assert any("子代理 subagent-1 完成：检查配置" in n for n in notices)

    # 父请求带 subagent 工具与说明；子请求不带（默认深度上限 1）也不带说明
    parent_tools = [t["function"]["name"] for t in llm.requests[0]["tools"]]
    assert parent_tools[-1] == SUBAGENT_TOOL_NAME
    assert SUBAGENT_SYSTEM_NOTE in llm.requests[0]["messages"][0]["content"]
    child_tools = [t["function"]["name"] for t in llm.requests[1]["tools"]]
    assert SUBAGENT_TOOL_NAME not in child_tools
    assert SUBAGENT_SYSTEM_NOTE not in llm.requests[1]["messages"][0]["content"]

    # 子会话独立文件与元信息
    child_files = _child_files(store, parent.id)
    assert len(child_files) == 1
    child = store.load(child_files[0].stem)
    assert child.parent_id == parent.id
    assert child.root_id == parent.id
    assert child.depth == 1
    assert child.label == "subagent-1"
    assert child.cwd == parent.cwd
    assert child.permission == parent.permission
    assert child.usage == child_usage
    # 子会话看不到父会话历史，只看到自己的子任务指令
    child_messages = _messages(child)
    child_contents = [m.get("content") for m in child_messages if m.get("role") == "user"]
    assert child_contents == ["读取 a.txt 并总结"]
    assert all(m.get("content") != "帮我看看" for m in child_messages)

    # 父只拿到最终回答作为工具结果
    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0]["content"] == "子代理结果：A"
    # 父自身用量只算自己的轮次；子代理用量单独汇总
    assert parent.usage == parent_usage_1 + parent_usage_2
    assert parent.subagent_usage == child_usage

    events = _events(parent.path)
    completed = [e for e in events if e["type"] == "subagent/completed"]
    assert len(completed) == 1
    assert completed[0]["child_id"] == child.id
    assert completed[0]["label"] == "subagent-1"
    assert completed[0]["status"] == "completed"
    assert completed[0]["usage"]["total_tokens"] == 30
    assert "子代理结果" in completed[0]["summary"]

    # 重放后汇总保持；会话列表/最近会话不包含子会话
    reloaded = store.load(parent.id)
    assert reloaded.subagent_usage == child_usage
    summaries = store.list_sessions()
    assert [s.id for s in summaries] == [parent.id]
    assert store.latest(tmp_path).id == parent.id


async def test_child_cannot_delegate_deeper(tmp_path: Path) -> None:
    """深度达到上限的子代理即使强行调用 subagent 也会被拒绝，不会再建子会话。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    llm = ScriptedLLM(
        [
            _tool_turn(_sub_call("c1", "第一层", "委派两层")),
            _tool_turn(_sub_call("c2", "第二层", "不允许")),
            _final("子代理自己完成"),
            _final("父完成"),
        ]
    )
    agent = _agent(tmp_path, parent, llm)

    answer = await agent.run(parent, "任务")

    assert answer == "父完成"
    child_files = _child_files(store, parent.id)
    assert len(child_files) == 1
    child = store.load(child_files[0].stem)
    tool_messages = [m for m in _messages(child) if m.get("role") == "tool"]
    assert "SUBAGENT_DEPTH_EXCEEDED" in str(tool_messages[-1]["content"])
    # 子代理的第二次请求也没有被 advertise subagent 工具
    child_tools = [t["function"]["name"] for t in llm.requests[2]["tools"]]
    assert SUBAGENT_TOOL_NAME not in child_tools


async def test_parallel_subagents_and_active_limit(tmp_path: Path) -> None:
    """同一回复里多个 subagent 并发执行；超过上限的调用直接拒绝、不排队。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    manager = SubagentManager(max_depth=1, max_active=2, timeout_seconds=5)
    llm = ScriptedLLM(
        [
            _tool_turn(
                _sub_call("c1", "任务一", "做一"),
                _sub_call("c2", "任务二", "做二"),
                _sub_call("c3", "任务三", "做三"),
            ),
            _final("子结果一"),
            _final("子结果二"),
            _final("父汇总完成"),
        ]
    )
    agent = _agent(tmp_path, parent, llm, subagent_manager=manager)

    answer = await agent.run(parent, "三个任务")

    assert answer == "父汇总完成"
    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_messages] == ["c1", "c2", "c3"]
    assert tool_messages[0]["content"] == "子结果一"
    assert tool_messages[1]["content"] == "子结果二"
    assert "AGENT_LIMIT_REACHED" in str(tool_messages[2]["content"])
    # 只有两个子会话真正创建并执行
    assert len(_child_files(store, parent.id)) == 2
    assert manager.active == 0


class BarrierLLM:
    """证明同一轮的多个子代理真正并发：两个子请求必须同时在跑。"""

    def __init__(self) -> None:
        self.parent_requests = 0
        self.child_active = 0
        self.max_child_active = 0
        self.both_started = asyncio.Event()

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        names = [t["function"]["name"] for t in (tools or [])]
        if SUBAGENT_TOOL_NAME in names:
            self.parent_requests += 1
            if self.parent_requests == 1:
                yield TurnComplete(
                    AssistantTurn(
                        content="",
                        tool_calls=[
                            _sub_call("c1", "任务一", "做一"),
                            _sub_call("c2", "任务二", "做二"),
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


async def test_same_turn_concurrent_subagents_overlap(tmp_path: Path) -> None:
    """同一回复里的两个 subagent 应当重叠执行，而不是串行等待。"""
    manager = SubagentManager(max_depth=1, max_active=2, timeout_seconds=5)
    session = Session(
        id="root",
        created_at="2026-12-21T00:00:00+08:00",
        cwd=str(tmp_path),
        permission=PermissionState(),
    )
    llm = BarrierLLM()
    agent = _agent(tmp_path, session, llm, subagent_manager=manager)

    answer = await agent.run(session, "并行")

    assert answer == "父完成"
    assert llm.max_child_active == 2
    tool_messages = [m for m in _messages(session) if m.get("role") == "tool"]
    assert any("结果:做一" in str(m["content"]) for m in tool_messages)
    assert any("结果:做二" in str(m["content"]) for m in tool_messages)
    assert manager.active == 0


async def test_subagent_approval_bubbles_with_source_label(tmp_path: Path) -> None:
    """子代理越权请求走父级应答者，带来源标签、只作用于本次调用且被拒后不执行。"""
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
            _tool_turn(_sub_call("c1", "越权任务", "执行一条命令")),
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
    await agent.run(parent, "任务")

    # 子代理内部阶段不覆盖父级的“调用工具 subagent”，只有审批等待暂停父级状态行
    assert (StatusPhase.AWAITING_APPROVAL, "run_command") in statuses
    assert (StatusPhase.TOOL_RUNNING, SUBAGENT_TOOL_NAME) in statuses
    assert len(requests) == 1
    assert requests[0].agent == "subagent-1"
    child = store.load(_child_files(store, parent.id)[0].stem)
    assert requests[0].session_id == child.id
    assert requests[0].requested_mode is not None
    assert requests[0].requested_mode.value == "danger-full-access"
    child_tools = [m for m in _messages(child) if m.get("role") == "tool"]
    assert "审批被拒绝" in str(child_tools[0]["content"])
    # 子代理权限仍是父级快照，没有被本次升权放大
    assert child.permission == parent.permission
    child_events = _events(child.path)
    asked = [e for e in child_events if e["type"] == "approval/asked"]
    decided = [e for e in child_events if e["type"] == "approval/decided"]
    assert asked and asked[0]["agent"] == "subagent-1"
    assert decided and decided[0]["outcome"] == "rejected"


async def test_child_approval_service_shares_dispatch_lock(tmp_path: Path) -> None:
    """父会话与子会话的审批请求共用一把分发锁：同时只弹一个提示。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    child = create_child_session(parent, label="subagent-1")
    active = 0
    peak = 0

    async def responder(request: ApprovalRequest) -> ApprovalOutcome:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return ApprovalOutcome.REJECTED

    parent_service = ApprovalService(parent, [responder])
    child_service = parent_service.child(child)
    parent_service.begin_turn()
    child_service.begin_turn()
    parent_req = parent_service.create_request(tool_name="write_file")
    child_req = child_service.create_request(tool_name="write_file", agent="subagent-1")
    outcomes = await asyncio.gather(
        parent_service.request(parent_req), child_service.request(child_req)
    )
    assert outcomes == [ApprovalOutcome.REJECTED, ApprovalOutcome.REJECTED]
    assert peak == 1


async def test_subagent_timeout_releases_slot(tmp_path: Path) -> None:
    """子代理超时会被取消并释放名额，后续调用仍可成功。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    manager = SubagentManager(max_depth=1, max_active=1, timeout_seconds=0.05)
    llm = ScriptedLLM(
        [
            _tool_turn(_sub_call("c1", "会卡住", "一直等")),
            "HANG",
            _tool_turn(_sub_call("c2", "第二个", "正常完成")),
            _final("成功"),
            _final("父完成"),
        ]
    )
    agent = _agent(tmp_path, parent, llm, subagent_manager=manager)

    answer = await agent.run(parent, "任务")

    assert answer == "父完成"
    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert "SUBAGENT_TIMEOUT" in str(tool_messages[0]["content"])
    assert tool_messages[1]["content"] == "成功"
    assert manager.active == 0
    completed = [e for e in _events(parent.path) if e["type"] == "subagent/completed"]
    assert [e["status"] for e in completed] == ["timeout", "completed"]


async def test_subagent_failure_returns_error_and_records(tmp_path: Path) -> None:
    """子代理执行抛错时父级拿到带错误码的失败结果，并记录 failed 事件。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    llm = ScriptedLLM(
        [
            _tool_turn(_sub_call("c1", "会失败", "跑")),
            RuntimeError("模型炸了"),
            _final("父知道失败了"),
        ]
    )
    agent = _agent(tmp_path, parent, llm)

    answer = await agent.run(parent, "任务")

    assert answer == "父知道失败了"
    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert "SUBAGENT_FAILED" in str(tool_messages[0]["content"])
    assert "模型炸了" in str(tool_messages[0]["content"])
    completed = [e for e in _events(parent.path) if e["type"] == "subagent/completed"]
    assert completed[0]["status"] == "failed"


async def test_invalid_subagent_arguments_do_not_create_child(tmp_path: Path) -> None:
    """参数不合法时直接返回错误，不占名额也不创建子会话。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    bad = ToolCall(
        id="c1",
        name=SUBAGENT_TOOL_NAME,
        arguments=json.dumps({"description": "   "}),
    )
    llm = ScriptedLLM([_tool_turn(bad), _final("父收到参数错误")])
    manager = SubagentManager()
    agent = _agent(tmp_path, parent, llm, subagent_manager=manager)

    await agent.run(parent, "任务")

    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert "subagent 的参数不合法" in str(tool_messages[0]["content"])
    assert _child_files(store, parent.id) == []
    assert manager.active == 0
    assert SubagentArgs.model_validate({"description": "任务", "prompt": "内容"}).prompt == "内容"


class HangChildLLM:
    """父请求委派一次；子请求挂起并发出已开始信号，供取消测试使用。"""

    def __init__(self) -> None:
        self.child_started = asyncio.Event()

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        names = [t["function"]["name"] for t in (tools or [])]
        if SUBAGENT_TOOL_NAME in names:
            yield TurnComplete(
                AssistantTurn(
                    content="",
                    tool_calls=[_sub_call("c1", "挂起任务", "一直等")],
                )
            )
            return
        self.child_started.set()
        await asyncio.Event().wait()


async def test_cancelled_parent_records_cancelled_and_releases(tmp_path: Path) -> None:
    """父任务被取消时子代理随取消传播，记录 cancelled 事件并释放名额。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    manager = SubagentManager(max_depth=1, max_active=1, timeout_seconds=60)
    llm = HangChildLLM()
    agent = _agent(tmp_path, parent, llm, subagent_manager=manager)

    task = asyncio.create_task(agent.run(parent, "任务"))
    await asyncio.wait_for(llm.child_started.wait(), timeout=1.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert manager.active == 0
    completed = [e for e in _events(parent.path) if e["type"] == "subagent/completed"]
    assert completed and completed[-1]["status"] == "cancelled"


def test_subagent_manager_validation() -> None:
    """深度、活跃上限与超时都必须合法。"""
    with pytest.raises(ValueError, match="max_depth"):
        SubagentManager(max_depth=-1)
    with pytest.raises(ValueError, match="max_active"):
        SubagentManager(max_active=0)
    with pytest.raises(ValueError, match="timeout"):
        SubagentManager(timeout_seconds=0)
    manager = SubagentManager(max_depth=1, max_active=1)
    assert manager.try_acquire() is True
    assert manager.try_acquire() is False
    assert "AGENT_LIMIT_REACHED" in manager.limit_error()
    manager.release()
    with pytest.raises(RuntimeError):
        manager.release()


def test_child_session_meta_roundtrip_and_listing(tmp_path: Path) -> None:
    """子会话 meta 可重放；父会话与子会话都按原字段恢复。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    parent.set_permission("read-only")
    child = create_child_session(parent, label="subagent-1")

    assert child.parent_id == parent.id
    assert child.root_id == parent.id
    assert child.depth == 1
    assert child.label == "subagent-1"
    loaded = store.load(child.id)
    assert loaded.parent_id == parent.id
    assert loaded.root_id == parent.id
    assert loaded.depth == 1
    assert loaded.label == "subagent-1"
    assert loaded.permission == parent.permission == PermissionState.from_preset("read-only")
    assert [s.id for s in store.list_sessions()] == [parent.id]


def test_invalid_child_meta_and_subagent_usage_raise(tmp_path: Path) -> None:
    """非法子会话 meta 与非法子代理用量事件加载时报 SessionError。"""
    store = SessionStore(tmp_path / "sessions")
    root = store.create(tmp_path)

    bad_meta_id = "20261221-000000-aaaaaa"
    bad_meta_path = store.path_for(bad_meta_id)
    bad_meta_path.write_text(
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


def test_subagent_config_defaults_env_and_file(tmp_path: Path) -> None:
    """子代理配置项：默认值、环境变量、配置文件与非法值。"""
    missing = tmp_path / "none.toml"
    defaults = load_settings(env={"XSGENT_API_KEY": "k"}, path=missing)
    assert defaults.max_subagent_depth == DEFAULT_MAX_SUBAGENT_DEPTH == 1
    assert defaults.max_active_subagents == DEFAULT_MAX_ACTIVE_SUBAGENTS == 4
    assert defaults.subagent_timeout_seconds == DEFAULT_SUBAGENT_TIMEOUT_SECONDS == 600

    env_settings = load_settings(
        env={
            "XSGENT_API_KEY": "k",
            "XSGENT_MAX_SUBAGENT_DEPTH": "2",
            "XSGENT_MAX_ACTIVE_SUBAGENTS": "6",
            "XSGENT_SUBAGENT_TIMEOUT_SECONDS": "30",
        },
        path=missing,
    )
    assert env_settings.max_subagent_depth == 2
    assert env_settings.max_active_subagents == 6
    assert env_settings.subagent_timeout_seconds == 30

    path = tmp_path / "config.toml"
    path.write_text(
        'api_key = "file-key"\n'
        "max_subagent_depth = 3\n"
        "max_active_subagents = 5\n"
        "subagent_timeout_seconds = 45\n",
        encoding="utf-8",
    )
    file_settings = load_settings(env={}, path=path)
    assert file_settings.max_subagent_depth == 3
    assert file_settings.max_active_subagents == 5
    assert file_settings.subagent_timeout_seconds == 45

    with pytest.raises(ConfigError, match="XSGENT_MAX_ACTIVE_SUBAGENTS"):
        load_settings(
            env={"XSGENT_API_KEY": "k", "XSGENT_MAX_ACTIVE_SUBAGENTS": "0"},
            path=missing,
        )


async def test_subagent_explicit_model_uses_factory_and_persists(
    tmp_path: Path,
) -> None:
    """subagent 参数里的 model 优先于父会话覆盖，使用独立客户端并持久化到子会话。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    parent.set_model("parent-override")
    parent_llm = ScriptedLLM(
        [
            _tool_turn(_sub_call("c1", "换模型", "用子模型算", model="child-model")),
            _final("父完成"),
        ]
    )
    child_llm = ScriptedLLM([_final("子模型结果", usage=TokenUsage(7, 3, 10))])
    factory_calls: list[str] = []

    def factory(name: str) -> LLM:
        factory_calls.append(name)
        return _llm(child_llm)

    notices: list[str] = []
    agent = _agent(
        tmp_path,
        parent,
        parent_llm,
        notices=notices,
        model="parent-override",
        llm_factory=factory,
    )

    answer = await agent.run(parent, "任务")
    await agent.aclose()

    assert answer == "父完成"
    assert factory_calls == ["child-model"]
    assert len(parent_llm.requests) == 2
    assert len(child_llm.requests) == 1
    assert any("子代理 subagent-1 开始：换模型（模型：child-model）" in n for n in notices)
    child = store.load(_child_files(store, parent.id)[0].stem)
    assert child.model == "child-model"
    events = _events(parent.path)
    started = [e for e in events if e["type"] == "subagent/started"]
    completed = [e for e in events if e["type"] == "subagent/completed"]
    assert started[0]["model"] == "child-model"
    assert completed[0]["model"] == "child-model"
    assert parent.subagent_usage == TokenUsage(7, 3, 10)


async def test_subagent_inherits_parent_session_model_without_factory(
    tmp_path: Path,
) -> None:
    """未传 model 时继承父会话覆盖的模型；不会触发模型工厂。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    parent.set_model("parent-override")
    shared_llm = ScriptedLLM(
        [
            _tool_turn(_sub_call("c1", "继承模型", "做")),
            _final("子用继承模型完成"),
            _final("父完成"),
        ]
    )
    calls: list[str] = []

    def factory(name: str) -> LLM:
        calls.append(name)
        raise AssertionError("继承父模型不应创建新客户端")

    notices: list[str] = []
    agent = _agent(
        tmp_path,
        parent,
        shared_llm,
        notices=notices,
        model="parent-override",
        llm_factory=factory,
    )

    answer = await agent.run(parent, "任务")
    await agent.aclose()

    assert answer == "父完成"
    assert calls == []
    assert len(shared_llm.requests) == 3  # 父、子、父共用同一个客户端
    child = store.load(_child_files(store, parent.id)[0].stem)
    assert child.model == "parent-override"
    assert any("（模型：parent-override）" in n for n in notices)


async def test_subagent_explicit_model_without_factory_fails_cleanly(
    tmp_path: Path,
) -> None:
    """没有模型工厂却要求切换模型：返回 SUBAGENT_MODEL_UNAVAILABLE 且不建子会话。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    llm = ScriptedLLM(
        [
            _tool_turn(_sub_call("c1", "换不了", "做", model="other-model")),
            _final("父完成"),
        ]
    )
    agent = _agent(tmp_path, parent, llm)

    answer = await agent.run(parent, "任务")

    assert answer == "父完成"
    tool_messages = [m for m in _messages(parent) if m.get("role") == "tool"]
    assert "SUBAGENT_MODEL_UNAVAILABLE" in str(tool_messages[0]["content"])
    assert _child_files(store, parent.id) == []
    assert agent._subagents.active == 0


async def test_model_pool_caches_and_closes_only_created_clients() -> None:
    """模型池复用默认客户端、按模型名缓存新客户端，关闭时只关自己创建的。"""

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
    assert [client.name for client in created] == ["m1"]

    await pool.aclose()

    assert created[0].closed is True
    assert default.closed is False


def test_normalize_model_name_and_subagent_arg_validation() -> None:
    """模型名校验：去空白、拒绝空值/超长/控制字符；subagent model 参数复用校验。"""
    assert normalize_model_name("  gpt-x  ") == "gpt-x"
    with pytest.raises(ValueError, match="不能为空"):
        normalize_model_name("   ")
    with pytest.raises(ValueError, match="不能超过"):
        normalize_model_name("x" * (MAX_MODEL_NAME_LENGTH + 1))
    with pytest.raises(ValueError, match="控制字符"):
        normalize_model_name("bad\nname")
    args = SubagentArgs.model_validate({"description": "d", "prompt": "p", "model": "  m-1 "})
    assert args.model == "m-1"
    assert SubagentArgs.model_validate({"description": "d", "prompt": "p"}).model is None
    with pytest.raises(ValueError, match="model"):
        SubagentArgs.model_validate({"description": "d", "prompt": "p", "model": " "})


def test_session_model_event_persists_replays_and_validates(tmp_path: Path) -> None:
    """会话模型覆盖写入 session/model 事件、可清除并随会话重放；非法值报错。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    assert session.model is None

    assert session.set_model("  m-1 ") is True
    assert session.model == "m-1"
    assert session.set_model("m-1") is False
    events = _events(session.path)
    assert events[-1]["type"] == "session/model"
    assert events[-1]["model"] == "m-1"
    assert store.load(session.id).model == "m-1"

    assert session.set_model(None) is True
    assert session.model is None
    assert store.load(session.id).model is None

    with pytest.raises(ValueError, match="不能为空"):
        session.set_model("  ")
    with pytest.raises(ValueError, match="控制字符"):
        session.set_model("bad\tname")

    corrupt = store.create(tmp_path)
    store.append_event(corrupt.id, {"type": "session/model", "model": 123})
    with pytest.raises(SessionError, match="模型名不合法"):
        store.load(corrupt.id)


class CLIFakeLLM:
    """CLI 端到端测试用：自动回答标题请求，其余按 ScriptedLLM 剧本走。"""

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


def test_cli_run_uses_one_shot_subagent(monkeypatch: Any, tmp_path: Path) -> None:
    """xsgent run 走一次性子代理；子会话独立落盘且能从默认配置启用。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    settings = Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )
    fake = CLIFakeLLM(
        [
            _tool_turn(_sub_call("c1", "子任务", "算一下")),
            _final("子结果"),
            _final("父完成"),
        ]
    )
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    monkeypatch.setattr(cli, "LLM", lambda settings: fake)

    result = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "任务"])

    assert result.exit_code == 0, result.output
    assert "父完成" in result.output
    assert "子代理 subagent-1 开始：子任务" in result.output
    sessions_dir = Path(os.environ["XSGENT_HOME"]) / "sessions"
    files = list(sessions_dir.glob("*.jsonl"))
    assert len(files) == 2
    metas = [json.loads(path.read_text(encoding="utf-8").splitlines()[0]) for path in files]
    children = [meta for meta in metas if meta.get("parent_id")]
    assert len(children) == 1
    assert children[0]["label"] == "subagent-1"
    assert children[0]["depth"] == 1


def test_cli_model_slash_command_sets_session_and_uses_it(monkeypatch: Any, tmp_path: Path) -> None:
    """/model 查看/切换当前会话模型：持久化到 session/model，下一次请求用新模型。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: False)
    settings = Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )
    monkeypatch.setattr(cli, "load_settings", lambda: settings)
    fake = CLIFakeLLM([_final("模型切换后的回复")])
    seen_models: list[str] = []

    def make_llm(turn_settings: Settings) -> Any:
        seen_models.append(turn_settings.model)
        return fake

    monkeypatch.setattr(cli, "LLM", make_llm)
    lines = iter(["/model", "/model alt-model", "/session", "hi", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    result = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "当前模型：test-model（来源：全局默认" in result.output
    assert "会话模型已切换为：alt-model" in result.output
    assert "模型：alt-model（会话指定；全局默认：test-model）" in result.output
    assert "模型切换后的回复" in result.output
    assert seen_models == ["alt-model"]

    store = SessionStore(Path(os.environ["XSGENT_HOME"]) / "sessions")
    summaries = store.list_sessions()
    assert len(summaries) == 1
    loaded = store.load(summaries[0].id)
    assert loaded.model == "alt-model"
    model_events = [e for e in _events(loaded.path) if e["type"] == "session/model"]
    assert [e["model"] for e in model_events] == ["alt-model"]


def test_cli_child_session_chat_sets_subagent_model(monkeypatch: Any, tmp_path: Path) -> None:
    """在子代理自己的聊天对话里用 /model 指定模型，覆盖并持久化到该子会话。"""
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "xsgent-home"))
    monkeypatch.setattr(cli, "_stdin_is_interactive", lambda: False)
    settings = Settings(
        api_key=SecretStr("test-key"),
        base_url="http://test.example/v1",
        model="test-model",
    )
    monkeypatch.setattr(cli, "load_settings", lambda: settings)

    run_fake = CLIFakeLLM(
        [
            _tool_turn(_sub_call("c1", "子任务", "做")),
            _final("子结果"),
            _final("父完成"),
        ]
    )
    monkeypatch.setattr(cli, "LLM", lambda _settings: run_fake)
    first = CliRunner().invoke(cli.main, ["run", "--cwd", str(tmp_path), "任务"])
    assert first.exit_code == 0, first.output

    sessions_dir = Path(os.environ["XSGENT_HOME"]) / "sessions"
    child_id = ""
    for path in sessions_dir.glob("*.jsonl"):
        meta = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
        if meta.get("parent_id"):
            child_id = path.stem
            break
    assert child_id

    chat_fake = CLIFakeLLM([_final("子会话继续完成")])
    seen_models: list[str] = []

    def make_chat_llm(turn_settings: Settings) -> Any:
        seen_models.append(turn_settings.model)
        return chat_fake

    monkeypatch.setattr(cli, "LLM", make_chat_llm)
    lines = iter(["/model child-chat-model", "继续", "/exit"])
    monkeypatch.setattr(cli, "_read_line", lambda _name: next(lines))

    second = CliRunner().invoke(cli.main, ["chat", "--cwd", str(tmp_path), "--session", child_id])

    assert second.exit_code == 0, second.output
    assert "会话模型已切换为：child-chat-model" in second.output
    assert "子会话继续完成" in second.output
    assert seen_models == ["child-chat-model"]
    store = SessionStore(sessions_dir)
    child = store.load(child_id)
    assert child.model == "child-chat-model"
    assert any(
        e["type"] == "session/model" and e["model"] == "child-chat-model"
        for e in _events(child.path)
    )


class StreamProbeLLM(ScriptedLLM):
    """每个文本增量被消费后，记录父会话里子代理记录的 stream 快照。"""

    def __init__(self, turns: list[Any], parent: Session) -> None:
        super().__init__(turns)
        self.parent = parent
        self.snapshots: list[Any] = []

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        async for event in super().stream_turn(messages, tools):
            yield event
            if isinstance(event, TextDelta):
                records = list(self.parent.subagents.values())
                self.snapshots.append(records[0].get("stream") if records else None)


async def test_subagent_streaming_text_recorded_per_reply(tmp_path: Path) -> None:
    """子代理逐字文本累计进内存记录；下一条回复按子会话消息数从头累计，且不落盘。"""
    store = SessionStore(tmp_path / "sessions")
    parent = store.create(tmp_path)
    (tmp_path / "a.txt").write_text("A", encoding="utf-8")
    read = ToolCall(id="r1", name="read_file", arguments='{"path": "a.txt"}')
    llm = StreamProbeLLM(
        [
            _tool_turn(_sub_call("c1", "读文件", "读 a.txt")),
            [
                TextDelta("先"),
                TextDelta("读"),
                TurnComplete(AssistantTurn(content="先读", tool_calls=[read]), usage=None),
            ],
            [TextDelta("内容"), TextDelta("是A"), *_final("内容是A")[1:]],
            _final("完成"),
        ],
        parent,
    )
    await _agent(tmp_path, parent, llm).run(parent, "go")

    # 子会话：委派任务(1) → 第一条回复基于 1 条消息；工具结果后基于 3 条消息
    # 最后一个是父代理自己的“完成”：父的文本不写进子代理记录，结束后记录已换成完成事件
    assert llm.snapshots == [(1, "先"), (1, "先读"), (3, "内容"), (3, "内容是A"), None]
    (child_id,) = parent.subagent_sessions
    assert parent.subagents[child_id]["status"] == "completed"
    assert "stream" not in parent.subagents[child_id]
    assert all("stream" not in event for event in _events(parent.path))


async def test_subagent_role_applies_expert_scope_and_persona(tmp_path: Path) -> None:
    """subagent(role=...)：只读专家看不到写工具，系统提示词带角色设定与默认 skill。"""
    from xsgent.agent.experts import AgentFeatures, ExpertSpec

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
    call = ToolCall(
        id="s1",
        name=SUBAGENT_TOOL_NAME,
        arguments=json.dumps({"description": "分析", "prompt": "看看", "role": "cpp-expert"}),
    )
    llm = ScriptedLLM([_tool_turn(call), _final("子结论"), _final("父结论")])
    session = SessionStore().create(tmp_path)
    agent = _agent(tmp_path, session, llm, features=features)
    assert await agent.run(session, "委派") == "父结论"
    parent_prompt = llm.requests[0]["messages"][0]["content"]
    assert "# Experts" in parent_prompt and "`cpp-expert`" in parent_prompt
    child = llm.requests[1]
    child_tools = {tool["function"]["name"] for tool in child["tools"]}
    assert "read_file" in child_tools and "write_file" not in child_tools
    assert "run_command" not in child_tools
    system = child["messages"][0]["content"]
    assert "# Role: C/C++ 专家" in system and "cpp-build 手册正文" in system
    assert any(info["label"].startswith("cpp-expert-") for info in session.subagents.values())


async def test_subagent_unknown_role(tmp_path: Path) -> None:
    call = ToolCall(
        id="s1",
        name=SUBAGENT_TOOL_NAME,
        arguments=json.dumps({"description": "x", "prompt": "y", "role": "nobody"}),
    )
    llm = ScriptedLLM([_tool_turn(call), _final("好")])
    session = SessionStore().create(tmp_path)
    agent = _agent(tmp_path, session, llm)
    await agent.run(session, "委派")
    results = [m for m in session.messages if m["role"] == "tool"]
    assert "SUBAGENT_UNKNOWN_ROLE" in str(results[0]["content"])
