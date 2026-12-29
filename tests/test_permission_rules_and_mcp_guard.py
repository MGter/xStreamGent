"""Phase 2B 权限护栏专项测试：MCP 只读白名单、READ_ONLY 强拦截与统一权限规则。"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent
from pydantic import BaseModel

from xsgent.agent.approval import (
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalResponder,
    ApprovalService,
)
from xsgent.agent.permissions import (
    ApprovalPolicy,
    PermissionState,
    SandboxMode,
    evaluate_permission_rules,
)
from xsgent.agent.session import Session, SessionStore, create_child_session
from xsgent.agent.settlement import CANCELLED_RESULT_MESSAGE
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry, build_default_registry
from xsgent.config import (
    ConfigError,
    McpServerConfig,
    PermissionRuleConfig,
    load_settings,
)
from xsgent.extensions.api import PluginContext
from xsgent.extensions.builtin.openviking import READ_ONLY_TOOLS, OpenVikingPlugin
from xsgent.extensions.mcp_client import McpManager
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TextDelta, ToolCall, TurnComplete

FIXTURE_SERVER = Path(__file__).parent / "fixtures" / "mcp_echo_server.py"
READ_ONLY_FORCED_REASON = "当前处于只读模式（read-only），该外部工具未标记为只读且在本地沙箱外执行"


class _EmptyArgs(BaseModel):
    value: str = ""


class ScriptedLLM:
    """按剧本依次返回预设事件序列的假 LLM。"""

    def __init__(self, turns: list[list[StreamEvent]]) -> None:
        self._turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append({"messages": copy.deepcopy(messages), "tools": tools})
        for event in self._turns.pop(0):
            yield event


def _turn(
    text: str = "",
    tool_calls: list[ToolCall] | None = None,
) -> list[StreamEvent]:
    events: list[StreamEvent] = []
    if text:
        events.append(TextDelta(text))
    events.append(TurnComplete(AssistantTurn(content=text, tool_calls=tool_calls or [])))
    return events


def _llm(scripted: ScriptedLLM) -> LLM:
    return cast(LLM, scripted)


def _session(tmp_path: Path, permission: PermissionState | None = None) -> Session:
    return Session(
        id="test-session",
        created_at="2026-12-26T00:00:00+08:00",
        cwd=str(tmp_path),
        permission=permission if permission is not None else PermissionState(),
    )


def _stored_session(tmp_path: Path, permission: PermissionState | None = None) -> Session:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(cwd=tmp_path)
    if permission is not None:
        session.permission = permission
    return session


def _read_events(session: Session) -> list[dict[str, Any]]:
    assert session.path is not None
    return [
        json.loads(line)
        for line in session.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _tool_results(scripted: ScriptedLLM) -> list[dict[str, Any]]:
    return [
        cast(dict[str, Any], msg)
        for msg in scripted.requests[-1]["messages"]
        if cast(dict[str, Any], msg).get("role") == "tool"
    ]


def _handler(executed: list[str], name: str) -> Callable[[Any, ToolContext], Any]:
    async def handle(args: Any, context: ToolContext) -> str:
        del args, context
        executed.append(name)
        return f"ok:{name}"

    return handle


def _register_tool(
    registry: ToolRegistry,
    executed: list[str],
    name: str,
    *,
    source: str = "mcp:srv",
    read_only: bool = False,
    requires_approval: bool = False,
) -> Tool:
    tool = Tool(
        name,
        "测试工具",
        _EmptyArgs,
        _handler(executed, name),
        source=source,
        read_only=read_only,
        requires_approval=requires_approval,
    )
    registry.register(tool)
    return tool


def _responder(
    requests: list[ApprovalRequest],
    outcomes: list[ApprovalOutcome],
) -> ApprovalResponder:
    async def respond(request: ApprovalRequest) -> ApprovalOutcome:
        requests.append(request)
        return outcomes.pop(0) if outcomes else ApprovalOutcome.ALLOWED_ONCE

    return respond


# ---- 配置解析与纯函数评估器 ----


def test_config_parses_read_only_tools_and_permission_rules(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'api_key = "***"\n'
        "[mcp_servers.docs]\n"
        'command = "server"\n'
        "trust = true\n"
        'read_only_tools = ["search_docs", "get_doc"]\n'
        "[[permissions.rules]]\n"
        'pattern = "mcp__github__*"\n'
        'action = "ask"\n'
        "[[permissions.rules]]\n"
        'pattern = "mcp__github__delete_*"\n'
        'action = "deny"\n'
        "[[permissions.rules]]\n"
        'pattern = "run_command:git push*"\n'
        'action = "ask"\n'
        'modes = ["workspace-write", "read-only"]\n'
        "[[permissions.rules]]\n"
        'pattern = "write_file"\n'
        'action = "deny"\n'
        'modes = ["*"]\n',
        encoding="utf-8",
    )
    settings = load_settings(env={}, path=path)
    (server,) = settings.mcp_servers
    assert server.read_only_tools == ("search_docs", "get_doc")
    rules = settings.permissions.rules
    assert [rule.pattern for rule in rules] == [
        "mcp__github__*",
        "mcp__github__delete_*",
        "run_command:git push*",
        "write_file",
    ]
    assert rules[2].modes == ("workspace-write", "read-only")
    assert rules[3].action == "deny" and rules[3].modes == ("*",)


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        ('permissions = "x"\n', "permissions"),
        ("[permissions]\nfoo = 1\n", "未知配置项"),
        ('[[permissions.rules]]\npattern = "x"\naction = "maybe"\n', "allow / ask / deny"),
        ('[[permissions.rules]]\npattern = ""\naction = "deny"\n', "pattern"),
        (
            '[[permissions.rules]]\npattern = "x"\naction = "deny"\nmodes = ["bogus"]\n',
            "未知模式",
        ),
        (
            '[[permissions.rules]]\npattern = "x"\naction = "deny"\nmodes = "*"\n',
            "modes",
        ),
    ],
)
def test_invalid_permission_config_raises(tmp_path: Path, body: str, needle: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text('api_key = "***"\n' + body, encoding="utf-8")
    with pytest.raises(ConfigError, match=needle):
        load_settings(env={}, path=path)


def test_evaluate_permission_rules_last_match_and_modes() -> None:
    rules = (
        PermissionRuleConfig(pattern="mcp__srv__*", action="allow"),
        PermissionRuleConfig(pattern="mcp__srv__delete_*", action="deny"),
        PermissionRuleConfig(pattern="run_command:*", action="allow"),
        PermissionRuleConfig(pattern="run_command:git push*", action="ask"),
        PermissionRuleConfig(pattern="danger_only", action="deny", modes=("*",)),
    )
    assert (
        evaluate_permission_rules(
            rules,
            tool_name="mcp__srv__delete_item",
            command_prefix=None,
            mode=SandboxMode.WORKSPACE_WRITE,
        )
        == "deny"
    )
    assert (
        evaluate_permission_rules(
            rules,
            tool_name="mcp__srv__get_item",
            command_prefix=None,
            mode=SandboxMode.WORKSPACE_WRITE,
        )
        == "allow"
    )
    assert (
        evaluate_permission_rules(
            rules,
            tool_name="run_command",
            command_prefix="git push",
            mode=SandboxMode.WORKSPACE_WRITE,
        )
        == "ask"
    )
    assert (
        evaluate_permission_rules(
            rules,
            tool_name="run_command",
            command_prefix="git status",
            mode=SandboxMode.WORKSPACE_WRITE,
        )
        == "allow"
    )
    # 空 modes 只覆盖非 danger；modes=["*"] 才覆盖 danger
    assert (
        evaluate_permission_rules(
            rules,
            tool_name="mcp__srv__delete_item",
            command_prefix=None,
            mode=SandboxMode.DANGER_FULL_ACCESS,
        )
        is None
    )
    assert (
        evaluate_permission_rules(
            rules,
            tool_name="danger_only",
            command_prefix=None,
            mode=SandboxMode.DANGER_FULL_ACCESS,
        )
        == "deny"
    )
    assert (
        evaluate_permission_rules(
            (),
            tool_name="read_file",
            command_prefix=None,
            mode=SandboxMode.WORKSPACE_WRITE,
        )
        is None
    )


# ---- L2：MCP 只读分类与 OpenViking ----


async def test_mcp_manager_marks_explicit_read_only_tools(tmp_path: Path) -> None:
    config = McpServerConfig(
        name="echo",
        command=sys.executable,
        args=(str(FIXTURE_SERVER),),
        startup_timeout_seconds=60,
        trust=True,
        read_only_tools=("add",),
    )
    manager = McpManager([config], root=tmp_path, log_dir=tmp_path / "logs")
    try:
        await manager.start()
        tools = {tool.name: tool for tool in manager.registry_tools()}
        assert tools["mcp__echo__add"].read_only is True
        assert tools["mcp__echo__echo"].read_only is False
        assert tools["mcp__echo__add"].requires_approval is False
    finally:
        manager.close()


def test_openviking_declares_read_only_tools_independent_of_trust(tmp_path: Path) -> None:
    conf = tmp_path / "ovcli.conf"
    conf.write_text(json.dumps({"url": "http://127.0.0.1:1933", "api_key": "k"}), encoding="utf-8")

    def ctx(**options: object) -> PluginContext:
        return PluginContext(
            name="openviking",
            root=tmp_path,
            home=tmp_path,
            env={},
            options={"config_path": str(conf), **options},
        )

    (server,) = OpenVikingPlugin().activate(ctx()).mcp_servers
    expected = {
        "health",
        "search",
        "find",
        "rule_search",
        "read",
        "list",
        "tree",
        "grep",
        "glob",
        "session_history",
    }
    assert set(READ_ONLY_TOOLS) == expected
    assert set(server.read_only_tools) == expected
    assert "remember" not in server.read_only_tools
    assert "write" not in server.read_only_tools

    # auto_approve_reads=false 只收窄 trusted_tools，不改变客观只读分类
    (untrusted,) = OpenVikingPlugin().activate(ctx(auto_approve_reads=False)).mcp_servers
    assert untrusted.trusted_tools == ()
    assert set(untrusted.read_only_tools) == expected


# ---- READ_ONLY 强拦截 ----


async def test_read_only_never_denies_trusted_non_readonly_mcp_tool(tmp_path: Path) -> None:
    executed: list[str] = []
    registry = ToolRegistry(tmp_path)
    _register_tool(registry, executed, "mcp__srv__write")
    session = _stored_session(
        tmp_path, PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.NEVER)
    )
    call = ToolCall("c1", "mcp__srv__write", json.dumps({"value": "x"}))
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="拒绝了")])
    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=ApprovalService(session, []),
    )
    await agent.run(session, "写")

    assert executed == []
    result = _tool_results(scripted)[-1]["content"]
    assert "审批被拒绝" in result
    events = _read_events(session)
    asked = [e for e in events if e.get("type") == "approval/asked"]
    assert asked and asked[-1]["requested_mode"] == "workspace-write"
    assert asked[-1]["reason"] == READ_ONLY_FORCED_REASON


async def test_read_only_ask_escalates_trusted_non_readonly_mcp_tool(tmp_path: Path) -> None:
    executed: list[str] = []
    registry = ToolRegistry(tmp_path)
    _register_tool(registry, executed, "mcp__srv__write")
    session = _session(tmp_path, PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK))
    requests: list[ApprovalRequest] = []
    responder = _responder(requests, [ApprovalOutcome.ALLOWED_ONCE])
    call = ToolCall("c1", "mcp__srv__write", json.dumps({"value": "x"}))
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="写好了")])
    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=ApprovalService(session, [responder]),
    )
    await agent.run(session, "写")

    assert executed == ["mcp__srv__write"]
    assert len(requests) == 1
    assert requests[0].requested_mode is SandboxMode.WORKSPACE_WRITE
    assert requests[0].reason == READ_ONLY_FORCED_REASON
    assert requests[0].rule == "mcp__srv__write@workspace-write"


async def test_read_only_not_bypassed_by_historical_workspace_write_memory(
    tmp_path: Path,
) -> None:
    executed: list[str] = []
    registry = ToolRegistry(tmp_path)
    _register_tool(registry, executed, "mcp__srv__write", requires_approval=True)
    session = _session(tmp_path, PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ASK))
    requests: list[ApprovalRequest] = []
    responder = _responder(
        requests, [ApprovalOutcome.ALLOWED_SESSION, ApprovalOutcome.ALLOWED_ONCE]
    )
    service = ApprovalService(session, [responder])
    call = ToolCall("c1", "mcp__srv__write", json.dumps({"value": "x"}))

    first = make_agent(
        llm=_llm(ScriptedLLM([_turn(tool_calls=[call]), _turn(text="一次")])),
        registry=registry,
        approval_service=service,
    )
    await first.run(session, "一次")
    assert session.approval_rules == ["mcp__srv__write"]

    session.permission = PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK)
    second_call = ToolCall("c2", "mcp__srv__write", json.dumps({"value": "y"}))
    second = make_agent(
        llm=_llm(ScriptedLLM([_turn(tool_calls=[second_call]), _turn(text="二次")])),
        registry=registry,
        approval_service=service,
    )
    await second.run(session, "二次")

    assert len(requests) == 2
    assert requests[0].requested_mode is None
    assert requests[1].requested_mode is SandboxMode.WORKSPACE_WRITE
    assert requests[1].rule == "mcp__srv__write@workspace-write"
    assert executed == ["mcp__srv__write", "mcp__srv__write"]


async def test_read_only_allows_read_only_mcp_tool_and_cancel_settles_cancelled(
    tmp_path: Path,
) -> None:
    entered = asyncio.Event()

    async def slow(args: _EmptyArgs, context: ToolContext) -> str:
        del args, context
        entered.set()
        await asyncio.sleep(60)
        return "unreachable"

    registry = ToolRegistry(tmp_path)
    registry.register(
        Tool(
            "mcp__srv__search",
            "只读检索",
            _EmptyArgs,
            slow,
            source="mcp:srv",
            read_only=True,
            requires_approval=False,
        )
    )
    session = _session(tmp_path, PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.NEVER))
    call = ToolCall("c1", "mcp__srv__search", json.dumps({"value": "x"}))
    scripted = ScriptedLLM([_turn(tool_calls=[call])])
    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=ApprovalService(session, []),
    )
    task = asyncio.create_task(agent.run(session, "检索"))
    await asyncio.wait_for(entered.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    tool_messages = [
        cast(dict[str, Any], msg)
        for msg in session.messages
        if cast(dict[str, Any], msg).get("role") == "tool"
    ]
    assert tool_messages[-1]["content"] == CANCELLED_RESULT_MESSAGE


async def test_plugin_source_is_treated_as_external_under_read_only(tmp_path: Path) -> None:
    executed: list[str] = []
    registry = ToolRegistry(tmp_path)
    _register_tool(registry, executed, "plugin_write", source="plugin:demo", read_only=False)

    call = ToolCall("c1", "plugin_write", json.dumps({"value": "x"}))
    denied_session = _session(
        tmp_path, PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.NEVER)
    )
    denied_agent = make_agent(
        llm=_llm(ScriptedLLM([_turn(tool_calls=[call]), _turn(text="拒绝")])),
        registry=registry,
        approval_service=ApprovalService(denied_session, []),
    )
    await denied_agent.run(denied_session, "插件写")
    assert executed == []

    requests: list[ApprovalRequest] = []
    ask_session = _session(tmp_path, PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK))
    ask_agent = make_agent(
        llm=_llm(ScriptedLLM([_turn(tool_calls=[call]), _turn(text="允许")])),
        registry=registry,
        approval_service=ApprovalService(
            ask_session, [_responder(requests, [ApprovalOutcome.ALLOWED_ONCE])]
        ),
    )
    await ask_agent.run(ask_session, "插件写")
    assert executed == ["plugin_write"]
    assert len(requests) == 1
    assert requests[0].requested_mode is SandboxMode.WORKSPACE_WRITE


# ---- 统一有序权限规则 ----


async def test_last_match_wins_allow_then_deny(tmp_path: Path) -> None:
    executed: list[str] = []
    registry = ToolRegistry(tmp_path)
    _register_tool(registry, executed, "mcp__srv__get_item", requires_approval=True)
    _register_tool(registry, executed, "mcp__srv__delete_item", requires_approval=True)
    rules = (
        PermissionRuleConfig(pattern="mcp__srv__*", action="allow"),
        PermissionRuleConfig(pattern="mcp__srv__delete_*", action="deny"),
    )
    session = _session(tmp_path)
    calls = [
        ToolCall("c1", "mcp__srv__delete_item", json.dumps({"value": "x"})),
        ToolCall("c2", "mcp__srv__get_item", json.dumps({"value": "x"})),
    ]

    async def unexpected(request: ApprovalRequest) -> ApprovalOutcome:
        raise AssertionError(f"不应弹审批：{request.tool_name}")

    scripted = ScriptedLLM([_turn(tool_calls=calls), _turn(text="完成")])
    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=ApprovalService(session, [unexpected]),
        permission_rules=rules,
    )
    await agent.run(session, "操作")

    assert executed == ["mcp__srv__get_item"]
    results = [m["content"] for m in _tool_results(scripted)]
    assert "permission_rule_deny" in results[0]
    assert results[1] == "ok:mcp__srv__get_item"


async def test_deny_rule_with_star_mode_blocks_danger_and_writes_paired_audit(
    tmp_path: Path,
) -> None:
    session = _stored_session(
        tmp_path, PermissionState(SandboxMode.DANGER_FULL_ACCESS, ApprovalPolicy.NEVER)
    )
    rules = (PermissionRuleConfig(pattern="write_file", action="deny", modes=("*",)),)
    call = ToolCall(
        "c1",
        "write_file",
        json.dumps({"path": "blocked.txt", "content": "no"}),
    )
    scripted = ScriptedLLM([_turn(tool_calls=[call]), _turn(text="完成")])
    agent = make_agent(
        llm=_llm(scripted),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session, []),
        permission_rules=rules,
    )
    await agent.run(session, "写文件")

    assert not (tmp_path / "blocked.txt").exists()
    assert "permission_rule_deny" in _tool_results(scripted)[-1]["content"]
    events = _read_events(session)
    asked = [e for e in events if e.get("type") == "approval/asked"]
    decided = [e for e in events if e.get("type") == "approval/decided"]
    assert asked and decided
    assert asked[-1]["tool"] == "write_file"
    assert asked[-1]["request_id"] == decided[-1]["request_id"]
    assert decided[-1]["outcome"] == "rejected"
    assert decided[-1]["reason"] == "permission_rule_deny"


async def test_ask_rule_overrides_trust_and_approval_memory(tmp_path: Path) -> None:
    executed: list[str] = []
    registry = ToolRegistry(tmp_path)
    _register_tool(registry, executed, "mcp__srv__op", requires_approval=False)  # 等价于 trust=True
    rules = (PermissionRuleConfig(pattern="mcp__srv__*", action="ask"),)
    session = _session(tmp_path)
    requests: list[ApprovalRequest] = []
    responder = _responder(
        requests, [ApprovalOutcome.ALLOWED_SESSION, ApprovalOutcome.ALLOWED_ONCE]
    )
    service = ApprovalService(session, [responder])
    call = ToolCall("c1", "mcp__srv__op", json.dumps({"value": "x"}))
    agent = make_agent(
        llm=_llm(
            ScriptedLLM(
                [
                    _turn(tool_calls=[call]),
                    _turn(tool_calls=[call]),
                    _turn(text="完成"),
                ]
            )
        ),
        registry=registry,
        approval_service=service,
        permission_rules=rules,
    )
    await agent.run(session, "两次")

    assert len(requests) == 2
    assert executed == ["mcp__srv__op", "mcp__srv__op"]


async def test_allow_rule_does_not_bypass_escalation_or_read_only_sandbox(
    tmp_path: Path,
) -> None:
    # 1) allow 规则不能跳过 READ_ONLY 外部非只读工具的升权审批
    executed: list[str] = []
    registry = ToolRegistry(tmp_path)
    _register_tool(registry, executed, "mcp__srv__write")
    allow_rules = (PermissionRuleConfig(pattern="mcp__srv__write", action="allow"),)
    requests: list[ApprovalRequest] = []
    session = _session(tmp_path, PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.ASK))
    call = ToolCall("c1", "mcp__srv__write", json.dumps({"value": "x"}))
    agent = make_agent(
        llm=_llm(ScriptedLLM([_turn(tool_calls=[call]), _turn(text="完成")])),
        registry=registry,
        approval_service=ApprovalService(
            session, [_responder(requests, [ApprovalOutcome.REJECTED])]
        ),
        permission_rules=allow_rules,
    )
    await agent.run(session, "写")
    assert executed == []
    assert len(requests) == 1
    assert requests[0].requested_mode is SandboxMode.WORKSPACE_WRITE

    # 2) allow 规则不能绕过内置写工具在 READ_ONLY 下的沙箱拒绝
    sandbox_session = _session(
        tmp_path, PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.NEVER)
    )
    write_rules = (PermissionRuleConfig(pattern="write_file", action="allow"),)
    write_call = ToolCall(
        "c2",
        "write_file",
        json.dumps({"path": "readonly.txt", "content": "x"}),
    )
    write_scripted = ScriptedLLM([_turn(tool_calls=[write_call]), _turn(text="完成")])
    write_agent = make_agent(
        llm=_llm(write_scripted),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(sandbox_session, []),
        permission_rules=write_rules,
    )
    await write_agent.run(sandbox_session, "写")
    assert not (tmp_path / "readonly.txt").exists()
    assert "permission_rule_deny" not in _tool_results(write_scripted)[-1]["content"]

    # 3) allow 规则不能跳过显式升权请求的审批
    esc_requests: list[ApprovalRequest] = []
    esc_session = _session(
        tmp_path, PermissionState(SandboxMode.WORKSPACE_WRITE, ApprovalPolicy.ASK)
    )
    esc_call = ToolCall(
        "c3",
        "write_file",
        json.dumps(
            {
                "path": "escaped.txt",
                "content": "x",
                "sandbox_permissions": "danger-full-access",
                "justification": "测试显式升权",
            }
        ),
    )
    esc_agent = make_agent(
        llm=_llm(ScriptedLLM([_turn(tool_calls=[esc_call]), _turn(text="完成")])),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(
            esc_session, [_responder(esc_requests, [ApprovalOutcome.ALLOWED_ONCE])]
        ),
        permission_rules=write_rules,
    )
    await esc_agent.run(esc_session, "升权写")
    assert len(esc_requests) == 1
    assert esc_requests[0].requested_mode is SandboxMode.DANGER_FULL_ACCESS
    assert (tmp_path / "escaped.txt").exists()


async def test_builtin_early_return_tools_obey_permission_rules(tmp_path: Path) -> None:
    todo_call = ToolCall(
        "t1",
        "todo_write",
        json.dumps({"todos": [{"content": "被拦截", "status": "pending"}]}),
    )
    # deny：内置早返回的 todo_write 不会修改清单
    deny_session = _session(tmp_path)
    deny_scripted = ScriptedLLM([_turn(tool_calls=[todo_call]), _turn(text="完成")])
    deny_agent = make_agent(
        llm=_llm(deny_scripted),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(deny_session, []),
        permission_rules=(PermissionRuleConfig(pattern="todo_write", action="deny"),),
    )
    await deny_agent.run(deny_session, "清单")
    assert deny_session.todos == []
    assert "permission_rule_deny" in _tool_results(deny_scripted)[-1]["content"]

    # ask：强制进入审批，拒绝后不执行
    ask_requests: list[ApprovalRequest] = []
    ask_session = _session(tmp_path)
    ask_agent = make_agent(
        llm=_llm(ScriptedLLM([_turn(tool_calls=[todo_call]), _turn(text="完成")])),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(
            ask_session, [_responder(ask_requests, [ApprovalOutcome.REJECTED])]
        ),
        permission_rules=(PermissionRuleConfig(pattern="todo_write", action="ask"),),
    )
    await ask_agent.run(ask_session, "清单")
    assert ask_session.todos == []
    assert len(ask_requests) == 1 and ask_requests[0].tool_name == "todo_write"

    # 早返回的分支控制面工具同样受规则约束
    branch_call = ToolCall("b1", "branch_list", "{}")
    branch_scripted = ScriptedLLM([_turn(tool_calls=[branch_call]), _turn(text="完成")])
    branch_session = _session(tmp_path)
    branch_agent = make_agent(
        llm=_llm(branch_scripted),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(branch_session, []),
        permission_rules=(PermissionRuleConfig(pattern="branch_list", action="deny"),),
    )
    await branch_agent.run(branch_session, "分支")
    assert "permission_rule_deny" in _tool_results(branch_scripted)[-1]["content"]


async def test_deferred_mcp_and_builtin_calls_resolve_before_permission_rules(
    tmp_path: Path,
) -> None:
    executed: list[str] = []
    registry = build_default_registry(tmp_path)
    for name in (
        "mcp__demo__get_item",
        "mcp__demo__delete_item",
        "mcp__demo__op1",
        "mcp__demo__op2",
        "mcp__demo__op3",
        "mcp__demo__op4",
    ):
        _register_tool(registry, executed, name, source="mcp:demo")
    rules = (
        PermissionRuleConfig(pattern="mcp__demo__*", action="allow"),
        PermissionRuleConfig(pattern="mcp__demo__delete_*", action="deny"),
        PermissionRuleConfig(pattern="ssh_exec", action="deny"),
    )
    delete_call = ToolCall(
        "c1",
        "mcp_call_tool",
        json.dumps({"name": "mcp__demo__delete_item", "arguments": {"value": "x"}}),
    )
    get_call = ToolCall(
        "c2",
        "mcp_call_tool",
        json.dumps({"name": "mcp__demo__get_item", "arguments": {"value": "x"}}),
    )
    ssh_call = ToolCall(
        "c3",
        "mcp_call_tool",
        json.dumps(
            {
                "name": "ssh_exec",
                "arguments": {"host": "h", "command": "uptime"},
            }
        ),
    )
    session = _session(tmp_path)
    scripted = ScriptedLLM(
        [
            _turn(tool_calls=[delete_call]),
            _turn(tool_calls=[get_call]),
            _turn(tool_calls=[ssh_call]),
            _turn(text="完成"),
        ]
    )
    agent = make_agent(
        llm=_llm(scripted),
        registry=registry,
        approval_service=ApprovalService(session, []),
        permission_rules=rules,
        defer_builtin_tools=True,
    )
    await agent.run(session, "按需工具")

    assert executed == ["mcp__demo__get_item"]
    contents = [
        cast(dict[str, Any], message)["content"]
        for message in session.messages
        if cast(dict[str, Any], message).get("role") == "tool"
    ]
    assert "permission_rule_deny" in contents[0]
    assert contents[1] == "ok:mcp__demo__get_item"
    assert "permission_rule_deny" in contents[2]


async def test_subagent_inherits_permission_rules_and_read_only_guard(
    tmp_path: Path,
) -> None:
    executed: list[str] = []
    registry = ToolRegistry(tmp_path)
    _register_tool(registry, executed, "mcp__srv__danger")
    _register_tool(registry, executed, "mcp__srv__write")
    rules = (PermissionRuleConfig(pattern="mcp__srv__danger", action="deny"),)
    parent_session = _stored_session(
        tmp_path, PermissionState(SandboxMode.READ_ONLY, ApprovalPolicy.NEVER)
    )
    parent = make_agent(
        llm=_llm(ScriptedLLM([_turn(text="空闲")])),
        registry=registry,
        approval_service=ApprovalService(parent_session, []),
        permission_rules=rules,
    )
    child_session = create_child_session(parent_session, label="sub")
    assert child_session.permission.sandbox is SandboxMode.READ_ONLY
    child_scripted = ScriptedLLM(
        [
            _turn(tool_calls=[ToolCall("c1", "mcp__srv__danger", json.dumps({"value": "x"}))]),
            _turn(tool_calls=[ToolCall("c2", "mcp__srv__write", json.dumps({"value": "x"}))]),
            _turn(text="完成"),
        ]
    )
    child = parent._make_child_agent(
        child_session,
        label="sub",
        llm=_llm(child_scripted),
        model=None,
        effort=None,
        registry=registry,
        notes=[],
        mcp_notes={},
        max_turns=5,
        on_status=lambda *_: None,
    )
    assert child._permission_rules == parent._permission_rules
    await child.run(child_session, "子任务")

    assert executed == []
    contents = [
        cast(dict[str, Any], message)["content"]
        for message in child_session.messages
        if cast(dict[str, Any], message).get("role") == "tool"
    ]
    assert "permission_rule_deny" in contents[0]
    assert "审批被拒绝" in contents[1]
