"""MCP 客户端测试：配置解析、工具名与结果转换、真实 stdio 服务器集成、审批与 /mcp 命令。

集成测试用 tests/fixtures/mcp_echo_server.py（官方 SDK 写的最小 stdio 服务器），
不访问网络。
"""

from __future__ import annotations

import asyncio
import copy
import json
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from _runtime_factories import make_agent

from xsgent import cli
from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest, ApprovalService
from xsgent.agent.permissions import PermissionState
from xsgent.agent.session import Session
from xsgent.agent.tools import ToolError, build_default_registry
from xsgent.config import ConfigError, McpServerConfig, load_settings
from xsgent.extensions.loader import LoadedExtensions
from xsgent.extensions.mcp_client import (
    MAX_TOOL_NAME_LENGTH,
    McpManager,
    McpServerState,
    format_call_result,
    sanitize_tool_name,
)
from xsgent.extensions.runtime import ExtensionRuntime
from xsgent.llm import LLM, AssistantTurn, StreamEvent, ToolCall, TurnComplete

FIXTURE_SERVER = Path(__file__).parent / "fixtures" / "mcp_echo_server.py"


# ---- 配置解析 -------------------------------------------------------------


def _settings_from(tmp_path: Path, body: str) -> Any:
    path = tmp_path / "config.toml"
    path.write_text('api_key = "k"\n' + body, encoding="utf-8")
    return load_settings(env={}, path=path)


def test_parse_stdio_and_http_servers(tmp_path: Path) -> None:
    settings = _settings_from(
        tmp_path,
        "[mcp_servers.fs]\n"
        'command = "npx"\n'
        'args = ["-y", "server-fs", "."]\n'
        'env = { B = "2", A = "1" }\n'
        'env_vars = ["GITHUB_TOKEN"]\n'
        'trusted_tools = ["read"]\n'
        "startup_timeout_seconds = 5\n"
        "[mcp_servers.remote]\n"
        'url = "https://example.com/mcp"\n'
        'bearer_token_env_var = "TOKEN"\n'
        "trust = true\n"
        "enabled = false\n",
    )
    fs, remote = settings.mcp_servers  # 按名字排序
    assert fs.name == "fs" and fs.transport == "stdio"
    assert fs.args == ("-y", "server-fs", ".")
    assert fs.env == (("A", "1"), ("B", "2"))
    assert fs.env_vars == ("GITHUB_TOKEN",)
    assert fs.trusted_tools == ("read",)
    assert fs.startup_timeout_seconds == 5.0
    assert fs.describe_target() == "npx -y server-fs ."
    assert remote.transport == "http" and remote.trust and not remote.enabled
    assert remote.bearer_token_env_var == "TOKEN"


def test_no_mcp_servers_by_default(tmp_path: Path) -> None:
    assert _settings_from(tmp_path, "").mcp_servers == ()


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        ('mcp_servers = "x"\n', "mcp_servers"),
        ('[mcp_servers."bad name"]\ncommand = "x"\n', "不合法"),
        ("[mcp_servers.a]\n", "command"),
        ('[mcp_servers.a]\ncommand = "x"\nurl = "http://h"\n', "之一"),
        ('[mcp_servers.a]\nurl = "ftp://h"\n', "url"),
        ('[mcp_servers.a]\nurl = "http://h"\nargs = ["x"]\n', "args"),
        ('[mcp_servers.a]\ncommand = "x"\nheaders = { A = "b" }\n', "headers"),
        ('[mcp_servers.a]\ncommand = "x"\nargs = "x"\n', "args"),
        ('[mcp_servers.a]\ncommand = "x"\nenv = { A = 1 }\n', "env"),
        ('[mcp_servers.a]\ncommand = "x"\ntrust = "yes"\n', "trust"),
        ('[mcp_servers.a]\ncommand = "x"\ntool_timeout_seconds = 0\n', "tool_timeout"),
        ('[mcp_servers.a]\ncommand = "x"\ntypo = 1\n', "typo"),
    ],
)
def test_invalid_mcp_config(tmp_path: Path, body: str, needle: str) -> None:
    with pytest.raises(ConfigError, match=needle):
        _settings_from(tmp_path, body)


# ---- 工具名与结果转换 -----------------------------------------------------


def test_sanitize_tool_name() -> None:
    assert sanitize_tool_name("fs", "read_file") == "mcp__fs__read_file"
    dotted = sanitize_tool_name("fs", "read.file")
    assert dotted.startswith("mcp__fs__read_file_") and dotted != sanitize_tool_name(
        "fs", "read_file"
    )
    long_name = sanitize_tool_name("srv", "x" * 200)
    assert len(long_name) <= MAX_TOOL_NAME_LENGTH
    assert long_name != sanitize_tool_name("srv", "x" * 199)  # 截断后仍不撞名


def test_format_call_result_handles_content_kinds() -> None:
    result = SimpleNamespace(
        content=[
            SimpleNamespace(type="text", text="hello"),
            SimpleNamespace(type="image", mime_type="image/png", data="AAAA"),
            SimpleNamespace(
                type="resource",
                resource=SimpleNamespace(uri="file:///a", text="body", mime_type=None),
            ),
            SimpleNamespace(type="resource_link", uri="file:///b", name="b"),
        ],
        structured_content=None,
    )
    text = format_call_result(result)
    assert "hello" in text
    assert "image/png" in text
    assert "[资源 file:///a]\nbody" in text
    assert "file:///b" in text


def test_format_call_result_falls_back_to_structured() -> None:
    result = SimpleNamespace(content=[], structured_content={"answer": 42})
    assert json.loads(format_call_result(result)) == {"answer": 42}
    assert format_call_result(SimpleNamespace(content=[], structured_content=None))


# ---- 真实 stdio 服务器 ----------------------------------------------------


def _echo_config(name: str = "echo", **overrides: Any) -> McpServerConfig:
    return McpServerConfig(
        name=name,
        command=sys.executable,
        args=(str(FIXTURE_SERVER),),
        startup_timeout_seconds=60,
        **overrides,
    )


@pytest.fixture
def manager_factory(tmp_path: Path) -> Iterator[Any]:
    managers: list[McpManager] = []

    def make(*configs: McpServerConfig) -> McpManager:
        manager = McpManager(configs, root=tmp_path, log_dir=tmp_path / "logs")
        managers.append(manager)
        return manager

    yield make
    for manager in managers:
        manager.close()


async def test_manager_connects_lists_and_calls_tools(tmp_path: Path, manager_factory: Any) -> None:
    manager: McpManager = manager_factory(_echo_config())
    assert await manager.start() == []
    (status,) = manager.statuses()
    assert status.state is McpServerState.READY
    assert status.server_info is not None and "echo-test" in status.server_info
    tools = {tool.name: tool for tool in manager.registry_tools()}
    assert set(tools) == {"mcp__echo__echo", "mcp__echo__add", "mcp__echo__fail"}
    add = tools["mcp__echo__add"]
    assert add.requires_approval and add.source == "mcp:echo"
    assert add.parameters_schema()["required"] == ["a", "b"]

    assert await manager.call_tool("echo", "add", {"a": 2, "b": 3}) == "5"
    with pytest.raises(ToolError, match="返回错误"):
        await manager.call_tool("echo", "fail", {"reason": "boom"})

    # 服务器的 stderr 进了日志文件，没有打到终端
    await manager.call_tool("echo", "echo", {"text": "logged"})
    await asyncio.sleep(0.2)
    assert "echo called: logged" in (tmp_path / "logs" / "echo.log").read_text()


def test_connection_survives_across_event_loops(manager_factory: Any) -> None:
    """行模式每回合一个新的 asyncio.run：连接必须跨事件循环复用。"""
    manager: McpManager = manager_factory(_echo_config())

    async def turn(text: str) -> str:
        await manager.start()
        return await manager.call_tool("echo", "echo", {"text": text})

    assert asyncio.run(turn("one")) == "one"
    assert asyncio.run(turn("two")) == "two"


async def test_registry_executes_mcp_tool(tmp_path: Path, manager_factory: Any) -> None:
    manager: McpManager = manager_factory(_echo_config())
    await manager.start()
    registry = build_default_registry(tmp_path)
    for tool in manager.registry_tools():
        registry.register(tool)
    names = [schema["function"]["name"] for schema in registry.schemas()]
    assert "mcp__echo__add" in names and "read_file" in names
    assert await registry.execute("mcp__echo__add", '{"a": 1, "b": 1}') == "2"
    with pytest.raises(ToolError, match="JSON 对象"):
        await registry.execute("mcp__echo__add", "[1, 2]")


async def test_tool_filters_and_trust(manager_factory: Any) -> None:
    manager: McpManager = manager_factory(
        _echo_config("a", enabled_tools=("echo", "add"), disabled_tools=("add",)),
        _echo_config("b", trust=True),
        _echo_config("c", trusted_tools=("add",)),
    )
    await manager.start()
    tools = {tool.name: tool for tool in manager.registry_tools()}
    assert [name for name in tools if name.startswith("mcp__a__")] == ["mcp__a__echo"]
    assert not tools["mcp__b__fail"].requires_approval
    assert not tools["mcp__c__add"].requires_approval
    assert tools["mcp__c__echo"].requires_approval


async def test_failed_server_is_reported_once_and_others_still_work(
    tmp_path: Path, manager_factory: Any
) -> None:
    broken = McpServerConfig(
        name="broken", command=str(tmp_path / "does-not-exist"), startup_timeout_seconds=10
    )
    disabled = _echo_config("off", enabled=False)
    manager: McpManager = manager_factory(broken, _echo_config(), disabled)
    failures = await manager.start()
    assert [status.name for status in failures] == ["broken"]
    assert failures[0].error
    assert await manager.start() == []  # 同一次失败只报告一次
    states = {status.name: status.state for status in manager.statuses()}
    assert states == {
        "broken": McpServerState.FAILED,
        "echo": McpServerState.READY,
        "off": McpServerState.DISABLED,
    }
    assert all(tool.source == "mcp:echo" for tool in manager.registry_tools())
    with pytest.raises(ToolError, match="未连接"):
        await manager.call_tool("broken", "x", {})
    with pytest.raises(ValueError, match="禁用"):
        await manager.restart("off")


async def test_startup_timeout(tmp_path: Path, manager_factory: Any) -> None:
    hang = McpServerConfig(
        name="hang",
        command=sys.executable,
        args=("-c", "import time; time.sleep(30)"),
        startup_timeout_seconds=0.5,
    )
    manager: McpManager = manager_factory(hang)
    (failure,) = await manager.start()
    assert failure.error is not None and "超时" in failure.error


async def test_missing_mcp_package_fails_instead_of_hanging(
    monkeypatch: Any, manager_factory: Any
) -> None:
    """回归：缺少 mcp 包时导入失败，曾让 ready 事件永远不 set，每个回合都卡在等待连接。"""
    import builtins

    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "mcp" or name.startswith("mcp."):
            raise ModuleNotFoundError("No module named 'mcp'", name="mcp")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    manager: McpManager = manager_factory(_echo_config())
    (failure,) = await asyncio.wait_for(manager.start(), timeout=5)
    assert failure.state is McpServerState.FAILED
    assert failure.error is not None and "缺少依赖 mcp" in failure.error


async def test_restart_reconnects(manager_factory: Any) -> None:
    manager: McpManager = manager_factory(_echo_config())
    await manager.start()
    (status,) = await manager.restart("echo")
    assert status.state is McpServerState.READY
    assert await manager.call_tool("echo", "echo", {"text": "again"}) == "again"
    with pytest.raises(KeyError):
        await manager.restart("missing")


def test_close_is_idempotent_and_blocks_further_use(manager_factory: Any) -> None:
    manager: McpManager = manager_factory(_echo_config())
    asyncio.run(manager.start())
    manager.close()
    manager.close()
    with pytest.raises(RuntimeError):
        asyncio.run(manager.call_tool("echo", "echo", {"text": "x"}))


# ---- Agent 循环中的审批 ---------------------------------------------------


class ScriptedLLM:
    def __init__(self, turns: list[list[StreamEvent]]) -> None:
        self._turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    async def stream_turn(
        self, messages: list[Any], tools: list[Any] | None = None
    ) -> AsyncIterator[StreamEvent]:
        self.requests.append({"messages": copy.deepcopy(messages), "tools": tools})
        for event in self._turns.pop(0):
            yield event


def _call_then_answer(name: str, arguments: dict[str, Any]) -> ScriptedLLM:
    call = ToolCall(id="c1", name=name, arguments=json.dumps(arguments))
    return ScriptedLLM(
        [
            [TurnComplete(AssistantTurn(content="", tool_calls=[call]), usage=None)],
            [TurnComplete(AssistantTurn(content="done", tool_calls=[]), usage=None)],
        ]
    )


def _session(tmp_path: Path, preset: str) -> Session:
    return Session(
        id="s",
        created_at="2026-12-21T00:00:00+08:00",
        cwd=str(tmp_path),
        permission=PermissionState.from_preset(preset),
    )


async def _run_mcp_call(
    tmp_path: Path,
    manager: McpManager,
    *,
    preset: str,
    outcome: ApprovalOutcome | None,
) -> tuple[str, list[ApprovalRequest]]:
    await manager.start()
    registry = build_default_registry(tmp_path)
    for tool in manager.registry_tools():
        registry.register(tool)
    session = _session(tmp_path, preset)
    requests: list[ApprovalRequest] = []

    async def respond(request: ApprovalRequest) -> ApprovalOutcome:
        requests.append(request)
        if outcome is None:
            raise AssertionError("不应该触发审批")
        return outcome

    scripted = _call_then_answer("mcp__echo__add", {"a": 20, "b": 22})
    agent = make_agent(
        llm=cast(LLM, scripted),
        registry=registry,
        approval_service=ApprovalService(session, [respond]),
    )
    await agent.run(session, "add")
    tool_message = scripted.requests[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    return tool_message["content"], requests


async def test_mcp_tool_requires_approval(tmp_path: Path, manager_factory: Any) -> None:
    manager: McpManager = manager_factory(_echo_config())
    result, requests = await _run_mcp_call(
        tmp_path, manager, preset="workspace-write", outcome=ApprovalOutcome.ALLOWED_ONCE
    )
    assert result == "42"
    (request,) = requests
    assert request.tool_name == "mcp__echo__add"
    assert request.requested_mode is None
    assert request.display_reason is not None and "沙箱之外" in request.display_reason


async def test_rejected_mcp_tool_is_not_called(tmp_path: Path, manager_factory: Any) -> None:
    manager: McpManager = manager_factory(_echo_config())
    result, requests = await _run_mcp_call(
        tmp_path, manager, preset="read-only", outcome=ApprovalOutcome.REJECTED
    )
    assert "审批被拒绝" in result and len(requests) == 1


async def test_trusted_and_danger_skip_approval(tmp_path: Path, manager_factory: Any) -> None:
    trusted: McpManager = manager_factory(_echo_config(trust=True))
    result, _ = await _run_mcp_call(tmp_path, trusted, preset="workspace-write", outcome=None)
    assert result == "42"
    plain: McpManager = manager_factory(_echo_config())
    result, _ = await _run_mcp_call(tmp_path, plain, preset="danger-full-access", outcome=None)
    assert result == "42"


# ---- /mcp 与 /tools -------------------------------------------------------


class RecordingRenderer:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, text: str, **kwargs: Any) -> None:
        self.lines.append(text)

    def notice(self, text: str) -> None:
        self.lines.append(text)

    def error(self, text: str) -> None:
        self.lines.append(text)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


async def test_mcp_command_without_config() -> None:
    renderer = RecordingRenderer()
    await cli._handle_mcp_command("", None, cast(Any, renderer))
    assert "没有配置 MCP 服务器" in renderer.text


async def test_mcp_command_lists_and_restarts(manager_factory: Any) -> None:
    manager: McpManager = manager_factory(_echo_config())
    renderer = RecordingRenderer()
    await cli._handle_mcp_command("", manager, cast(Any, renderer))
    assert "echo [已连接] stdio" in renderer.text
    assert "mcp__echo__add [需确认]" in renderer.text

    renderer = RecordingRenderer()
    await cli._handle_mcp_command("restart echo", manager, cast(Any, renderer))
    assert "已重新连接：3 个工具" in renderer.text

    renderer = RecordingRenderer()
    await cli._handle_mcp_command("restart nope", manager, cast(Any, renderer))
    assert "未知 MCP 服务器" in renderer.text


async def test_runtime_reports_failures_and_registers_tools(
    tmp_path: Path, manager_factory: Any
) -> None:
    broken = McpServerConfig(name="broken", command=str(tmp_path / "missing"))
    manager: McpManager = manager_factory(broken, _echo_config())
    runtime = ExtensionRuntime(LoadedExtensions(), manager)
    registry = build_default_registry(tmp_path)
    renderer = RecordingRenderer()
    # 首轮默认宽限 0.3s（非阻塞）；测试里给足时间以验证 echo 注册与失败提示
    await runtime.prepare_turn(registry, renderer.notice, startup_grace_seconds=5.0)
    assert "MCP 服务器 broken 连接失败" in renderer.text
    assert registry.get("mcp__echo__echo") is not None


def test_slash_completion_includes_mcp() -> None:
    assert "/mcp" in cli._slash_candidates("/m")
    assert cli._slash_candidates("/mcp re") == ["restart"]


@pytest.mark.parametrize("allow", [True, False])
async def test_deferred_mcp_uses_original_approval(tmp_path: Path, allow: bool) -> None:
    from xsgent.agent.mcp_discovery import CALL, SEARCH, discovery_registry, resolve_mcp_call
    from xsgent.agent.tools import Tool, ToolContext

    registry = build_default_registry(tmp_path)
    executed: list[dict[str, Any]] = []
    approvals: list[str] = []

    async def execute(args: dict[str, Any], context: ToolContext) -> str:
        executed.append(args)
        return "执行成功"

    async def respond(request: ApprovalRequest) -> ApprovalOutcome:
        approvals.append(request.tool_name)
        return ApprovalOutcome.ALLOWED_ONCE if allow else ApprovalOutcome.REJECTED

    for i in range(6):
        registry.register(
            Tool(
                f"mcp__demo__test{i}",
                "目录测试",
                None,
                execute,
                source="mcp:demo",
                requires_approval=True,
            )
        )
    target = "mcp__demo__test5"
    small = registry.fork(include=lambda t: t.name != target)
    assert discovery_registry(small) is small
    wrapped = ToolCall("c2", CALL, json.dumps({"name": target, "arguments": {"item": "内容"}}))
    assert resolve_mcp_call(small, wrapped) == wrapped
    invalid = ToolCall("bad", CALL, json.dumps({"name": "run_command", "arguments": {}}))
    assert resolve_mcp_call(registry, invalid) == invalid
    lookup = ToolCall("c1", SEARCH, json.dumps({"query": "demo", "limit": 2, "offset": 4}))
    scripted = ScriptedLLM(
        [
            [TurnComplete(AssistantTurn("", [lookup]))],
            [TurnComplete(AssistantTurn("", [wrapped]))],
            [TurnComplete(AssistantTurn("done"))],
        ]
    )
    from xsgent.agent.experts import AgentFeatures
    from xsgent.agent.session import SessionStore
    from xsgent.app.audit.aggregator import build_session_audit

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.permission = PermissionState.from_preset("workspace-write")
    features = AgentFeatures(mcp_catalog=({"name": "demo", "schema_tokens": 9000},))
    agent = make_agent(
        llm=cast(LLM, scripted),
        registry=registry,
        features=features,
        approval_service=ApprovalService(session, [respond]),
    )
    await agent.run(session, "查询")
    tools = scripted.requests[0]["tools"]
    names = {t["function"]["name"] for t in tools}
    assert {CALL, SEARCH} <= names and target not in names
    assert tools == scripted.requests[2]["tools"]
    result = json.loads(scripted.requests[1]["messages"][-1]["content"])
    assert result["total"] == 6 and result["next_offset"] is None
    assert result["tools"][1]["name"] == target
    assert approvals == [target]
    assert executed == ([{"item": "内容"}] if allow else [])
    assert scripted.requests[2]["messages"][-1]["tool_call_id"] == "c2"
    report = build_session_audit(store, session.id)
    (server,) = report["mcp"]["servers"]
    assert server["deferred"] and server["schema_tokens"] == 0
    assert server["calls"] == 1


async def test_mcp_search_uses_or_scoring_and_compact_schema(tmp_path: Path) -> None:
    from xsgent.agent.mcp_discovery import SEARCH, discovery_registry
    from xsgent.agent.tools import Tool, ToolContext

    registry = build_default_registry(tmp_path)

    async def noop(args: dict[str, Any], context: ToolContext) -> str:
        return "ok"

    specs = [
        ("mcp__openviking__search", "语义检索上下文"),
        ("mcp__openviking__read", "读取资源原文"),
        ("mcp__openviking__find", "向量检索"),
        ("mcp__openviking__grep", "正则匹配"),
        ("mcp__openviking__list", "列出目录"),
        ("mcp__openviking__write", "写入笔记"),
    ]
    for name, desc in specs:
        registry.register(Tool(name, desc, None, noop, source="mcp:openviking"))

    deferred = discovery_registry(registry)
    # 多词查询不应因 AND 匹配直接归零，应按命中排序返回
    multi = json.loads(
        await deferred.execute(
            SEARCH,
            json.dumps({"query": "openviking search read remember", "limit": 3}),
        )
    )
    assert multi["total"] == 6
    names = [item["name"] for item in multi["tools"]]
    assert names[0] == "mcp__openviking__read" or names[0] == "mcp__openviking__search"
    assert set(names[:2]) == {"mcp__openviking__search", "mcp__openviking__read"}
    assert "parameters" not in multi["tools"][0]
    assert "hint" in multi

    # 精确查询单个工具或显式 include_schema=true 返回完整 parameters
    single = json.loads(
        await deferred.execute(
            SEARCH,
            json.dumps({"query": "mcp__openviking__search", "limit": 3}),
        )
    )
    assert single["tools"][0]["name"] == "mcp__openviking__search"
    assert "parameters" in single["tools"][0]

    full = json.loads(
        await deferred.execute(
            SEARCH,
            json.dumps({"query": "openviking", "limit": 2, "include_schema": True}),
        )
    )
    assert all("parameters" in item for item in full["tools"])


def test_compact_mcp_output_spills_and_redacts_large_payload(tmp_path: Path) -> None:
    """超限 MCP 返回值先脱敏、再按 head-tail 裁剪，并落盘留底供回读。"""
    from xsgent.agent.result_tools import load_spill
    from xsgent.agent.tools import ToolContext
    from xsgent.extensions.mcp_client import MCP_OUTPUT_BUDGET_CHARS, _compact_mcp_output

    context = ToolContext(root=tmp_path, spill_dir=tmp_path / "session")
    small = "ok api_key=secret-value-123"
    small_out = _compact_mcp_output(small, context)
    assert "secret-value-123" not in small_out
    assert "ref=out-" not in small_out

    big = "\n".join(
        [f"HEAD-{i}" for i in range(10)]
        + [f"row-{i}: " + ("内容" * 40) for i in range(200)]
        + ["TAIL-MARKER-END", "password=top-secret-xyz"]
    )
    out = _compact_mcp_output(big, context)
    assert "HEAD-0" in out
    assert "TAIL-MARKER-END" in out
    assert "top-secret-xyz" not in out
    assert "ref=out-1" in out
    assert len(out) < MCP_OUTPUT_BUDGET_CHARS + 500
    raw = load_spill(context, "out-1")
    assert "TAIL-MARKER-END" in raw
    assert "top-secret-xyz" not in raw


async def test_defer_builtin_tools_and_resolve_call(tmp_path: Path) -> None:
    """defer_builtin=True 时低频内置工具转入按需目录，核心工具保持直曝。"""
    from xsgent.agent.mcp_discovery import (
        CALL,
        DEFERRED_BUILTIN_TOOLS,
        SEARCH,
        discovery_registry,
        resolve_mcp_call,
    )

    registry = build_default_registry(tmp_path)
    visible = discovery_registry(registry, defer_builtin=True)
    names = {t.name for t in visible.list_tools()}
    assert {"read_file", "edit_file", "grep", "glob", "list_dir", "run_command"} <= names
    assert {SEARCH, CALL} <= names
    for name in ("ssh_exec", "data_analyze", "calculate", "outline", "read_symbol"):
        assert name in DEFERRED_BUILTIN_TOOLS
        assert name not in names

    found = json.loads(await visible.execute(SEARCH, json.dumps({"query": "ssh_exec"})))
    assert found["tools"][0]["name"] == "ssh_exec"
    assert "parameters" in found["tools"][0]

    wrapped = ToolCall(
        "c1", CALL, json.dumps({"name": "calculate", "arguments": {"expression": "1+1"}})
    )
    resolved = resolve_mcp_call(registry, wrapped)
    assert resolved.name == "calculate"
