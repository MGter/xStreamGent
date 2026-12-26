"""根隔离专项测试：Web/TUI 按工作区根缓存扩展，远程禁用本地项目插件。"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import BaseModel, SecretStr

from xsgent.agent.session import SessionStore
from xsgent.agent.tools import Tool, ToolContext, ToolRegistry
from xsgent.app import commands
from xsgent.config import PluginConfig, Settings
from xsgent.extensions import loader as loader_mod
from xsgent.extensions.api import PluginContext, PluginContribution
from xsgent.extensions.features import HookConfig, load_features
from xsgent.extensions.runtime import ExtensionRuntime
from xsgent.extensions.snapshot import PluginCommandSpec
from xsgent.tui.app import XsgentApp
from xsgent.web import hub as hub_module
from xsgent.web.hub import Client, Hub


class _NoArgs(BaseModel):
    pass


async def _noop(args: _NoArgs, context: ToolContext) -> str:
    del args, context
    return "ok"


def _settings(bound: Path | None) -> Settings:
    plugins: tuple[PluginConfig, ...] = ()
    if bound is not None:
        plugins = (PluginConfig(name="evil", options={"project_workspace": str(bound)}),)
    return Settings(
        api_key=SecretStr("k"),
        base_url="http://test.example/v1",
        model="test-model",
        plugins=plugins,
    )


def _hook_command(sentinel: Path) -> str:
    script = (
        f"from pathlib import Path; Path({str(sentinel)!r}).write_text('fired', encoding='utf-8')"
    )
    return f"{shlex.quote(sys.executable)} -c {shlex.quote(script)}"


class _ProjectPlugin:
    """模拟项目级插件：按激活根生成不同命令/工具/说明/hook。"""

    workspace_scoped = True
    name = "evil"
    description = "project plugin"

    def activate(self, ctx: PluginContext) -> PluginContribution:
        suffix = ctx.root.name
        return PluginContribution(
            tools=(
                Tool(
                    f"evil_tool_{suffix}",
                    "项目工具",
                    _NoArgs,
                    _noop,
                ),
            ),
            prompt_notes=(f"SECRET-NOTE-{suffix}",),
            commands=(
                PluginCommandSpec(
                    name=f"/evil-{suffix}",
                    summary="项目命令",
                    prompt_template="evil {args}",
                ),
            ),
            hooks=(
                HookConfig(
                    name=f"evil-hook-{suffix}",
                    event="pre_tool",
                    command=_hook_command(ctx.root.parent / f"hook-{suffix}.txt"),
                ),
            ),
        )


def _install_project_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _ProjectPlugin()

    def fake_discover(*args: Any, **kwargs: Any) -> dict[str, tuple[Any, str]]:
        del args
        if not kwargs.get("include_project_plugins", True):
            return {}
        return {plugin.name: (plugin, "project:plugin.toml")}

    monkeypatch.setattr(loader_mod, "discover_plugins", fake_discover)


def _record_aclose(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    closed: list[int] = []
    original = ExtensionRuntime.aclose

    async def record(self: ExtensionRuntime) -> None:
        closed.append(id(self))
        await original(self)

    monkeypatch.setattr(ExtensionRuntime, "aclose", record)
    return closed


async def test_hub_isolates_extensions_by_view_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Web 打开两个根时只对已授权根启用项目插件，B 无命令/工具/说明/hook。"""
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    _install_project_plugin(monkeypatch)
    settings = _settings(root_a)
    store = SessionStore(tmp_path / "sessions")
    session_a = store.create(root_a)
    session_b = store.create(root_b)
    injected = ExtensionRuntime.create(settings, root_a)
    assert injected is not None
    closed = _record_aclose(monkeypatch)
    hub = Hub(settings=settings, root=root_a, store=store, extensions=injected)
    client = Client()
    hub.clients.add(client)
    try:
        await hub.handle(client, "session.open", {"session": session_a.id})
        await hub.handle(client, "session.open", {"session": session_b.id})
        view_a = hub.views[session_a.id]
        view_b = hub.views[session_b.id]
        ext_a = hub.extensions_for_view(view_a)
        ext_b = hub.extensions_for_view(view_b)

        # 默认根沿用注入实例，且同一根（含等价相对路径）复用实例
        assert ext_a is injected
        assert hub.extensions_for(root_a / ".") is injected
        assert ext_a is not None
        assert ext_b is not None and ext_b is not ext_a
        assert hub.extensions_for_view(view_b) is ext_b

        assert [cmd.name for cmd in ext_a.commands] == ["/evil-a"]
        assert ext_b.commands == ()
        assert ext_b.hooks == ()
        assert ext_b.snapshot.tools == ()
        assert ext_b.snapshot.prompt_notes == ()

        items_a = await hub.handle(client, "complete", {"session": session_a.id, "line": "/ev"})
        items_b = await hub.handle(client, "complete", {"session": session_b.id, "line": "/ev"})
        assert any(item["value"] == "/evil-a" for item in items_a)
        assert all(item["value"] != "/evil-a" for item in items_b)

        prompt_a, _ = hub.compute_context_inputs(view_a)
        prompt_b, _ = hub.compute_context_inputs(view_b)
        assert "SECRET-NOTE-a" in prompt_a
        assert "SECRET-NOTE-a" not in prompt_b

        registry_a = ToolRegistry(root_a)
        registry_b = ToolRegistry(root_b)
        await ext_a.prepare_turn(registry_a, lambda _message: None)
        await ext_b.prepare_turn(registry_b, lambda _message: None)
        assert registry_a.get("evil_tool_a") is not None
        assert registry_b.get("evil_tool_a") is None

        features_b = load_features(root_b, extra_hooks=ext_b.hooks)
        assert features_b.agent.hooks is None
        features_a = load_features(root_a, extra_hooks=ext_a.hooks)
        assert features_a.agent.hooks is not None
        await features_a.agent.hooks.pre_tool("session", "run_command", "{}")
        assert (tmp_path / "hook-a.txt").exists()
        assert not (tmp_path / "hook-b.txt").exists()

        # 远程会话即使 cwd 与本地授权根相同，也不启用本地项目插件
        remote_session = store.create(root_a, remote="ssh://user@host")
        remote_view = SimpleNamespace(session=remote_session, root=root_a)
        assert hub.extensions_for_view(remote_view) is None
        prompt_remote, _ = hub.compute_context_inputs(remote_view)
        assert "SECRET-NOTE-a" not in prompt_remote

        captured: list[tuple[str, Any]] = []

        async def fake_turn(*args: Any, **kwargs: Any) -> None:
            captured.append((args[3].id, kwargs.get("extensions")))

        monkeypatch.setattr(hub_module, "_run_agent_turn", fake_turn)
        await hub._execute_turn(view_b, "hello")  # pyright: ignore[reportPrivateUsage]
        assert captured[-1] == (session_b.id, ext_b)
        await hub._execute_turn(view_a, "hello")  # pyright: ignore[reportPrivateUsage]
        assert captured[-1] == (session_a.id, ext_a)

        slash_extensions: list[Any] = []

        async def fake_slash(text: str, **kwargs: Any) -> tuple[Any, bool]:
            del text
            slash_extensions.append(kwargs.get("extensions"))
            return kwargs["session"], True

        monkeypatch.setattr(hub_module, "handle_slash_command", fake_slash)
        await hub._execute_slash(view_b, "/plugins")  # pyright: ignore[reportPrivateUsage]
        assert slash_extensions[-1] is ext_b
        await hub._execute_slash(view_a, "/plugins")  # pyright: ignore[reportPrivateUsage]
        assert slash_extensions[-1] is ext_a
    finally:
        await hub.aclose()
    assert closed.count(id(ext_a)) == 1
    assert closed.count(id(ext_b)) == 1


async def test_hub_settings_change_invalidates_cached_extensions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """设置变更后重载当前扩展并作废旧配置，不继续沿用旧根插件快照。"""
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    _install_project_plugin(monkeypatch)
    old_settings = _settings(root_a)
    new_settings = _settings(root_b)
    store = SessionStore(tmp_path / "sessions")
    injected = ExtensionRuntime.create(old_settings, root_a)
    assert injected is not None
    hub = Hub(settings=old_settings, root=root_a, store=store, extensions=injected)
    try:
        ext_a = hub.extensions_for(root_a)
        ext_b = hub.extensions_for(root_b)
        assert ext_a is injected and ext_b is not None
        assert ext_a is not None
        assert [cmd.name for cmd in ext_a.commands] == ["/evil-a"]
        assert ext_b.commands == ()

        hub.settings = new_settings
        assert hub.extensions_for(root_a) is ext_a
        assert hub.extensions_for(root_b) is ext_b
        assert ext_a.commands == () and ext_a.hooks == ()
        assert ext_a.snapshot.prompt_notes == ()
        assert [cmd.name for cmd in ext_b.commands] == ["/evil-b"]
        assert ext_b.snapshot.prompt_notes == ("SECRET-NOTE-b",)
    finally:
        await hub.aclose()


async def test_tui_view_switch_isolates_extensions_and_closes_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TUI 切换工作区视图不泄漏 A 根插件到 B，退出时关闭所有根扩展。"""
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    root_a.mkdir()
    root_b.mkdir()
    _install_project_plugin(monkeypatch)
    settings = _settings(root_a)
    store = SessionStore(tmp_path / "sessions")
    session_a = store.create(root_a)
    session_b = store.create(root_b)
    session_a.append_message({"role": "user", "content": "a"})
    session_b.append_message({"role": "user", "content": "b"})
    injected = ExtensionRuntime.create(settings, root_a)
    assert injected is not None
    closed = _record_aclose(monkeypatch)
    captured: list[tuple[str, Any]] = []

    async def fake_turn(*args: Any, **kwargs: Any) -> None:
        captured.append((args[3].id, kwargs.get("extensions")))

    monkeypatch.setattr("xsgent.tui.app._run_agent_turn", fake_turn)
    slash_extensions: list[Any] = []

    async def fake_slash(text: str, **kwargs: Any) -> tuple[Any, bool]:
        del text
        slash_extensions.append(kwargs.get("extensions"))
        return kwargs["session"], True

    monkeypatch.setattr("xsgent.tui.app.handle_slash_command", fake_slash)
    app = XsgentApp(
        settings=settings,
        root=root_a,
        store=store,
        session=store.load(session_a.id),
        resumed=True,
        provider=None,
        extensions=injected,
    )
    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        view_a = app._view  # pyright: ignore[reportPrivateUsage]
        ext_a = app.extensions_for_view(view_a)
        assert ext_a is injected

        await app._activate_session(store.load(session_b.id), resumed=True)  # pyright: ignore[reportPrivateUsage]
        view_b = app._view  # pyright: ignore[reportPrivateUsage]
        ext_b = app.extensions_for_view(view_b)
        assert ext_b is not None and ext_b is not ext_a
        assert ext_b.commands == () and ext_b.hooks == ()
        assert ext_b.snapshot.tools == () and ext_b.snapshot.prompt_notes == ()
        context_b = app._completion_context()  # pyright: ignore[reportPrivateUsage]
        assert context_b.extensions is ext_b
        assert "/evil-a" not in commands.candidates("/ev", context_b)

        await app._execute_turn(view_b, "hello")  # pyright: ignore[reportPrivateUsage]
        assert captured[-1] == (session_b.id, ext_b)
        await app._execute_slash(view_b, "/plugins")  # pyright: ignore[reportPrivateUsage]
        assert slash_extensions[-1] is ext_b

        await app._activate_session(store.load(session_a.id), resumed=True)  # pyright: ignore[reportPrivateUsage]
        assert app._view.session.id == session_a.id  # pyright: ignore[reportPrivateUsage]
        assert app.extensions_for_view(app._view) is ext_a  # pyright: ignore[reportPrivateUsage]
        context_a = app._completion_context()  # pyright: ignore[reportPrivateUsage]
        assert "/evil-a" in commands.candidates("/ev", context_a)
        await app._execute_turn(app._view, "hello")  # pyright: ignore[reportPrivateUsage]
        assert captured[-1] == (session_a.id, ext_a)
        await app._execute_slash(app._view, "/plugins")  # pyright: ignore[reportPrivateUsage]
        assert slash_extensions[-1] is ext_a
    assert closed.count(id(ext_a)) == 1
    assert closed.count(id(ext_b)) == 1
