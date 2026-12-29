"""扩展层测试：[plugins.*] 配置、插件发现/激活/合并、OpenViking 插件、提示词注入与 /plugins。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from _runtime_factories import make_agent
from pydantic import SecretStr

from xsgent import cli
from xsgent.agent.approval import ApprovalService
from xsgent.agent.permissions import PermissionState
from xsgent.agent.session import Session
from xsgent.agent.tools import build_default_registry
from xsgent.config import ConfigError, McpServerConfig, PluginConfig, Settings, load_settings
from xsgent.extensions import loader
from xsgent.extensions.api import Plugin, PluginContext, PluginContribution, PluginError
from xsgent.extensions.builtin.openviking import (
    ADMIN_TOOLS,
    PRIVACY_TOOLS,
    READ_TOOLS,
    OpenVikingPlugin,
    mcp_endpoint,
)
from xsgent.extensions.loader import discover_plugins, load_extensions
from xsgent.extensions.mcp_client import McpManager, _resolve_headers
from xsgent.extensions.runtime import ExtensionRuntime
from xsgent.llm import LLM, AssistantTurn, TurnComplete
from xsgent.prompt import build_system_prompt

FIXTURE_SERVER = Path(__file__).parent / "fixtures" / "mcp_echo_server.py"


def _settings(**kwargs: Any) -> Settings:
    return Settings(api_key=SecretStr("k"), **kwargs)


# ---- 配置 -----------------------------------------------------------------


def test_parse_plugins_and_server_instructions(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'api_key = "k"\n'
        "[plugins.openviking]\n"
        'account = "default"\n'
        "[plugins.other]\n"
        "enabled = false\n"
        "[mcp_servers.x]\n"
        'command = "x"\n'
        'instructions = "use x carefully"\n',
        encoding="utf-8",
    )
    settings = load_settings(env={}, path=path)
    assert settings.plugins == (
        PluginConfig(name="openviking", options={"account": "default"}),
        PluginConfig(name="other", enabled=False),
    )
    assert settings.mcp_servers[0].instructions == "use x carefully"


@pytest.mark.parametrize(
    ("body", "needle"),
    [
        ('plugins = "x"\n', "plugins"),
        ('[plugins."a b"]\n', "不合法"),
        ('[plugins.a]\nenabled = "yes"\n', "enabled"),
        ('[mcp_servers.a]\ncommand = "x"\nbearer_token = "secret"\n', "bearer_token"),
    ],
)
def test_invalid_plugin_config(tmp_path: Path, body: str, needle: str) -> None:
    path = tmp_path / "config.toml"
    path.write_text('api_key = "k"\n' + body, encoding="utf-8")
    with pytest.raises(ConfigError, match=needle):
        load_settings(env={}, path=path)


# ---- 发现、激活与合并 -----------------------------------------------------


class FakePlugin:
    def __init__(
        self,
        name: str,
        *,
        servers: tuple[McpServerConfig, ...] = (),
        notes: tuple[str, ...] = (),
        error: Exception | None = None,
    ) -> None:
        self.name = name
        self.description = f"fake {name}"
        self._servers = servers
        self._notes = notes
        self._error = error
        self.contexts: list[PluginContext] = []

    def activate(self, ctx: PluginContext) -> PluginContribution:
        self.contexts.append(ctx)
        if self._error is not None:
            raise self._error
        return PluginContribution(mcp_servers=self._servers, prompt_notes=self._notes)


def _available(*plugins: FakePlugin) -> dict[str, tuple[Plugin, str]]:
    return {plugin.name: (cast(Plugin, plugin), "builtin") for plugin in plugins}


def test_load_activates_only_enabled_plugins(tmp_path: Path) -> None:
    on = FakePlugin("on", servers=(McpServerConfig(name="s1", command="x"),), notes=("note",))
    off = FakePlugin("off")
    idle = FakePlugin("idle")  # 可用但配置里没写
    settings = _settings(
        plugins=(
            PluginConfig(name="on", options={"k": 1}),
            PluginConfig(name="off", enabled=False),
        )
    )
    loaded = load_extensions(
        settings, tmp_path, available=_available(on, off, idle), env={"A": "1"}, home=tmp_path
    )
    assert [s.name for s in loaded.mcp_servers] == ["s1"]
    assert loaded.mcp_servers[0].source == "on"
    assert loaded.prompt_notes == ["note"]
    assert off.contexts == [] and idle.contexts == []
    (ctx,) = on.contexts
    assert ctx.options == {"k": 1} and ctx.env == {"A": "1"} and ctx.name == "on"
    states = {p.name: (p.enabled, p.active) for p in loaded.plugins}
    assert states == {"on": (True, True), "off": (False, False), "idle": (False, False)}
    assert loaded.notices == []


def test_failures_are_isolated(tmp_path: Path) -> None:
    good = FakePlugin("good", servers=(McpServerConfig(name="g", command="x"),))
    bad = FakePlugin("bad", error=PluginError("缺少 key"))
    buggy = FakePlugin("buggy", error=RuntimeError("boom"))
    settings = _settings(
        plugins=tuple(PluginConfig(name=n) for n in ("bad", "buggy", "good", "ghost"))
    )
    loaded = load_extensions(settings, tmp_path, available=_available(good, bad, buggy))
    assert [s.name for s in loaded.mcp_servers] == ["g"]
    errors = {p.name: p.error for p in loaded.plugins}
    assert errors["bad"] == "缺少 key"
    assert errors["buggy"] is not None and "boom" in errors["buggy"]
    assert errors["ghost"] is not None and "没有找到" in errors["ghost"]
    assert len(loaded.notices) == 3


def test_user_server_overrides_plugin_server(tmp_path: Path) -> None:
    plugin = FakePlugin("p", servers=(McpServerConfig(name="dup", url="http://plugin/mcp"),))
    other = FakePlugin("q", servers=(McpServerConfig(name="dup", command="q"),))
    settings = _settings(
        mcp_servers=(McpServerConfig(name="dup", command="mine"),),
        plugins=(PluginConfig(name="p"), PluginConfig(name="q")),
    )
    loaded = load_extensions(settings, tmp_path, available=_available(plugin, other))
    (server,) = loaded.mcp_servers
    assert server.command == "mine" and server.source is None
    assert len(loaded.notices) == 2 and all("重名" in n for n in loaded.notices)


def test_entry_point_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    good = FakePlugin("ext")

    def ep(name: str, obj: Any) -> Any:
        def load() -> Any:
            if isinstance(obj, Exception):
                raise obj
            return obj

        return SimpleNamespace(
            name=name, value=f"pkg:{name}", dist=SimpleNamespace(name="pkg"), load=load
        )

    eps = [
        ep("ext", good),
        ep("openviking", FakePlugin("openviking")),  # 与内置重名：忽略
        ep("broken", ImportError("no module")),
        ep("junk", object()),
    ]
    monkeypatch.setattr(loader, "entry_points", lambda group: eps)
    notices: list[str] = []
    found = discover_plugins(notices=notices)
    assert found["ext"] == (good, "entry-point:pkg")
    assert isinstance(found["openviking"][0], OpenVikingPlugin)
    assert found["openviking"][1] == "builtin"
    assert "broken" not in found and "junk" not in found
    assert len(notices) == 3


def test_runtime_is_none_without_extensions(tmp_path: Path) -> None:
    assert ExtensionRuntime.create(_settings(), tmp_path) is None


# ---- OpenViking 插件 ------------------------------------------------------


def _ov_ctx(tmp_path: Path, *, env: dict[str, str] | None = None, **options: object) -> Any:
    return PluginContext(
        name="openviking", root=tmp_path, home=tmp_path, env=env or {}, options=options
    )


def _write_cli_conf(tmp_path: Path, **values: object) -> Path:
    path = tmp_path / "ovcli.conf"
    path.write_text(json.dumps(values), encoding="utf-8")
    return path


def test_openviking_reads_cli_conf(tmp_path: Path) -> None:
    conf = _write_cli_conf(
        tmp_path, url="http://10.0.0.5:1933/", api_key="file-key", account="acc", user="me"
    )
    contribution = OpenVikingPlugin().activate(_ov_ctx(tmp_path, config_path=str(conf)))
    (server,) = contribution.mcp_servers
    assert server.name == "openviking" and server.url == "http://10.0.0.5:1933/mcp"
    assert server.bearer_token is not None
    assert server.bearer_token.get_secret_value() == "file-key"
    assert dict(server.headers) == {"X-OpenViking-Account": "acc", "X-OpenViking-User": "me"}
    assert set(server.trusted_tools) == READ_TOOLS
    assert set(server.disabled_tools) == PRIVACY_TOOLS | ADMIN_TOOLS
    assert server.instructions is not None and "viking://" in server.instructions
    # 参数级用法不进系统提示词，挂在对应工具的 description 上
    assert "level=[1]" not in server.instructions
    assert "level=[1]" in dict(server.tool_notes)["find"]
    assert all("file-key" not in line for line in contribution.summary)


def test_openviking_env_and_options_take_precedence(tmp_path: Path) -> None:
    conf = _write_cli_conf(tmp_path, url="http://file:1933", api_key="file-key", user="u")
    ctx = _ov_ctx(
        tmp_path,
        env={"OPENVIKING_URL": "http://env:1933", "OPENVIKING_API_KEY": "env-key"},
        config_path=str(conf),
        url="https://opt.example/mcp",
        user="opt-user",
        server_name="ov",
        privacy_tools=True,
        admin_tools=True,
        auto_approve_reads=False,
        extra_instructions="中文回答。",
        tool_timeout_seconds=30,
    )
    (server,) = OpenVikingPlugin().activate(ctx).mcp_servers
    assert server.url == "https://opt.example/mcp"
    assert server.bearer_token is not None
    assert server.bearer_token.get_secret_value() == "env-key"
    assert dict(server.headers) == {"X-OpenViking-User": "opt-user"}
    assert server.name == "ov"
    assert server.trusted_tools == () and server.disabled_tools == ()
    assert server.instructions is not None and server.instructions.endswith("中文回答。")
    assert server.tool_timeout_seconds == 30.0

    env_only = _ov_ctx(tmp_path, env={"OPENVIKING_URL": "http://env:1933"}, config_path=str(conf))
    (server,) = OpenVikingPlugin().activate(env_only).mcp_servers
    assert server.url == "http://env:1933/mcp"


@pytest.mark.parametrize(
    ("options", "needle"),
    [
        ({}, "API key"),  # 没有 ovcli.conf 也没有环境变量
        ({"typo": 1}, "未知选项"),
        ({"privacy_tools": "yes"}, "privacy_tools"),
        ({"server_name": "bad name"}, "server_name"),
        ({"url": "ftp://x"}, "http"),
    ],
)
def test_openviking_option_errors(tmp_path: Path, options: dict[str, object], needle: str) -> None:
    env = {} if not options else {"OPENVIKING_API_KEY": "k"}
    ctx = _ov_ctx(tmp_path, env=env, config_path=str(tmp_path / "none.conf"), **options)
    with pytest.raises(PluginError, match=needle):
        OpenVikingPlugin().activate(ctx)


def test_openviking_bad_cli_conf(tmp_path: Path) -> None:
    conf = tmp_path / "ovcli.conf"
    conf.write_text("{not json", encoding="utf-8")
    with pytest.raises(PluginError, match="无法读取"):
        OpenVikingPlugin().activate(_ov_ctx(tmp_path, config_path=str(conf)))


def test_mcp_endpoint() -> None:
    assert mcp_endpoint("http://h:1933") == "http://h:1933/mcp"
    assert mcp_endpoint("http://h:1933/mcp/") == "http://h:1933/mcp"


def test_bearer_token_header() -> None:
    config = McpServerConfig(
        name="x", url="http://h/mcp", bearer_token=SecretStr("t"), headers=(("A", "b"),)
    )
    assert _resolve_headers(config) == {"A": "b", "Authorization": "Bearer t"}


# ---- 提示词注入 -----------------------------------------------------------


def test_build_system_prompt_appends_extension_notes() -> None:
    prompt = build_system_prompt(PermissionState(), extension_notes=["note A", " ", "note B"])
    assert "# Extensions\nnote A\n\nnote B" in prompt
    # 扩展说明相对稳定，排在易变的权限状态之前（利于提示词缓存）
    assert prompt.index("# Extensions") < prompt.index("# Permissions")
    assert "# Extensions" not in build_system_prompt(PermissionState())


async def test_ready_server_instructions_become_prompt_notes(tmp_path: Path) -> None:
    config = McpServerConfig(
        name="echo",
        command=sys.executable,
        args=(str(FIXTURE_SERVER),),
        instructions="Use echo only for tests.",
        startup_timeout_seconds=60,
    )
    broken = McpServerConfig(
        name="broken", command=str(tmp_path / "missing"), instructions="never shown"
    )
    manager = McpManager([config, broken], root=tmp_path, log_dir=tmp_path / "logs")
    try:
        assert manager.prompt_notes() == []  # 还没连接
        await manager.start()
        (note,) = manager.prompt_notes()
        assert "`echo`" in note and "mcp__echo__*" in note
        assert "Use echo only for tests." in note
    finally:
        manager.close()


async def test_tool_notes_append_to_tool_description(tmp_path: Path) -> None:
    config = McpServerConfig(
        name="echo",
        command=sys.executable,
        args=(str(FIXTURE_SERVER),),
        tool_notes=(("echo", "Usage: only for tests."),),
        startup_timeout_seconds=60,
    )
    manager = McpManager([config], root=tmp_path, log_dir=tmp_path / "logs")
    try:
        await manager.start()
        tools = {tool.name: tool for tool in manager.registry_tools()}
        assert tools["mcp__echo__echo"].description.endswith("\nUsage: only for tests.")
        assert "Usage: only for tests." not in tools["mcp__echo__add"].description
    finally:
        manager.close()


async def test_agent_sends_extension_notes_in_system_prompt(tmp_path: Path) -> None:
    requests: list[Any] = []

    class OneShot:
        async def stream_turn(self, messages: list[Any], tools: Any = None) -> Any:
            requests.append(messages)
            yield TurnComplete(AssistantTurn(content="ok", tool_calls=[]), usage=None)

    session = Session(id="s", created_at="2026-12-21T00:00:00+08:00", cwd=str(tmp_path))
    agent = make_agent(
        llm=cast(LLM, OneShot()),
        registry=build_default_registry(tmp_path),
        approval_service=ApprovalService(session),
        extra_prompt_notes=["OpenViking usage note"],
    )
    await agent.run(session, "hi")
    assert requests[0][0]["role"] == "system"
    assert "OpenViking usage note" in requests[0][0]["content"]


# ---- /plugins -------------------------------------------------------------


class RecordingRenderer:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def info(self, text: str, **kwargs: Any) -> None:
        self.lines.append(text)

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def test_plugins_command(tmp_path: Path) -> None:
    renderer = RecordingRenderer()
    cli._print_plugins(None, cast(Any, renderer))
    assert "没有启用任何插件" in renderer.text

    good = FakePlugin("good", servers=(McpServerConfig(name="g", command="x"),))
    bad = FakePlugin("bad", error=PluginError("缺少 key"))
    settings = _settings(plugins=(PluginConfig(name="good"), PluginConfig(name="bad")))
    loaded = load_extensions(settings, tmp_path, available=_available(good, bad))
    runtime = ExtensionRuntime(loaded, None)
    renderer = RecordingRenderer()
    cli._print_plugins(runtime, cast(Any, renderer))
    assert "good [已启用] builtin" in renderer.text
    assert "MCP 服务器：g" in renderer.text
    assert "bad [失败]" in renderer.text and "缺少 key" in renderer.text
    assert "/plugins" in cli._slash_candidates("/pl")
