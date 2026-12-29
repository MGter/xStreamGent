"""Agent 主循环的单元测试：用脚本化的假 LLM，不访问网络。"""

from __future__ import annotations

import asyncio  # 并发测试
import copy  # 深拷贝，保存请求时的消息快照
import json  # 构造工具参数
from collections.abc import AsyncIterator, Callable  # 假 LLM 的返回类型
from pathlib import Path  # 临时工作目录类型
from typing import Any, cast  # Any=任意类型；cast=类型检查器断言

import pytest  # 测试框架
from _runtime_factories import make_agent
from pydantic import BaseModel  # 测试工具参数

from xsgent.agent.approval import (
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalService,
)
from xsgent.agent.context import estimate_messages_tokens  # 估算上下文 Token
from xsgent.agent.loop import AgentError  # 被测类与错误类型
from xsgent.agent.permissions import (  # 权限状态
    ApprovalPolicy,
    PermissionState,
    SandboxMode,
)
from xsgent.agent.session import Session, SessionStore  # 会话与持久化
from xsgent.agent.tools import build_default_registry  # 工具注册表
from xsgent.llm import (  # 流式事件与数据结构
    LLM,
    AssistantTurn,
    StreamEvent,
    TextDelta,
    TokenUsage,
    ToolCall,
    TurnComplete,
)
from xsgent.prompt import build_system_prompt  # 用于计算上下文预算
from xsgent.status import StatusPhase  # 任务活动阶段


class ScriptedLLM:
    """按剧本依次返回预设事件序列的假 LLM；同时记录每次请求。

    用法：ScriptedLLM([[第一轮事件...], [第二轮事件...], ...])
    每次 Agent 调用 stream_turn，就弹出剧本里的下一轮事件。
    """

    def __init__(self, turns: list[list[StreamEvent]]) -> None:
        self._turns = list(turns)
        self.requests: list[dict[str, Any]] = []  # 记录每次请求的消息和工具列表

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        # deepcopy：Agent 之后还会修改 messages，先快照下来供断言
        self.requests.append({"messages": copy.deepcopy(messages), "tools": tools})
        events = self._turns.pop(0)  # 取出这一轮的预设事件
        for event in events:
            yield event


def _turn(
    text: str = "",
    tool_calls: list[ToolCall] | None = None,
    *,
    usage: TokenUsage | None = None,
) -> list[StreamEvent]:
    """造一轮模型回复：文本（可选）+ 工具调用（可选）+ 用量（可选）。"""
    events: list[StreamEvent] = []
    if text:
        events.append(TextDelta(text))  # 模拟文本流式输出
    events.append(
        TurnComplete(
            AssistantTurn(content=text, tool_calls=tool_calls or []),
            usage=usage,  # 没传就是 None（服务端不返回用量的情况）
        )
    )
    return events


def _llm(scripted: ScriptedLLM) -> LLM:
    """把假 LLM 转成 LLM 类型：只在类型检查时生效，运行时还是假对象。"""
    return cast(LLM, scripted)


def _session(tmp_path: Path, permission: PermissionState | None = None) -> Session:
    """造一个只存在于内存里的测试会话。"""
    return Session(
        id="test-session",
        created_at="2026-12-20T00:00:00+08:00",
        cwd=str(tmp_path),
        permission=permission if permission is not None else PermissionState(),
    )


def _service(
    session: Session, *outcomes: ApprovalOutcome
) -> tuple[ApprovalService, list[ApprovalRequest]]:
    """造一个按顺序返回结果的审批服务，并记录收到的审批请求。"""
    requests: list[ApprovalRequest] = []
    queue = list(outcomes) or [ApprovalOutcome.ALLOWED_ONCE]

    async def respond(request: ApprovalRequest) -> ApprovalOutcome:
        requests.append(request)
        return queue.pop(0) if queue else ApprovalOutcome.ALLOWED_ONCE

    return ApprovalService(session, [respond]), requests


def _forbidden_service(session: Session) -> ApprovalService:
    """造一个不该被询问的审批服务：一旦被调用就测试失败。"""

    async def respond(request: ApprovalRequest) -> ApprovalOutcome:
        raise AssertionError("不应该触发审批")

    return ApprovalService(session, [respond])


async def test_executes_tool_then_returns_final_answer(tmp_path: Path) -> None:
    """第一轮调用 write_file，第二轮给出最终文本：循环应正确执行并结束。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "a.txt", "content": "hi"}),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="已经写好。")])
    registry = build_default_registry(tmp_path)
    session = _session(tmp_path)

    texts: list[str] = []
    tool_calls_seen: list[ToolCall] = []
    tool_results_seen: list[str] = []

    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=_forbidden_service(session),
        on_text=texts.append,
        on_tool_call=tool_calls_seen.append,
        on_tool_result=lambda call, result: tool_results_seen.append(result),
    )
    answer = await agent.run(session, "创建 a.txt")

    # 最终回答和文件内容都符合预期
    assert answer == "已经写好。"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "hi"
    # 工作区内的普通写入不再触发审批
    # 回调被正确触发
    assert texts == ["已经写好。"]
    assert tool_calls_seen == [call]
    assert tool_results_seen == ["已写入 a.txt（2 字符）"]

    # 第二次请求的 messages：系统提示 + 用户问题 + assistant 工具调用 + tool 结果
    second = scripted.requests[1]["messages"]
    assistant = second[-2]
    assert assistant["role"] == "assistant"
    assert assistant["tool_calls"][0]["id"] == "c1"
    assert assistant["tool_calls"][0]["function"]["name"] == "write_file"
    assert second[-1] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "已写入 a.txt（2 字符）",
    }
    # 普通主会话仅暴露蜂群入口，切换后才加载任务板工具。
    tool_names = [tool["function"]["name"] for tool in scripted.requests[0]["tools"]]
    assert tool_names == [
        "read_file",
        "write_file",
        "edit_file",
        "multi_edit",
        "run_command",
        "ssh_exec",
        "grep",
        "glob",
        "list_dir",
        "outline",
        "read_symbol",
        "find_symbol",
        "calculate",
        "data_analyze",
        "result_read",
        "result_search",
        "command_output",
        "command_kill",
        "diagnose",
        "verify",
        "task_contract_plan",
        "merge_queue_submit",
        "merge_queue_process",
        "merge_queue_status",
        "merge_queue_deliver",
        "checkpoint_create",
        "checkpoint_restore",
        "checkpoint_list",
        "task_lease_acquire",
        "task_lease_renew",
        "task_lease_validate",
        "task_lease_status",
        "failure_replay",
        "external_op_check",
        "checkpoint_fork",
        "git_bisect_locate",
        "delta_debug",
        "differential_test",
        "mutation_test",
        "property_test",
        "speculate_hypotheses",
        "record_replay",
        "git_rerere_reuse",
        "metrics_report",
        "todo_write",
        "sleep",
        "schedule",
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
    ]


async def test_denied_approval_skips_tool_and_tells_model(tmp_path: Path) -> None:
    """升权审批被拒绝：工具不执行，拒绝信息作为 tool 结果回传给模型。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps(
            {
                "path": "../denied.txt",
                "content": "should not exist",
                "sandbox_permissions": "danger-full-access",
                "justification": "需要写到工作区外",
            }
        ),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="好的，没有写入。")])
    registry = build_default_registry(tmp_path)
    session = _session(tmp_path)
    service, _ = _service(session, ApprovalOutcome.REJECTED)

    agent = make_agent(llm=_llm(scripted), registry=registry, approval_service=service)
    answer = await agent.run(session, "写一个文件")

    assert answer == "好的，没有写入。"
    assert not (tmp_path.parent / "denied.txt").exists()  # 文件确实没有创建
    tool_message = scripted.requests[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    assert "拒绝" in tool_message["content"]  # 模型知道这次调用被拒绝了


async def test_tool_failure_is_sent_back_to_model(tmp_path: Path) -> None:
    """工具失败（文件不存在）不崩溃，错误文本回传给模型后继续对话。"""
    call = ToolCall(
        id="c1",
        name="read_file",
        arguments=json.dumps({"path": "missing.txt"}),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="文件不存在。")])
    registry = build_default_registry(tmp_path)
    session = _session(tmp_path)

    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=_forbidden_service(session),
    )
    answer = await agent.run(session, "读一下 missing.txt")

    assert answer == "文件不存在。"
    tool_message = scripted.requests[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    assert "文件不存在" in tool_message["content"]


async def test_multiple_tool_calls_in_one_turn(tmp_path: Path) -> None:
    """同一轮里的多个工具调用按顺序执行，各自的结果配对到自己的 id。"""
    call1 = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "one.txt", "content": "1"}),
    )
    call2 = ToolCall(
        id="c2",
        name="write_file",
        arguments=json.dumps({"path": "two.txt", "content": "2"}),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call1, call2]), _turn(text="两个都写了。")])
    registry = build_default_registry(tmp_path)
    session = _session(tmp_path)

    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=_forbidden_service(session),
    )
    answer = await agent.run(session, "写两个文件")

    assert answer == "两个都写了。"
    assert (tmp_path / "one.txt").read_text(encoding="utf-8") == "1"
    assert (tmp_path / "two.txt").read_text(encoding="utf-8") == "2"
    tail = scripted.requests[1]["messages"][-2:]  # 两条 tool 消息
    assert [m["tool_call_id"] for m in tail] == ["c1", "c2"]
    assert "已写入" in tail[0]["content"] and "已写入" in tail[1]["content"]


async def test_unknown_tool_is_reported_without_approval(tmp_path: Path) -> None:
    """模型调用不存在的工具：不弹审批，错误回传给模型。"""
    call = ToolCall(id="c1", name="delete_everything", arguments="{}")
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="那个工具不可用。")])
    registry = build_default_registry(tmp_path)
    session = _session(tmp_path)

    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=_forbidden_service(session),
    )
    await agent.run(session, "试试未知工具")

    tool_message = scripted.requests[1]["messages"][-1]
    assert "未知工具" in tool_message["content"]


async def test_max_turns_raises_agent_error(tmp_path: Path) -> None:
    """模型一直要求调用工具时，到达最大轮数后抛出 AgentError。"""
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    call = ToolCall(id="c1", name="read_file", arguments=json.dumps({"path": "a.txt"}))
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(tool_calls=[call])])
    registry = build_default_registry(tmp_path)
    session = _session(tmp_path)

    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=_forbidden_service(session),
        max_turns=2,
    )

    with pytest.raises(AgentError, match="最大模型请求次数 2"):
        await agent.run(session, "一直读文件")
    assert len(scripted.requests) == 2  # 只请求了两次，没有无限循环


async def test_unexpected_tool_exception_is_returned_to_model(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """工具实现里的意外异常也会变成错误文本，而不是让循环崩掉。"""

    async def broken_execute(self: Any, name: str, arguments: str, *, policy: Any = None) -> str:
        raise RuntimeError("boom")

    # monkeypatch 临时替换注册表的 execute 方法
    monkeypatch.setattr("xsgent.agent.tools.ToolRegistry.execute", broken_execute)
    call = ToolCall(id="c1", name="read_file", arguments=json.dumps({"path": "a.txt"}))
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="工具出错了。")])
    registry = build_default_registry(tmp_path)
    session = _session(tmp_path)

    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=_forbidden_service(session),
    )
    answer = await agent.run(session, "读文件")

    assert answer == "工具出错了。"
    tool_message = scripted.requests[1]["messages"][-1]
    assert "RuntimeError" in tool_message["content"]
    assert "boom" in tool_message["content"]


async def test_read_only_denies_write_without_asking(tmp_path: Path) -> None:
    """只读模式：write_file 被直接拒绝，不触发审批，也不写文件。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "a.txt", "content": "x"}),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="当前是只读模式。")])
    registry = build_default_registry(tmp_path)
    session = _session(tmp_path, PermissionState(SandboxMode.READ_ONLY))

    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=_forbidden_service(session),
    )
    answer = await agent.run(session, "写文件")

    assert answer == "当前是只读模式。"
    assert not (tmp_path / "a.txt").exists()  # 文件没有被写入
    tool_message = scripted.requests[1]["messages"][-1]
    assert "read-only" in tool_message["content"]
    assert "file-write denied under read-only mode" in tool_message["content"]


async def test_read_only_allows_read_file(tmp_path: Path) -> None:
    """只读模式：read_file 不受影响，仍然自动放行。"""
    (tmp_path / "a.txt").write_text("hi", encoding="utf-8")
    call = ToolCall(id="c1", name="read_file", arguments=json.dumps({"path": "a.txt"}))
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="读到了 hi。")])
    registry = build_default_registry(tmp_path)
    session = _session(tmp_path, PermissionState(SandboxMode.READ_ONLY))

    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=_forbidden_service(session),
    )
    answer = await agent.run(session, "读文件")

    assert answer == "读到了 hi。"
    assert scripted.requests[1]["messages"][-1]["content"] == "     1\thi"


async def test_danger_full_access_skips_approval(tmp_path: Path) -> None:
    """危险模式：write_file 直接执行，不请求审批。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps({"path": "a.txt", "content": "x"}),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="写好了。")])
    registry = build_default_registry(tmp_path, confine_to_root=False)
    session = _session(
        tmp_path, PermissionState(SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.NEVER)
    )

    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=_forbidden_service(session),
    )
    answer = await agent.run(session, "写文件")

    assert answer == "写好了。"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x"


async def test_never_approval_policy_rejects_without_asking(tmp_path: Path) -> None:
    """workspace-write + approval=never：升权请求被自动拒绝，不询问应答者。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps(
            {
                "path": "../outside.txt",
                "content": "x",
                "sandbox_permissions": "danger-full-access",
                "justification": "需要写到工作区外",
            }
        ),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="审批被拒绝。")])
    session = _session(
        tmp_path,
        PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.NEVER),
    )
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
    )

    answer = await agent.run(session, "写文件")

    assert answer == "审批被拒绝。"
    assert not (tmp_path.parent / "outside.txt").exists()
    assert "拒绝" in scripted.requests[1]["messages"][-1]["content"]


async def test_usage_is_recorded_and_reported(tmp_path: Path) -> None:
    """每次模型调用的用量会累加到会话，并通过回调报告本次/累计。"""
    (tmp_path / "a.txt").write_text("hi", encoding="utf-8")
    call = ToolCall(id="c1", name="read_file", arguments=json.dumps({"path": "a.txt"}))
    first = TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    second = TokenUsage(prompt_tokens=20, completion_tokens=5, total_tokens=25)
    scripted = ScriptedLLM(
        [_turn(tool_calls=[call], usage=first), _turn(text="完成", usage=second)]
    )

    seen: list[tuple[TokenUsage, TokenUsage]] = []

    def on_usage(turn_usage: TokenUsage, total_usage: TokenUsage) -> None:
        seen.append((turn_usage, total_usage))

    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
        on_usage=on_usage,
    )
    await agent.run(session, "读文件")

    # 第一次回调：本次=累计=first；第二次回调：累计=first+second
    assert seen == [(first, first), (second, first + second)]
    assert session.usage == first + second


async def test_session_history_is_reused_across_runs(tmp_path: Path) -> None:
    """同一个会话跑两次：第二次请求能看到第一轮的问答历史。"""
    scripted = ScriptedLLM([_turn(text="第一次回答"), _turn(text="第二次回答")])
    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
    )

    assert await agent.run(session, "第一次问题") == "第一次回答"
    assert await agent.run(session, "第二次问题") == "第二次回答"

    second_request = scripted.requests[1]["messages"]
    assert [message["role"] for message in second_request] == [
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert second_request[1]["content"] == "第一次问题"
    assert second_request[2]["content"] == "第一次回答"
    assert second_request[3]["content"] == "第二次问题"
    # 会话里保存了完整的四条消息
    assert [message["role"] for message in session.messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]


async def test_context_trim_notice_while_session_keeps_history(tmp_path: Path) -> None:
    """请求超出预算时裁剪发给模型的消息并提示一次，但会话仍保留完整历史。"""
    scripted = ScriptedLLM([_turn(text="a"), _turn(text="b")])
    notices: list[str] = []
    session = _session(tmp_path)

    # 预算刚好只够 system + 当前这一条 user，第一轮会被整轮裁掉
    system_message = cast(
        Any, {"role": "system", "content": build_system_prompt(PermissionState())}
    )
    current_user = cast(Any, {"role": "user", "content": "第二次问题"})
    budget = estimate_messages_tokens([system_message, current_user])

    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
        max_context_tokens=budget,
        auto_compact=False,  # 本用例验证请求裁剪的兜底行为
        on_notice=notices.append,
    )
    await agent.run(session, "第一次问题")
    await agent.run(session, "第二次问题")

    assert any("省略了 1 个较早轮次" in notice for notice in notices)
    sent = scripted.requests[1]["messages"]
    assert [message["role"] for message in sent] == ["system", "user"]
    assert sent[1]["content"] == "第二次问题"
    # 会话历史没有被裁剪
    assert len(session.messages) == 4


async def test_messages_are_persisted_with_session_store(tmp_path: Path) -> None:
    """Agent 追加的消息和回复会立刻写进 JSONL 会话文件。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    scripted = ScriptedLLM([_turn(text="持久化回答")])
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
    )

    await agent.run(session, "持久化问题")

    loaded = store.load(session.id)
    assert loaded.messages == [
        {"role": "user", "content": "持久化问题"},
        {"role": "assistant", "content": "持久化回答"},
    ]


async def test_escalation_allowed_once_writes_outside_workspace(tmp_path: Path) -> None:
    """获准的一次性升权只对当前调用生效，并带上目标模式和理由。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps(
            {
                "path": "../outside.txt",
                "content": "one",
                "sandbox_permissions": "danger-full-access",
                "justification": "需要写到工作区外",
            }
        ),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="写好了。")])
    session = _session(workspace)
    service, approvals = _service(session, ApprovalOutcome.ALLOWED_ONCE)

    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(workspace),
        approval_service=service,
    )
    assert await agent.run(session, "写到外面") == "写好了。"

    assert (tmp_path / "outside.txt").read_text(encoding="utf-8") == "one"
    assert len(approvals) == 1
    assert approvals[0].requested_mode is SandboxMode.DANGER_FULL_ACCESS
    assert approvals[0].reason == "需要写到工作区外"
    assert approvals[0].display_reason == "需要写到工作区外"


async def test_escalation_does_not_persist_to_next_call(tmp_path: Path) -> None:
    """同一回合的下一次调用没有升权参数时，仍按原沙箱模式处理。"""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    first = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps(
            {
                "path": "../outside.txt",
                "content": "one",
                "sandbox_permissions": "danger-full-access",
                "justification": "需要写到工作区外",
            }
        ),
    )
    second = ToolCall(
        id="c2",
        name="write_file",
        arguments=json.dumps({"path": "../outside.txt", "content": "two"}),
    )
    scripted = ScriptedLLM(
        [_turn(tool_calls=[first]), _turn(tool_calls=[second]), _turn(text="完成。")]
    )
    session = _session(workspace)
    service, approvals = _service(session, ApprovalOutcome.ALLOWED_ONCE)

    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(workspace),
        approval_service=service,
    )
    await agent.run(session, "先升权写，再普通写")

    assert len(approvals) == 1
    assert (tmp_path / "outside.txt").read_text(encoding="utf-8") == "one"
    second_result = scripted.requests[2]["messages"][-1]
    assert "路径越界" in second_result["content"]


async def test_read_only_escalation_to_workspace_write(tmp_path: Path) -> None:
    """read-only 下申请升到 workspace-write，获批后可写工作区内的文件。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps(
            {
                "path": "a.txt",
                "content": "x",
                "sandbox_permissions": "workspace-write",
                "justification": "需要生成文件",
            }
        ),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="写好了。")])
    session = _session(tmp_path, PermissionState(SandboxMode.READ_ONLY))
    service, approvals = _service(session, ApprovalOutcome.ALLOWED_ONCE)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=service,
    )

    await agent.run(session, "写文件")

    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x"
    assert [request.requested_mode for request in approvals] == [SandboxMode.WORKSPACE_WRITE]


async def test_invalid_escalation_pair_is_rejected_without_approval(
    tmp_path: Path,
) -> None:
    """只给一个升权字段是参数错误：不弹审批、不写文件。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps(
            {
                "path": "a.txt",
                "content": "x",
                "sandbox_permissions": "danger-full-access",
            }
        ),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="参数不对。")])
    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
    )

    await agent.run(session, "写文件")

    assert not (tmp_path / "a.txt").exists()
    assert "成对出现" in scripted.requests[1]["messages"][-1]["content"]


async def test_escalation_to_same_or_narrower_mode_is_noop(tmp_path: Path) -> None:
    """申请当前模式或更窄模式不需要审批，也不缩小实际权限。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps(
            {
                "path": "a.txt",
                "content": "x",
                "sandbox_permissions": "read-only",
                "justification": "无实际作用",
            }
        ),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="写好了。")])
    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
    )

    await agent.run(session, "写文件")

    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x"


async def test_escalation_fields_follow_sandbox_mode_in_schema(tmp_path: Path) -> None:
    """非 danger 模式公布升权字段；danger 模式下不公布。"""
    schema_dumps: list[str] = []

    for state in (
        PermissionState(SandboxMode.WORKSPACE_WRITE),
        PermissionState(SandboxMode.DANGER_FULL_ACCESS),
    ):
        scripted = ScriptedLLM([_turn(text="ok")])
        session = _session(tmp_path, state)
        agent = make_agent(
            llm=_llm(scripted),
            registry=build_default_registry(
                tmp_path,
                confine_to_root=state.sandbox is not SandboxMode.DANGER_FULL_ACCESS,
            ),
            approval_service=_forbidden_service(session),
        )
        await agent.run(session, "hi")
        tools = cast(list[dict[str, Any]], scripted.requests[0]["tools"])
        properties = {
            tool["function"]["name"]: tool["function"]["parameters"]["properties"] for tool in tools
        }
        schema_dumps.append(json.dumps(properties))

    assert "sandbox_permissions" in schema_dumps[0]
    assert "justification" in schema_dumps[0]
    assert "sandbox_permissions" not in schema_dumps[1]
    assert "justification" not in schema_dumps[1]


async def test_status_events_follow_thinking_tool_and_responding(
    tmp_path: Path,
) -> None:
    """状态回调按 思考中 → 调用工具 → 思考中 → 生成中 顺序触发，且相邻重复合并。"""
    call = ToolCall(
        id="c1",
        name="read_file",
        arguments=json.dumps({"path": "missing.txt"}),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="文件不存在。")])
    session = _session(tmp_path)
    events: list[tuple[StatusPhase, str]] = []
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
        on_status=lambda phase, detail: events.append((phase, detail)),
    )

    await agent.run(session, "读文件")

    assert events == [
        (StatusPhase.THINKING, ""),
        (StatusPhase.TOOL_RUNNING, "read_file"),
        (StatusPhase.THINKING, ""),
        (StatusPhase.RESPONDING, ""),
    ]


async def test_status_events_include_approval_wait(tmp_path: Path) -> None:
    """升权审批期间发出等待审批事件，允许后回到调用工具。"""
    call = ToolCall(
        id="c1",
        name="write_file",
        arguments=json.dumps(
            {
                "path": "ok.txt",
                "content": "hi",
                "sandbox_permissions": "danger-full-access",
                "justification": "需要放宽权限验证审批状态",
            }
        ),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="写好了。")])
    session = _session(tmp_path)
    service, requests = _service(session, ApprovalOutcome.ALLOWED_ONCE)
    events: list[tuple[StatusPhase, str]] = []
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=service,
        on_status=lambda phase, detail: events.append((phase, detail)),
    )

    answer = await agent.run(session, "写文件")

    assert answer == "写好了。"
    assert len(requests) == 1
    assert events == [
        (StatusPhase.THINKING, ""),
        (StatusPhase.TOOL_RUNNING, "write_file"),
        (StatusPhase.AWAITING_APPROVAL, "write_file"),
        (StatusPhase.TOOL_RUNNING, "write_file"),
        (StatusPhase.THINKING, ""),
        (StatusPhase.RESPONDING, ""),
    ]


async def test_repeated_identical_calls_warn_then_stop(tmp_path: Path) -> None:
    """同一 (工具, 参数) 连续第 3 次带警告，第 5 次不再执行并停止回合。"""
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")

    def call(index: int, arguments: str) -> ToolCall:
        return ToolCall(id=f"c{index}", name="read_file", arguments=arguments)

    # 参数键顺序/空白不同也算同一次调用
    variants = ['{"path": "a.txt"}', '{ "path":"a.txt" }']
    scripted = ScriptedLLM([_turn(tool_calls=[call(i, variants[i % 2])]) for i in range(1, 6)])
    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
    )

    with pytest.raises(AgentError, match="连续 5 次调用 read_file"):
        await agent.run(session, "一直读")

    results = [str(m["content"]) for m in session.messages if m["role"] == "tool"]
    assert len(results) == 5
    assert "连续" not in results[1]
    assert results[0].startswith("     1\tx")
    assert "连续 3 次" in results[2] and results[2].startswith("（未重复读取）")
    assert results[4].startswith("错误：[repeat-stop] read_file 已用相同参数连续调用 5 次")


async def test_repeat_counter_resets_on_different_call(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    (tmp_path / "b.txt").write_text("y", encoding="utf-8")
    a = json.dumps({"path": "a.txt"})
    b = json.dumps({"path": "b.txt"})
    turns = [
        _turn(tool_calls=[ToolCall(id=f"c{i}", name="read_file", arguments=args)])
        for i, args in enumerate([a, a, b, a, a])
    ]
    scripted = ScriptedLLM([*turns, _turn(text="完成")])
    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
    )
    assert await agent.run(session, "读") == "完成"
    results = [str(m["content"]) for m in session.messages if m["role"] == "tool"]
    assert not any("xsgent] 注意" in r for r in results)


async def test_adjacent_read_only_calls_run_concurrently(tmp_path: Path) -> None:
    """同一条回复里相邻的只读调用并发执行，结果仍按原顺序回传；写操作保持串行。"""
    from xsgent.agent.tools import Tool

    registry = build_default_registry(tmp_path)
    running = 0
    peak = 0
    order: list[str] = []

    class SlowArgs(BaseModel):
        tag: str

    async def slow(args: SlowArgs, context: Any) -> str:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.05)
        running -= 1
        order.append(args.tag)
        return f"done {args.tag}"

    registry.register(
        Tool(name="slow_read", description="x", args_model=SlowArgs, handler=slow, read_only=True)
    )
    calls = [
        ToolCall(id=f"c{i}", name="slow_read", arguments=json.dumps({"tag": str(i)}))
        for i in range(3)
    ]
    scripted = ScriptedLLM([_turn(tool_calls=calls), _turn(text="好了")])
    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted), registry=registry, approval_service=_forbidden_service(session)
    )
    assert await agent.run(session, "并发读") == "好了"
    assert peak == 3
    results = [str(m["content"]) for m in session.messages if m["role"] == "tool"]
    assert results == ["done 0", "done 1", "done 2"]


async def test_interjection_injected_before_next_request(tmp_path: Path) -> None:
    """回合中插话：在工具结果之后、下一次模型请求之前作为 user 消息送达。"""
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    pending = ["顺便也看看 b.txt"]
    call = ToolCall(id="c1", name="read_file", arguments='{"path": "a.txt"}')
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="好")])
    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
        take_interjections=lambda: [pending.pop()] if pending and session.messages[1:] else [],
    )
    await agent.run(session, "读 a")
    roles = [m["role"] for m in session.messages]
    assert roles == ["user", "assistant", "tool", "user", "assistant"]
    assert "顺便也看看 b.txt" in str(cast(dict[str, Any], session.messages[3])["content"])


async def test_repeated_read_is_deduplicated_until_file_changes(tmp_path: Path) -> None:
    """H10.6：同一回合内未变化文件的相同范围重复读取只回一句引用；文件变了重新读。"""
    target = tmp_path / "a.txt"
    target.write_text("one\n", encoding="utf-8")
    read = '{"path": "a.txt"}'
    edit = json.dumps({"path": "a.txt", "old_string": "one", "new_string": "two"})
    scripted = ScriptedLLM(
        [
            _turn(tool_calls=[ToolCall(id="r1", name="read_file", arguments=read)]),
            _turn(tool_calls=[ToolCall(id="r2", name="read_file", arguments=read)]),
            _turn(tool_calls=[ToolCall(id="e1", name="edit_file", arguments=edit)]),
            _turn(tool_calls=[ToolCall(id="r3", name="read_file", arguments=read)]),
            _turn(text="完成"),
        ]
    )
    session = _session(tmp_path)
    session.set_permission("danger-full-access")
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
    )
    await agent.run(session, "读两次")
    results = [str(m["content"]) for m in session.messages if m["role"] == "tool"]
    assert results[0].startswith("     1\tone")
    assert results[1].startswith("（未重复读取）") and "r1" in results[1]
    assert results[3].startswith("     1\ttwo")


async def test_hooks_block_tool_and_stop_continues(tmp_path: Path) -> None:
    """PreToolUse 拦截返回错误结果；Stop 钩子要求继续时再跑一轮。"""
    from xsgent.agent.experts import AgentFeatures, HookDecision

    class Hooks:
        def __init__(self) -> None:
            self.stops = 0

        async def user_prompt(self, session_id: str, prompt: str) -> HookDecision:
            return HookDecision(text="额外上下文")

        async def pre_tool(self, session_id: str, tool: str, arguments: str) -> HookDecision:
            return HookDecision(block=tool == "read_file", text="禁止读")

        async def post_tool(
            self, session_id: str, tool: str, arguments: str, result: str
        ) -> HookDecision:
            return HookDecision()

        async def stop(self, session_id: str, answer: str) -> HookDecision:
            self.stops += 1
            return HookDecision(block=self.stops == 1, text="还没跑测试")

    call = ToolCall(id="c1", name="read_file", arguments='{"path": "a.txt"}')
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="第一次"), _turn(text="第二次")])
    session = _session(tmp_path)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
        features=AgentFeatures(hooks=Hooks()),
    )
    assert await agent.run(session, "读") == "第二次"
    tool_result = next(m for m in session.messages if m["role"] == "tool")
    assert "PreToolUse 钩子拦截" in str(cast(dict[str, Any], tool_result)["content"])
    users = [
        str(cast(dict[str, Any], m)["content"]) for m in session.messages if m["role"] == "user"
    ]
    assert "额外上下文" in users[0] and "还没跑测试" in users[1]


def test_approval_denied_messages_ask_model_to_stop() -> None:
    """拒绝/取消/不可用三种审批失败都要求模型停止并解释，不要绕路重试。"""
    from xsgent.agent.loop import approval_denied_message

    for outcome in (
        ApprovalOutcome.REJECTED,
        ApprovalOutcome.CANCELLED,
        ApprovalOutcome.UNAVAILABLE,
    ):
        assert "请停止并解释，不要绕路重试" in approval_denied_message("write_file", outcome)


class _ReviewLLM:
    """自动评审用的假 LLM：按预设评级返回 JSON。"""

    def __init__(self, verdict: str, reason: str = "评审理由") -> None:
        self._verdict = verdict
        self._reason = reason
        self.calls: list[list[Any]] = []
        self.model_name = "review-model"

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
        *,
        response_format: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[StreamEvent]:
        del tools, response_format, kwargs
        self.calls.append(messages)
        text = json.dumps({"verdict": self._verdict, "reason": self._reason}, ensure_ascii=False)
        yield TextDelta(text=text)
        yield TurnComplete(
            turn=AssistantTurn(content=text),
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )


def _stored_session(
    tmp_path: Path, permission: PermissionState
) -> tuple[Session, Callable[[], list[dict[str, Any]]]]:
    """带临时会话存储的会话，返回读取审计事件的辅助函数。"""
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.permission = permission

    def events() -> list[dict[str, Any]]:
        assert session.path is not None
        return [
            json.loads(line)
            for line in session.path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    return session, events


def _auto_state() -> PermissionState:
    return PermissionState(SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.ASK)


def _runtime(review_llm: _ReviewLLM, session: Session) -> Any:
    from xsgent.agent.auto_review import AutoReviewRuntime

    return AutoReviewRuntime(
        llm=cast(LLM, review_llm),
        model="review-model",
        on_audit=session.append_audit_event,
    )


async def test_auto_preset_low_review_allows_write_and_audits(tmp_path: Path) -> None:
    """auto 预设 + low：写文件直接执行，并写 auto_review/decided 审计与遥测。"""
    call = ToolCall(
        id="c1", name="write_file", arguments=json.dumps({"path": "a.txt", "content": "x"})
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="写好了。")])
    session, events = _stored_session(tmp_path, _auto_state())
    review_llm = _ReviewLLM("low")
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path, confine_to_root=False),
        approval_service=_forbidden_service(session),
        auto_review=_runtime(review_llm, session),
    )

    assert await agent.run(session, "写文件") == "写好了。"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x"
    assert len(review_llm.calls) == 1
    audit = [e for e in events() if e.get("type") == "auto_review/decided"]
    assert audit and audit[0]["verdict"] == "low" and audit[0]["decision"] == "allow"
    telemetry = [
        e
        for e in events()
        if e.get("type") == "tool/executed" and e.get("tool") == "write_file"
    ]
    assert telemetry and telemetry[0]["auto_review"] == {"verdict": "low", "decision": "allow"}


async def test_auto_preset_medium_requires_approval_and_ignores_memory(
    tmp_path: Path,
) -> None:
    """auto 预设 + medium：走审批服务，审批记忆不能绕过，且不提供记住规则。"""
    call = ToolCall(
        id="c1", name="write_file", arguments=json.dumps({"path": "a.txt", "content": "x"})
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="写好了。")])
    session, _events = _stored_session(tmp_path, _auto_state())
    session.approval_rules.append("write_file")  # 预先记住也不能绕过评审
    service, requests = _service(session, ApprovalOutcome.ALLOWED_ONCE)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path, confine_to_root=False),
        approval_service=service,
        auto_review=_runtime(_ReviewLLM("medium"), session),
    )

    assert await agent.run(session, "写文件") == "写好了。"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x"
    assert len(requests) == 1
    assert requests[0].rule is None
    assert requests[0].display_reason is not None


async def test_auto_preset_medium_rejected_does_not_execute(tmp_path: Path) -> None:
    """auto 预设 + medium 审批被拒绝：工具不执行并返回拒绝文本。"""
    call = ToolCall(
        id="c1", name="write_file", arguments=json.dumps({"path": "a.txt", "content": "x"})
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="被拒绝了。")])
    session, _events = _stored_session(tmp_path, _auto_state())
    service, _requests = _service(session, ApprovalOutcome.REJECTED)
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path, confine_to_root=False),
        approval_service=service,
        auto_review=_runtime(_ReviewLLM("medium"), session),
    )

    assert await agent.run(session, "写文件") == "被拒绝了。"
    assert not (tmp_path / "a.txt").exists()
    tool_msg = next(m for m in session.messages if m["role"] == "tool")
    assert "审批被拒绝" in str(cast(dict[str, Any], tool_msg)["content"])


async def test_auto_preset_high_denies_without_executing(tmp_path: Path) -> None:
    """auto 预设 + high：直接拒绝、不执行、不询问审批，原因码为 AUTO_REVIEW_DENY。"""
    call = ToolCall(
        id="c1", name="write_file", arguments=json.dumps({"path": "a.txt", "content": "x"})
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="被拒绝了。")])
    session, events = _stored_session(tmp_path, _auto_state())
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path, confine_to_root=False),
        approval_service=_forbidden_service(session),
        auto_review=_runtime(_ReviewLLM("high", "删除敏感文件"), session),
    )

    await agent.run(session, "写文件")
    assert not (tmp_path / "a.txt").exists()
    tool_msg = next(m for m in session.messages if m["role"] == "tool")
    content = str(cast(dict[str, Any], tool_msg)["content"])
    assert "自动评审拒绝执行" in content
    telemetry = [
        e
        for e in events()
        if e.get("type") == "tool/executed" and e.get("tool") == "write_file"
    ]
    assert telemetry and telemetry[0]["reason_code"] == "AUTO_REVIEW_DENY"
    assert telemetry[0]["auto_review"] == {"verdict": "high", "decision": "deny"}


async def test_auto_preset_without_reviewer_fails_closed(tmp_path: Path) -> None:
    """auto 预设但评审器未启用：所有工具（含只读）fail-closed 拒绝。"""
    write_call = ToolCall(
        id="c1", name="write_file", arguments=json.dumps({"path": "a.txt", "content": "x"})
    )
    read_call = ToolCall(id="c2", name="read_file", arguments='{"path": "a.txt"}')
    scripted = ScriptedLLM(
        [
            _turn(tool_calls=[write_call, read_call]),
            _turn(text="都拒绝了。"),
        ]
    )
    session, _events = _stored_session(tmp_path, _auto_state())
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path, confine_to_root=False),
        approval_service=_forbidden_service(session),
        auto_review=None,
    )

    await agent.run(session, "试试")
    assert not (tmp_path / "a.txt").exists()
    contents = [
        str(cast(dict[str, Any], m)["content"]) for m in session.messages if m["role"] == "tool"
    ]
    assert contents and all("自动评审不可用" in text for text in contents)


async def test_non_auto_preset_skips_reviewer(tmp_path: Path) -> None:
    """非 auto 预设下不调用评审器，行为与原来一致。"""
    call = ToolCall(
        id="c1", name="write_file", arguments=json.dumps({"path": "a.txt", "content": "x"})
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="写好了。")])
    session, _events = _stored_session(tmp_path, PermissionState())
    review_llm = _ReviewLLM("high")
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=_forbidden_service(session),
        auto_review=_runtime(review_llm, session),
    )

    assert await agent.run(session, "写文件") == "写好了。"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "x"
    assert review_llm.calls == []


async def test_permission_rule_deny_beats_auto_review(tmp_path: Path) -> None:
    """规则表 deny 先于 tools/pre-execute 门控拦截，评审器不被调用。"""
    from xsgent.config import PermissionRuleConfig

    call = ToolCall(
        id="c1", name="write_file", arguments=json.dumps({"path": "a.txt", "content": "x"})
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="被规则拒绝。")])
    session, _events = _stored_session(tmp_path, _auto_state())
    review_llm = _ReviewLLM("low")
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path, confine_to_root=False),
        approval_service=_forbidden_service(session),
        permission_rules=(PermissionRuleConfig(pattern="write_file", action="deny", modes=("*",)),),
        auto_review=_runtime(review_llm, session),
    )

    await agent.run(session, "写文件")
    assert not (tmp_path / "a.txt").exists()
    assert review_llm.calls == []
    tool_msg = next(m for m in session.messages if m["role"] == "tool")
    assert "权限规则禁止执行" in str(cast(dict[str, Any], tool_msg)["content"])
