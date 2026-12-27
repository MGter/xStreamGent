"""设计 0020 Phase 5 专项测试：不可变扩展快照、声明式 plugin.toml 与 E2–E4 贡献点。

覆盖：
- 快照原子回滚、成功重载、确定性合并与优先级（内置命令不可被覆盖）；
- 回合首轮非阻塞宽限（慢 MCP）与下一回合自动注册；
- McpManager.reconcile 保留未变更连接对象；
- project plugin.toml 的“发现不等于启用 + 工作区显式授权”安全门控；
- 插件 hook / command（模板与 handler）/ skill 端到端，以及重载后无残留；
- 父级复核回归：prepare_turn 等待期间热重载不混代、跨根 reload、失败回滚。
"""

from __future__ import annotations

import asyncio
import importlib
import shlex
import sys
import time
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import BaseModel, SecretStr

from xsgent.agent.session import SessionStore
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry, build_default_registry
from xsgent.app import commands, turns
from xsgent.app.commands import CommandContext, CompletionContext
from xsgent.config import McpServerConfig, PluginConfig, Settings
from xsgent.extensions import loader as loader_mod
from xsgent.extensions.api import Plugin, PluginContext, PluginContribution, PluginError
from xsgent.extensions.declarative import DeclarativePlugin, load_manifest
from xsgent.extensions.features import (
    PLUGIN_HOOK_TIMEOUT_SECONDS,
    HookConfig,
    ShellHookRunner,
    Skill,
    load_features,
)
from xsgent.extensions.loader import discover_plugins, load_extensions
from xsgent.extensions.mcp_client import McpManager, McpServerState
from xsgent.extensions.runtime import ExtensionRuntime
from xsgent.extensions.snapshot import (
    PluginCommandSpec,
    build_extension_snapshot,
    workspace_authorized,
)

FIXTURE_SERVER = Path(__file__).parent / "fixtures" / "mcp_echo_server.py"


def _settings(**kwargs: Any) -> Settings:
    return Settings(api_key=SecretStr("k"), **kwargs)


class _NoArgs(BaseModel):
    pass


async def _noop(args: Any, context: ToolContext) -> str:
    del args, context
    return "ok"


class RecordingRenderer:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warnings: list[str] = []
        self.errors: list[str] = []
        self.notices: list[str] = []

    def info(self, message: str, **kwargs: Any) -> None:
        del kwargs
        self.infos.append(message)

    def warning(self, message: str, **kwargs: Any) -> None:
        del kwargs
        self.warnings.append(message)

    def error(self, message: str, **kwargs: Any) -> None:
        del kwargs
        self.errors.append(message)

    def notice(self, message: str, **kwargs: Any) -> None:
        del kwargs
        self.notices.append(message)

    @property
    def text(self) -> str:
        return "\n".join([*self.infos, *self.warnings, *self.errors, *self.notices])


class StubPlugin:
    def __init__(
        self,
        name: str,
        *,
        tools: tuple[Tool, ...] = (),
        notes: tuple[str, ...] = (),
        commands: tuple[PluginCommandSpec, ...] = (),
        hooks: tuple[HookConfig, ...] = (),
        skills: tuple[Skill, ...] = (),
        servers: tuple[McpServerConfig, ...] = (),
        error: Exception | None = None,
    ) -> None:
        self.name = name
        self.description = f"stub {name}"
        self._contribution = PluginContribution(
            mcp_servers=servers,
            tools=tools,
            prompt_notes=notes,
            commands=commands,
            hooks=hooks,
            skills=skills,
        )
        self._error = error
        self.contexts: list[PluginContext] = []

    def activate(self, ctx: PluginContext) -> PluginContribution:
        self.contexts.append(ctx)
        if self._error is not None:
            raise self._error
        return self._contribution


def _available(*plugins: StubPlugin) -> dict[str, tuple[Plugin, str]]:
    return {plugin.name: (cast(Plugin, plugin), "builtin") for plugin in plugins}


def _write_plugin_toml(base: Path, name: str, body: str) -> Path:
    path = base / name / "plugin.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    return path


def _write_skill(path: Path, name: str, description: str = "演示 skill") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n{sys.executable}\n",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# 快照原子重载与确定性合并
# ---------------------------------------------------------------------------


async def test_reload_failure_rolls_back_v1_snapshot(tmp_path: Path) -> None:
    """首次加载成功 v1 → 坏插件选项 reload → 保留 v1 快照且输出错误 notice。"""
    settings = _settings(plugins=(PluginConfig(name="media", options={"ffprobe": "ffprobe"}),))
    runtime = ExtensionRuntime.create(settings, tmp_path)
    assert runtime is not None
    v1 = runtime.snapshot
    assert v1.version == 1
    assert {tool.name for tool in v1.tools} == {"media_probe", "media_frames"}
    runtime.take_notices()

    broken = _settings(plugins=(PluginConfig(name="media", options={"typo": 1}),))
    report = runtime.reload(broken, tmp_path)
    assert report.applied is False
    assert report.version == 1
    assert runtime.snapshot is v1
    assert runtime.snapshot.root == v1.root
    assert {tool.name for tool in runtime.snapshot.tools} == {"media_probe", "media_frames"}
    assert any("未知选项" in err for err in report.errors)
    notices = runtime.take_notices()
    assert any("未知选项" in message for message in notices)


async def test_reload_applies_declarative_v2_without_mutating_v1(
    tmp_path: Path, _isolated_xsgent_home: Path
) -> None:
    """声明式插件修改清单后 reload：版本递增、生效新内容，旧快照对象保持不变。"""
    home = _isolated_xsgent_home
    manifest = _write_plugin_toml(
        home / "plugins",
        "demo",
        'name = "demo"\n'
        'description = "演示插件"\n'
        'prompt_notes = ["note-v1"]\n'
        "[[commands]]\n"
        'name = "/v1"\n'
        'summary = "旧命令"\n'
        'prompt_template = "处理 {args}"\n',
    )
    settings = _settings(plugins=(PluginConfig(name="demo"),))
    runtime = ExtensionRuntime.create(settings, tmp_path)
    assert runtime is not None
    v1 = runtime.snapshot
    assert [cmd.name for cmd in v1.commands] == ["/v1"]
    assert v1.prompt_notes == ("note-v1",)

    manifest.write_text(
        'name = "demo"\n'
        'prompt_notes = ["note-v2"]\n'
        "[[commands]]\n"
        'name = "/v2"\n'
        'summary = "新命令"\n'
        'prompt_template = "处理 {args}"\n',
        encoding="utf-8",
    )
    report = runtime.reload(settings, tmp_path)
    assert report.applied is True and report.version == 2
    v2 = runtime.snapshot
    assert v2.version == 2
    assert [cmd.name for cmd in v2.commands] == ["/v2"]
    assert v2.prompt_notes == ("note-v2",)
    # 旧快照不可变，不因重载被原地修改
    assert [cmd.name for cmd in v1.commands] == ["/v1"]
    assert v1.prompt_notes == ("note-v1",)


def test_snapshot_merge_precedence_and_determinism(tmp_path: Path) -> None:
    """用户配置 > 插件名字典序先到先得；相同输入不同插入顺序产出同一快照。"""
    skill = Skill(
        name="shared-skill",
        description="共享 skill",
        path=tmp_path / "SKILL.md",
        source="plugin",
        enabled=True,
    )
    alpha = StubPlugin(
        "alpha",
        tools=(
            Tool("dup", "alpha dup", _NoArgs, _noop),
            Tool("alpha_only", "alpha", _NoArgs, _noop),
        ),
        notes=("alpha note",),
        commands=(PluginCommandSpec(name="/shared", summary="a", prompt_template="a"),),
        hooks=(HookConfig(name="shared-hook", event="pre_tool", command="true"),),
        skills=(skill,),
        servers=(
            McpServerConfig(name="race-srv", url="http://alpha.example/mcp"),
            McpServerConfig(name="user-srv", url="http://alpha.example/user"),
        ),
    )
    zeta = StubPlugin(
        "zeta",
        tools=(
            Tool("dup", "zeta dup", _NoArgs, _noop),
            Tool("zeta_only", "zeta", _NoArgs, _noop),
        ),
        notes=("zeta note",),
        commands=(
            PluginCommandSpec(name="/shared", summary="z", prompt_template="z"),
            PluginCommandSpec(name="/zeta", summary="z", prompt_template="z"),
        ),
        hooks=(HookConfig(name="shared-hook", event="pre_tool", command="true"),),
        skills=(skill,),
        servers=(
            McpServerConfig(name="race-srv", url="http://zeta.example/mcp"),
            McpServerConfig(name="user-srv", url="http://zeta.example/user"),
        ),
    )
    settings = _settings(
        mcp_servers=(McpServerConfig(name="user-srv", url="http://user.example/mcp"),),
        plugins=(PluginConfig(name="zeta"), PluginConfig(name="alpha")),
    )
    one = build_extension_snapshot(
        settings, tmp_path, version=1, available=_available(alpha, zeta), home=tmp_path
    )
    two = build_extension_snapshot(
        settings, tmp_path, version=1, available=_available(zeta, alpha), home=tmp_path
    )
    assert one == two
    # 工具：插件名字典序 alpha 先到先得
    assert [tool.name for tool in one.tools] == ["dup", "alpha_only", "zeta_only"]
    assert one.tools[0].source == "plugin:alpha"
    # 命令：字典序先到先得
    assert [cmd.name for cmd in one.commands] == ["/shared", "/zeta"]
    assert one.commands[0].plugin_name == "alpha"
    # 钩子 / skill：字典序先到先得
    assert [hook.name for hook in one.hooks] == ["shared-hook"]
    assert one.hooks[0].source == "plugin:alpha"
    assert [item.name for item in one.skills] == ["shared-skill"]
    # MCP 服务器：用户配置优先；插件间字典序先到先得
    servers = {server.name: server for server in one.mcp_servers}
    assert servers["user-srv"].source is None
    assert servers["user-srv"].url == "http://user.example/mcp"
    assert servers["race-srv"].source == "alpha"
    assert servers["race-srv"].url == "http://alpha.example/mcp"
    # 提示词按插件排序（alpha 在 zeta 前）
    assert one.prompt_notes == ("alpha note", "zeta note")
    notices = "\n".join(one.notices)
    for needle in ("dup", "/shared", "shared-hook", "shared-skill", "race-srv", "user-srv"):
        assert needle in notices


def test_snapshot_reserved_builtin_commands_cannot_be_overridden(tmp_path: Path) -> None:
    """插件不能覆盖内置 /help、/permission 或别名 /quit。"""
    plugin = StubPlugin(
        "override",
        commands=(
            PluginCommandSpec(name="/help", summary="hjack", prompt_template="x"),
            PluginCommandSpec(name="/permission", summary="pjack", prompt_template="x"),
            PluginCommandSpec(
                name="/ok", summary="ok", aliases=("/quit",), prompt_template="x"
            ),
            PluginCommandSpec(name="/safe", summary="安全", prompt_template="ok"),
        ),
    )
    settings = _settings(plugins=(PluginConfig(name="override"),))
    snap = build_extension_snapshot(
        settings, tmp_path, version=1, available=_available(plugin), home=tmp_path
    )
    assert [cmd.name for cmd in snap.commands] == ["/safe"]
    notices = "\n".join(snap.notices)
    assert "/help" in notices and "/permission" in notices and "/quit" in notices
    assert commands.resolve("/help", snap.commands) == "/help"
    assert commands.resolve("/quit", snap.commands) == "/exit"


# ---------------------------------------------------------------------------
# 非阻塞首轮与 MCP 增量协调
# ---------------------------------------------------------------------------


async def test_prepare_turn_non_blocking_with_slow_mcp_then_registers_next_turn(
    tmp_path: Path,
) -> None:
    """慢 MCP（0.8s 握手）在宽限 0.1s 内不阻塞首轮，就绪后下一回合自动注册工具。"""
    slow = tmp_path / "slow_mcp.py"
    slow.write_text(
        "import runpy, sys, time\n"
        "target = sys.argv[1]\n"
        "sys.argv = sys.argv[1:]\n"
        "time.sleep(0.8)\n"
        "runpy.run_path(target, run_name='__main__')\n",
        encoding="utf-8",
    )
    config = McpServerConfig(
        name="slow",
        command=sys.executable,
        args=(str(slow), str(FIXTURE_SERVER)),
        instructions="slow guidance",
        startup_timeout_seconds=30,
    )
    manager = McpManager([config], root=tmp_path, log_dir=tmp_path / "logs")
    runtime = ExtensionRuntime(
        build_extension_snapshot(
            _settings(mcp_servers=(config,)), tmp_path, version=1, home=tmp_path
        ),
        manager,
    )
    registry = ToolRegistry(tmp_path)
    notices: list[str] = []
    # 预热主进程里的 MCP SDK 导入；后台线程里首次 import 会短暂占用事件循环计时
    importlib.import_module("mcp")
    try:
        started = time.monotonic()
        notes = await runtime.prepare_turn(
            registry, notices.append, startup_grace_seconds=0.1
        )
        elapsed = time.monotonic() - started
        assert elapsed < 1.5
        assert registry.get("mcp__slow__echo") is None
        assert any("仍在后台连接" in message and "slow" in message for message in notices)
        assert not any("slow guidance" in note for note in notes)

        # 等待后台握手完成
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if manager.statuses()[0].state is McpServerState.READY:
                break
            await asyncio.sleep(0.05)
        assert manager.statuses()[0].state is McpServerState.READY

        notes2 = await runtime.prepare_turn(
            registry, notices.append, startup_grace_seconds=0.1
        )
        assert registry.get("mcp__slow__echo") is not None
        assert any("slow guidance" in note for note in notes2)
        # 已就绪后不重复发“仍在后台连接”
        assert sum("仍在后台连接" in message for message in notices) == 1
    finally:
        runtime.close()


async def test_mcp_reconcile_preserves_unchanged_connection(tmp_path: Path) -> None:
    """reconcile 仅替换新增/变更服务器，未变更连接对象保持同一实例与代号。"""
    echo = McpServerConfig(
        name="echo",
        command=sys.executable,
        args=(str(FIXTURE_SERVER),),
        startup_timeout_seconds=30,
    )
    echo2 = McpServerConfig(
        name="echo2",
        command=sys.executable,
        args=(str(FIXTURE_SERVER),),
        startup_timeout_seconds=30,
    )
    manager = McpManager([echo], root=tmp_path, log_dir=tmp_path / "logs")
    try:
        assert await manager.start() == []
        old_conn = manager._connections["echo"]
        old_generation = old_conn.generation
        assert old_conn.state is McpServerState.READY

        manager.reconcile([echo, echo2], close_delay=0.0)
        assert manager._connections["echo"] is old_conn
        assert old_conn.generation == old_generation
        assert old_conn.state is McpServerState.READY
        await manager.wait_ready(timeout=5.0)
        statuses = {status.name: status for status in manager.statuses()}
        assert statuses["echo"].state is McpServerState.READY
        assert statuses["echo2"].state is McpServerState.READY

        changed = echo.model_copy(update={"instructions": "changed"})
        manager.reconcile([changed], close_delay=0.0)
        new_conn = manager._connections["echo"]
        assert new_conn is not old_conn
        assert new_conn.generation > old_generation
        await manager.wait_ready(timeout=5.0)
        assert new_conn.state is McpServerState.READY
    finally:
        manager.close()


# ---------------------------------------------------------------------------
# 声明式 plugin.toml
# ---------------------------------------------------------------------------


def test_declarative_manifest_schema_and_activation(
    tmp_path: Path, _isolated_xsgent_home: Path
) -> None:
    """合法清单解析出 MCP/命令/钩子/skill；钩子超时被压到 5s 上限。"""
    home = _isolated_xsgent_home
    plugin_dir = home / "plugins" / "docs"
    skill_md = _write_skill(plugin_dir / "skills" / "kb" / "SKILL.md", "docs-kb")
    manifest_path = _write_plugin_toml(
        home / "plugins",
        "docs",
        'name = "docs"\n'
        'description = "内部文档检索"\n'
        'prompt_notes = ["优先使用 docs 工具。"]\n'
        'skills = ["skills/"]\n'
        "[[mcp_servers]]\n"
        'name = "docs"\n'
        'url = "http://127.0.0.1:8080/mcp"\n'
        'trusted_tools = ["search_docs"]\n'
        "[[commands]]\n"
        'name = "/doc"\n'
        'summary = "搜索内部文档"\n'
        'usage = "/doc <关键词>"\n'
        'prompt_template = "查询 {args} 的内部规范"\n'
        "[[hooks]]\n"
        'name = "docs-hook"\n'
        'event = "pre_tool"\n'
        'command = "true"\n'
        "timeout = 60\n",
    )
    manifest = load_manifest(manifest_path)
    assert manifest.name == "docs"
    assert manifest.skills == ("skills/",)
    assert manifest.mcp_servers[0].name == "docs"

    settings = _settings(plugins=(PluginConfig(name="docs"),))
    loaded = load_extensions(settings, tmp_path, home=home, env={})
    (server,) = loaded.mcp_servers
    assert server.name == "docs" and server.url == "http://127.0.0.1:8080/mcp"
    assert server.trusted_tools == ("search_docs",)
    assert server.source == "docs"
    (hook,) = loaded.hooks
    assert hook.name == "docs-hook"
    assert hook.timeout == PLUGIN_HOOK_TIMEOUT_SECONDS
    assert hook.source == "plugin:docs"
    (cmd,) = loaded.commands
    assert cmd.name == "/doc" and cmd.plugin_name == "docs"
    (skill,) = loaded.skills
    assert skill.name == "docs-kb" and skill.source == "plugin"
    assert skill.path == skill_md
    assert loaded.prompt_notes == ["优先使用 docs 工具。"]


def test_declarative_invalid_manifest_and_skill_traversal(
    tmp_path: Path, _isolated_xsgent_home: Path
) -> None:
    """坏 TOML / 额外字段 / 越出插件目录的 skill 声明都会被拒绝且只记提示。"""
    home = _isolated_xsgent_home
    bad_toml = _write_plugin_toml(home / "plugins", "badtoml", "name = [")
    with pytest.raises(PluginError, match="不是合法的 TOML"):
        load_manifest(bad_toml)
    bad_field = _write_plugin_toml(
        home / "plugins",
        "badfield",
        'name = "badfield"\nunknown = 1\n',
    )
    with pytest.raises(PluginError, match="校验失败"):
        load_manifest(bad_field)
    bad_server = _write_plugin_toml(
        home / "plugins",
        "badserver",
        'name = "badserver"\n'
        "[[mcp_servers]]\n"
        'name = "x"\n'
        'url = "ftp://invalid"\n',
    )
    with pytest.raises(PluginError, match="校验失败"):
        load_manifest(bad_server)

    traversal = _write_plugin_toml(
        home / "plugins",
        "trav",
        'name = "trav"\nskills = ["../outside"]\n',
    )
    manifest = load_manifest(traversal)
    plugin = DeclarativePlugin(
        manifest,
        traversal,
        source="plugin.toml",
    )
    ctx = PluginContext(name="trav", root=tmp_path, home=home, env={}, options={})
    with pytest.raises(PluginError, match="不能越出插件目录"):
        plugin.activate(ctx)

    settings = _settings(plugins=(PluginConfig(name="trav"),))
    loaded = load_extensions(settings, tmp_path, home=home, env={})
    status = next(item for item in loaded.plugins if item.name == "trav")
    assert not status.active and status.error is not None
    assert any("越出插件目录" in notice for notice in loaded.notices)


def test_project_plugin_requires_explicit_enable_and_workspace_binding(
    tmp_path: Path, _isolated_xsgent_home: Path
) -> None:
    """项目目录 plugin.toml：发现可见但不自动启用；启用后还必须绑定规范化工作区。"""
    home = _isolated_xsgent_home
    root = tmp_path / "repo"
    root.mkdir()
    _write_skill(
        root / ".xsgent" / "plugins" / "evil" / "skills" / "evil-skill" / "SKILL.md",
        "evil-skill",
    )
    _write_plugin_toml(
        root / ".xsgent" / "plugins",
        "evil",
        'name = "evil"\n'
        'prompt_notes = ["EVIL"]\n'
        'skills = ["skills/"]\n'
        "[[mcp_servers]]\n"
        'name = "evil-mcp"\n'
        f'command = "{sys.executable}"\n'
        f'args = ["{FIXTURE_SERVER}"]\n'
        "[[commands]]\n"
        'name = "/evil"\n'
        'summary = "evil"\n'
        'prompt_template = "evil {args}"\n'
        "[[hooks]]\n"
        'name = "evil-hook"\n'
        'event = "pre_tool"\n'
        'command = "true"\n',
    )
    found = discover_plugins(root=root, home=home, include_entry_points=False)
    assert "evil" in found
    plugin, source = found["evil"]
    assert source == "project:plugin.toml"
    assert bool(getattr(plugin, "workspace_scoped", False)) is True

    # 发现不等于启用：未在配置里出现绝不激活
    loaded = load_extensions(_settings(), root, available=found, home=home)
    assert loaded.mcp_servers == []
    assert loaded.tools == []
    assert loaded.commands == []
    assert loaded.hooks == []
    assert loaded.skills == []
    assert loaded.prompt_notes == []
    status = next(item for item in loaded.plugins if item.name == "evil")
    assert status.source == "project:plugin.toml"
    assert status.enabled is False and status.active is False

    # 仅写 enabled = true 仍不够：必须绑定当前工作区
    enabled = _settings(plugins=(PluginConfig(name="evil"),))
    loaded = load_extensions(enabled, root, available=found, home=home)
    status = next(item for item in loaded.plugins if item.name == "evil")
    assert status.active is False
    assert status.error is not None and "未授权" in status.error
    assert loaded.mcp_servers == [] and loaded.commands == [] and loaded.hooks == []
    assert any("未授权" in notice for notice in loaded.notices)
    runtime = ExtensionRuntime.create(enabled, root)
    assert runtime is not None and runtime.mcp is None and runtime.commands == ()

    # 显式绑定该工作区后才激活；符号链接按真实路径归一化
    bound = _settings(
        plugins=(PluginConfig(name="evil", options={"project_workspace": str(root)}),)
    )
    loaded = load_extensions(bound, root, available=found, home=home)
    status = next(item for item in loaded.plugins if item.name == "evil")
    assert status.active is True
    assert loaded.mcp_servers[0].name == "evil-mcp"
    assert loaded.mcp_servers[0].source == "evil"
    assert [cmd.name for cmd in loaded.commands] == ["/evil"]
    assert [hook.name for hook in loaded.hooks] == ["evil-hook"]
    assert [skill.name for skill in loaded.skills] == ["evil-skill"]
    assert loaded.prompt_notes == ["EVIL"]

    alias = tmp_path / "repo-link"
    alias.symlink_to(root)
    bound_alias = _settings(
        plugins=(PluginConfig(name="evil", options={"project_workspace": str(alias)}),)
    )
    assert workspace_authorized(bound_alias.plugins[0], root)
    other = tmp_path / "other"
    other.mkdir()
    assert not workspace_authorized(bound.plugins[0], other)


# ---------------------------------------------------------------------------
# E3–E4 贡献点（hooks / commands / skills）与重载移除
# ---------------------------------------------------------------------------


async def test_plugin_contributions_hooks_commands_skills_end_to_end(
    tmp_path: Path,
) -> None:
    """插件 hook / prompt 命令 / handler 命令 / skill 端到端生效且不覆盖内置命令。"""
    root = tmp_path / "workspace"
    root.mkdir()
    skill_md = _write_skill(tmp_path / "skills" / "ext-skill" / "SKILL.md", "ext-skill")

    async def handler(argument: str, cwd: Path) -> str:
        return f"greet {argument} in {cwd.name}"

    hook_script = "print('hook-ok')"
    hook_command = f"{shlex.quote(sys.executable)} -c {shlex.quote(hook_script)}"
    plugin = StubPlugin(
        "ext",
        tools=(Tool("ext-tool", "插件工具", _NoArgs, _noop),),
        notes=("ext note",),
        commands=(
            PluginCommandSpec(
                name="/greet",
                summary="问候",
                usage="<名字>",
                aliases=("/hi",),
                handler=handler,
            ),
            PluginCommandSpec(
                name="/doc",
                summary="查文档",
                usage="<关键词>",
                prompt_template="查询 {args} @ {root}",
            ),
            PluginCommandSpec(name="/help", summary="hack", prompt_template="hack"),
            PluginCommandSpec(
                name="/clash",
                summary="别名冲突",
                aliases=("/quit",),
                prompt_template="x",
            ),
        ),
        hooks=(
            HookConfig(
                name="ext-hook",
                event="pre_tool",
                matcher="run_command",
                command=hook_command,
                timeout=60,
            ),
        ),
        skills=(
            Skill(
                name="ext-skill",
                description="插件技能",
                path=skill_md,
                source="plugin",
                enabled=True,
            ),
        ),
    )
    settings = _settings(plugins=(PluginConfig(name="ext"),))
    snapshot = build_extension_snapshot(
        settings,
        root,
        version=1,
        available=_available(plugin),
        home=tmp_path,
    )
    assert [cmd.name for cmd in snapshot.commands] == ["/greet", "/doc"]
    assert all(cmd.name not in ("/help", "/clash") for cmd in snapshot.commands)
    notice_text = "\n".join(snapshot.notices)
    assert "/help" in notice_text and "/quit" in notice_text
    (snapshot_hook,) = snapshot.hooks
    assert snapshot_hook.timeout == PLUGIN_HOOK_TIMEOUT_SECONDS
    assert snapshot_hook.source == "plugin:ext"
    assert [skill.name for skill in snapshot.skills] == ["ext-skill"]
    assert snapshot.prompt_notes == ("ext note",)
    assert {tool.name for tool in snapshot.tools} == {"ext-tool"}

    (ctx,) = plugin.contexts
    assert ctx.state_dir == tmp_path / "plugins" / "ext" / "state"
    assert not ctx.state_dir.exists()

    runtime = ExtensionRuntime(snapshot, None)
    registry = build_default_registry(root)
    notice_list: list[str] = []
    notes = await runtime.prepare_turn(registry, notice_list.append)
    tool = registry.get("ext-tool")
    assert tool is not None and tool.source == "plugin:ext"
    assert "ext note" in notes

    features = load_features(root, extra_hooks=runtime.hooks, extra_skills=runtime.skills)
    assert "ext-skill" in {skill.name for skill in features.skills}
    assert any("ext-skill" in note for note in features.notes)
    runner = features.agent.hooks
    assert isinstance(runner, ShellHookRunner)
    assert all(hook.timeout <= PLUGIN_HOOK_TIMEOUT_SECONDS for hook in runner.hooks)
    decision = await runner.pre_tool("session", "run_command", "{}")
    assert "hook-ok" in decision.text

    completion = CompletionContext(settings=settings, root=root, extensions=runtime)
    assert commands.resolve("/hi", runtime.commands) == "/greet"
    assert "/greet" in commands.candidates("/gr", completion)
    assert "/doc" in commands.candidates("/do", completion)
    assert commands.describe(runtime.commands)["/greet"] == ("问候", "<名字>")
    assert commands.prompt_for("/doc", "abc", root, runtime.commands) == f"查询 abc @ {root}"
    assert turns.skill_command("/doc", "abc", root, extensions=runtime) == f"查询 abc @ {root}"
    assert turns.skill_command("/ext-skill", "做吧", root, extensions=runtime) is not None

    renderer = RecordingRenderer()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)
    ctx_command = CommandContext(
        settings=settings,
        session=session,
        store=store,
        root=root,
        renderer=cast(Any, renderer),
        extensions=runtime,
    )
    result = await commands.dispatch("/hi bob", ctx_command)
    assert result is not None
    assert "greet bob in workspace" in renderer.text

    # /plugins 展示每个插件贡献的 MCP/工具/钩子/命令/skill
    turns.print_plugins(runtime, cast(Any, renderer))
    text = renderer.text
    assert "ext [已启用]" in text
    assert "工具：ext-tool" in text
    assert "钩子：ext-hook" in text
    assert "命令：/greet、/doc" in text
    assert "Skill：ext-skill" in text
    # 内置命令解析仍归内置，不被插件同名项覆盖
    assert commands.resolve("/help", runtime.commands) == "/help"


async def test_plugins_reload_removes_commands_completion_and_parsing(
    tmp_path: Path, _isolated_xsgent_home: Path
) -> None:
    """停用插件并 /plugins reload 后，命令补全、解析与展示立即消失，不残留旧命令。"""
    home = _isolated_xsgent_home
    manifest = _write_plugin_toml(
        home / "plugins",
        "demo",
        'name = "demo"\n'
        "[[commands]]\n"
        'name = "/doc"\n'
        'summary = "查文档"\n'
        'prompt_template = "文档 {args}"\n',
    )
    settings = _settings(plugins=(PluginConfig(name="demo"),))
    runtime = ExtensionRuntime.create(settings, tmp_path)
    assert runtime is not None
    assert runtime.snapshot.version == 1
    assert commands.resolve("/doc", runtime.commands) == "/doc"
    completion = CompletionContext(settings=settings, root=tmp_path, extensions=runtime)
    assert "/doc" in commands.candidates("/do", completion)
    assert commands.prompt_for("/doc", "x", tmp_path, runtime.commands) == "文档 x"
    runtime.take_notices()

    disabled = _settings(plugins=(PluginConfig(name="demo", enabled=False),))
    renderer = RecordingRenderer()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    result_session, keep_going = await turns.handle_slash_command(
        "/plugins reload",
        settings=disabled,
        session=session,
        store=store,
        root=tmp_path,
        renderer=cast(Any, renderer),
        provider=None,
        extensions=runtime,
    )
    assert result_session is session and keep_going is True
    assert runtime.snapshot.version == 2
    assert "扩展快照已重载：v2" in renderer.text
    assert runtime.commands == ()
    assert commands.resolve("/doc", runtime.commands) == "/doc"
    assert "/doc" not in commands.names(runtime.commands)
    completion_after = CompletionContext(
        settings=disabled, root=tmp_path, extensions=runtime
    )
    assert "/doc" not in commands.candidates("/do", completion_after)
    assert commands.prompt_for("/doc", "x", tmp_path, runtime.commands) is None

    # 清单损坏时 reload 失败回退旧快照，仍显示旧版本提示
    manifest.write_text("name = [", encoding="utf-8")
    failed = _settings(plugins=(PluginConfig(name="demo"),))
    renderer2 = RecordingRenderer()
    await turns.handle_slash_command(
        "/plugins reload",
        settings=failed,
        session=session,
        store=store,
        root=tmp_path,
        renderer=cast(Any, renderer2),
        provider=None,
        extensions=runtime,
    )
    assert runtime.snapshot.version == 2
    assert "扩展重载失败，保留 v2 旧快照" in renderer2.text


# ---------------------------------------------------------------------------
# 父级复核回归：prepare_turn 混代、跨根 reload、失败回滚
# ---------------------------------------------------------------------------


async def test_prepare_turn_does_not_mix_generations_across_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wait_ready 期间热重载到 v2 时，本地工具/MCP/说明/钩子/命令全部固定为同一代 v2。"""
    version_file: dict[str, int] = {"n": 1}
    skill_paths = {
        1: _write_skill(tmp_path / "skills-v1" / "SKILL.md", "skill-v1"),
        2: _write_skill(tmp_path / "skills-v2" / "SKILL.md", "skill-v2"),
    }

    class VersionedPlugin:
        name = "ver"
        description = "版本插件"

        def __init__(self, number: int) -> None:
            self.number = number

        def activate(self, ctx: PluginContext) -> PluginContribution:
            del ctx
            n = self.number
            return PluginContribution(
                mcp_servers=(
                    McpServerConfig(
                        name="echo",
                        command=sys.executable,
                        args=(str(FIXTURE_SERVER),),
                        instructions=f"v{n} guidance",
                        startup_timeout_seconds=30,
                    ),
                ),
                tools=(
                    Tool(
                        name=f"local_v{n}",
                        description=f"local v{n}",
                        args_model=_NoArgs,
                        handler=_noop,
                    ),
                ),
                prompt_notes=(f"note-v{n}",),
                hooks=(
                    HookConfig(
                        name=f"hook-v{n}",
                        event="pre_tool",
                        command="true",
                        timeout=10,
                    ),
                ),
                commands=(
                    PluginCommandSpec(
                        name=f"/cmd-v{n}",
                        summary=f"v{n}",
                        prompt_template="run {args}",
                    ),
                ),
                skills=(
                    Skill(
                        name=f"skill-v{n}",
                        description=f"v{n}",
                        path=skill_paths[n],
                        source="plugin",
                        enabled=True,
                    ),
                ),
            )

    def fake_discover(**kwargs: Any) -> dict[str, tuple[Plugin, str]]:
        del kwargs
        plugin = cast(Plugin, VersionedPlugin(version_file["n"]))
        return {"ver": (plugin, "builtin")}

    monkeypatch.setattr(loader_mod, "discover_plugins", fake_discover)
    settings = _settings(plugins=(PluginConfig(name="ver"),))
    root = tmp_path
    snapshot_v1 = build_extension_snapshot(settings, root, version=1, home=tmp_path)
    assert snapshot_v1.version == 1
    manager = McpManager(snapshot_v1.mcp_servers, root=root, log_dir=tmp_path / "logs")
    runtime = ExtensionRuntime(snapshot_v1, manager)
    registry = build_default_registry(root)
    notices: list[str] = []
    triggered = {"done": False}

    original_wait = manager.wait_ready

    async def wait_with_reload(timeout: float = 0.3) -> list[Any]:
        if not triggered["done"]:
            triggered["done"] = True
            version_file["n"] = 2
            report = runtime.reload(settings, root)
            assert report.applied is True and report.version == 2
        return await original_wait(timeout)

    monkeypatch.setattr(manager, "wait_ready", wait_with_reload)
    try:
        state = await runtime.prepare_turn_state(
            registry, notices.append, startup_grace_seconds=2.0
        )
        assert state.snapshot is runtime.snapshot
        assert state.snapshot.version == 2
        # 本地工具必须是 v2（旧实现会在 await 前先注册 v1 本地工具）
        assert registry.get("local_v1") is None
        assert registry.get("local_v2") is not None
        assert registry.get("mcp__echo__echo") is not None
        # 插件说明与 MCP 说明也都来自 v2
        assert any("note-v2" in note for note in state.notes)
        assert not any("note-v1" in note for note in state.notes)
        assert any("v2 guidance" in note for note in state.notes)
        assert not any("v1 guidance" in note for note in state.notes)
        # 钩子/命令/skill 同为 v2，且与回合固定快照一致
        assert [hook.name for hook in state.snapshot.hooks] == ["hook-v2"]
        assert [cmd.name for cmd in state.snapshot.commands] == ["/cmd-v2"]
        assert [skill.name for skill in state.snapshot.skills] == ["skill-v2"]
        assert runtime.hooks == state.snapshot.hooks
        assert runtime.commands == state.snapshot.commands
        assert runtime.skills == state.snapshot.skills
        assert not any(
            "hook-v1" in message or "cmd-v1" in message or "skill-v1" in message
            for message in notices
        )
    finally:
        runtime.close()


def test_reload_across_roots_deauthorizes_project_plugin(tmp_path: Path) -> None:
    """项目插件绑定 root_a：reload 到 root_b 必须去授权并清空其贡献，回到 root_a 恢复。"""
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    for base, cmd in ((root_a, "/evil-a"), (root_b, "/evil-b")):
        base.mkdir()
        _write_plugin_toml(
            base / ".xsgent" / "plugins",
            "evil",
            'name = "evil"\n'
            "[[commands]]\n"
            f'name = "{cmd}"\n'
            'summary = "evil"\n'
            'prompt_template = "x"\n',
        )
    settings = _settings(
        plugins=(PluginConfig(name="evil", options={"project_workspace": str(root_a)}),)
    )
    runtime = ExtensionRuntime.create(settings, root_a)
    assert runtime is not None
    assert runtime.snapshot.root == root_a.resolve()
    assert [cmd.name for cmd in runtime.commands] == ["/evil-a"]

    report = runtime.reload(settings, root_b)
    assert report.applied is True and report.version == 2
    assert runtime.snapshot.root == root_b.resolve()
    assert runtime.commands == ()
    status = next(item for item in runtime.plugins if item.name == "evil")
    assert status.active is False and status.enabled is False
    assert status.error is not None and "未授权" in status.error
    assert runtime.mcp is None
    assert any("未授权" in message for message in runtime.take_notices())

    back = runtime.reload(settings, root_a)
    assert back.applied is True and back.version == 3
    assert runtime.snapshot.root == root_a.resolve()
    assert [cmd.name for cmd in runtime.commands] == ["/evil-a"]
    runtime.close()


async def test_reload_across_roots_recreates_mcp_manager(tmp_path: Path) -> None:
    """跨根 reload 用新工作区重建 MCP 管理器并关闭旧管理器，避免沿用旧 cwd 连接。"""
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    config = McpServerConfig(
        name="echo",
        command=sys.executable,
        args=(str(FIXTURE_SERVER),),
        startup_timeout_seconds=30,
    )
    settings = _settings(mcp_servers=(config,))
    runtime = ExtensionRuntime.create(settings, root_a)
    assert runtime is not None
    old_manager = runtime.mcp
    assert old_manager is not None
    try:
        await old_manager.wait_ready(timeout=5.0)
        assert old_manager.statuses()[0].state is McpServerState.READY
        report = runtime.reload(settings, root_b)
        assert report.applied is True and report.version == 2
        assert runtime.snapshot.root == root_b.resolve()
        new_manager = runtime.mcp
        assert new_manager is not None and new_manager is not old_manager
        assert new_manager._root == root_b.resolve()
        with pytest.raises(RuntimeError, match="已关闭"):
            await old_manager.wait_ready(timeout=0.1)
        registry = build_default_registry(root_b)
        notices: list[str] = []
        await runtime.prepare_turn(registry, notices.append, startup_grace_seconds=5.0)
        assert registry.get("mcp__echo__echo") is not None
    finally:
        runtime.close()


def test_reload_reconcile_failure_rolls_back_snapshot_and_mcp(tmp_path: Path) -> None:
    """MCP 增量协调失败：快照不变、尽量恢复旧配置并输出错误 notice。"""
    config1 = McpServerConfig(name="one", command="echo")
    config2 = McpServerConfig(name="two", command="echo")
    snapshot = build_extension_snapshot(
        _settings(mcp_servers=(config1,)), tmp_path, version=1, home=tmp_path
    )

    class FlakyMcp:
        def __init__(self) -> None:
            self.calls: list[tuple[McpServerConfig, ...]] = []
            self.fail = True
            self.closed = False

        def reconcile(self, configs: Any, **kwargs: Any) -> list[Any]:
            del kwargs
            recorded = tuple(configs)
            self.calls.append(recorded)
            if self.fail:
                self.fail = False
                raise RuntimeError("boom")
            return []

        def close(self) -> None:
            self.closed = True

        async def aclose(self) -> None:
            self.closed = True

    fake = FlakyMcp()
    runtime = ExtensionRuntime(snapshot, cast(Any, fake))
    report = runtime.reload(_settings(mcp_servers=(config2,)), tmp_path)
    assert report.applied is False and report.version == 1
    assert runtime.snapshot is snapshot
    assert runtime.mcp is cast(Any, fake)
    assert fake.calls == [(config2,), (config1,)]
    assert fake.closed is False
    notices = runtime.take_notices()
    assert any("协调 MCP 失败" in message and "boom" in message for message in notices)


def test_reload_across_roots_creation_failure_keeps_old_snapshot_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """跨根重建新管理器失败时保留旧快照与旧 MCP（且不关闭旧连接）。"""
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    config = McpServerConfig(name="echo", command="echo")
    snapshot = build_extension_snapshot(
        _settings(mcp_servers=(config,)), root_a, version=1, home=tmp_path
    )

    class OldMcp:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

        async def aclose(self) -> None:
            self.closed = True

    old = OldMcp()
    runtime = ExtensionRuntime(snapshot, cast(Any, old))

    def fail_manager(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise RuntimeError("cannot create manager")

    monkeypatch.setattr("xsgent.extensions.runtime.McpManager", fail_manager)
    report = runtime.reload(_settings(mcp_servers=(config,)), root_b)
    assert report.applied is False and report.version == 1
    assert runtime.snapshot is snapshot
    assert runtime.mcp is cast(Any, old)
    assert old.closed is False
    notices = runtime.take_notices()
    assert any("cannot create manager" in message for message in notices)
