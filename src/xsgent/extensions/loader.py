"""插件发现与激活：内置 + entry points + plugin.toml → 按配置激活 → 合并贡献。"""

from __future__ import annotations

import os  # 环境变量
from collections.abc import Callable, Iterable, Mapping  # 类型标注
from dataclasses import dataclass, field
from importlib.metadata import entry_points  # 第三方插件发现
from pathlib import Path  # 工作区

from xsgent.agent.tools import Tool
from xsgent.config import McpServerConfig, Settings, xsgent_home
from xsgent.extensions.api import Plugin
from xsgent.extensions.features import HookConfig, Skill
from xsgent.extensions.snapshot import (
    ExtensionSnapshot,
    PluginCommandSpec,
    PluginStatus,
    build_extension_snapshot,
)

# 第三方包在 pyproject 里声明：[project.entry-points."xsgent.plugins"] name = "pkg.mod:obj"
ENTRY_POINT_GROUP = "xsgent.plugins"

__all__ = [
    "ENTRY_POINT_GROUP",
    "LoadedExtensions",
    "PluginStatus",
    "discover_plugins",
    "load_extensions",
]


@dataclass
class LoadedExtensions:
    """兼容旧接口的合并结果；内部由不可变 ExtensionSnapshot 派生。"""

    mcp_servers: list[McpServerConfig] = field(default_factory=list)
    tools: list[Tool] = field(default_factory=list)  # 插件贡献的本地工具（source=plugin:<名字>）
    prompt_notes: list[str] = field(default_factory=list)
    plugins: list[PluginStatus] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)
    hooks: list[HookConfig] = field(default_factory=list)
    commands: list[PluginCommandSpec] = field(default_factory=list)
    skills: list[Skill] = field(default_factory=list)
    root: Path | None = None
    snapshot: ExtensionSnapshot | None = None
    remote: bool = False


def _entry_point_plugins(notices: list[str]) -> list[tuple[Plugin, str]]:
    """加载 entry point 插件；单个加载失败只记提示。"""
    found: list[tuple[Plugin, str]] = []
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        dist = ep.dist.name if ep.dist is not None else ep.value
        try:
            obj = ep.load()
            plugin = obj() if isinstance(obj, type) else obj
        except Exception as exc:
            notices.append(f"插件 {ep.name}（{dist}）加载失败：{type(exc).__name__}：{exc}")
            continue
        if not isinstance(plugin, Plugin):
            notices.append(f"插件 {ep.name}（{dist}）没有实现 Plugin 协议，已忽略")
            continue
        found.append((plugin, f"entry-point:{dist}"))
    return found


def discover_plugins(
    *,
    builtin: Callable[[], Iterable[Plugin]] | None = None,
    include_entry_points: bool = True,
    include_project_plugins: bool = True,
    notices: list[str] | None = None,
    root: Path | None = None,
    home: Path | None = None,
) -> dict[str, tuple[Plugin, str]]:
    """发现所有可用插件：名字 → (插件, 来源)。

    优先级：内置 > entry point > 全局 plugin.toml > 项目 plugin.toml。
    发现不等于启用：项目清单仍需显式配置并绑定规范化工作区。
    """
    if builtin is None:
        from xsgent.extensions.builtin import builtin_plugins

        builtin = builtin_plugins
    sink = notices if notices is not None else []
    available: dict[str, tuple[Plugin, str]] = {}
    for plugin in builtin():
        available[plugin.name] = (plugin, "builtin")
    if include_entry_points:
        for plugin, source in _entry_point_plugins(sink):
            if plugin.name in available:
                sink.append(
                    f"插件 {plugin.name}（{source}）与{available[plugin.name][1]}插件重名，已忽略"
                )
                continue
            available[plugin.name] = (plugin, source)
    from xsgent.extensions.declarative import discover_declarative_plugins

    scan_root = Path.cwd() if root is None else root
    scan_home = xsgent_home() if home is None else home
    for plugin, source in discover_declarative_plugins(
        notices=sink,
        root=scan_root if include_project_plugins else None,
        home=scan_home,
    ):
        if plugin.name in available:
            sink.append(
                f"插件 {plugin.name}（{source}）与{available[plugin.name][1]}插件重名，已忽略"
            )
            continue
        available[plugin.name] = (plugin, source)
    return available


def load_extensions(
    settings: Settings,
    root: Path,
    *,
    available: Mapping[str, tuple[Plugin, str]] | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    remote: bool = False,
) -> LoadedExtensions:
    """按配置激活插件，合并它们贡献的 MCP 服务器、工具、钩子、命令与提示词。"""
    snapshot = build_extension_snapshot(
        settings,
        root,
        version=1,
        available=available,
        env=os.environ if env is None else env,
        home=home,
        remote=remote,
    )
    return LoadedExtensions(
        mcp_servers=list(snapshot.mcp_servers),
        tools=list(snapshot.tools),
        prompt_notes=list(snapshot.prompt_notes),
        plugins=list(snapshot.plugins),
        notices=list(snapshot.notices),
        hooks=list(snapshot.hooks),
        commands=list(snapshot.commands),
        skills=list(snapshot.skills),
        root=snapshot.root,
        snapshot=snapshot,
        remote=snapshot.remote,
    )
