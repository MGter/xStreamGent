"""插件发现与激活：内置 + entry points → 按配置激活 → 合并贡献。"""

from __future__ import annotations

import os  # 环境变量
from collections.abc import Callable, Iterable, Mapping  # 类型标注
from dataclasses import dataclass, field, replace  # 结果对象
from importlib.metadata import entry_points  # 第三方插件发现
from pathlib import Path  # 工作区

from xsgent.agent.tools import Tool
from xsgent.config import McpServerConfig, Settings, xsgent_home
from xsgent.extensions.api import Plugin, PluginContext, PluginContribution, PluginError

# 第三方包在 pyproject 里声明：[project.entry-points."xsgent.plugins"] name = "pkg.mod:obj"
ENTRY_POINT_GROUP = "xsgent.plugins"


@dataclass
class PluginStatus:
    """/plugins 展示用的单个插件状态。"""

    name: str
    source: str  # builtin / entry-point:<包> / missing
    description: str = ""
    enabled: bool = False  # 配置里启用了
    active: bool = False  # 激活成功
    error: str | None = None
    summary: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()  # 贡献的本地工具名


@dataclass
class LoadedExtensions:
    """合并后的结果：最终的 MCP 服务器列表、插件工具、插件提示词、插件状态与提示信息。"""

    mcp_servers: list[McpServerConfig] = field(default_factory=list)
    tools: list[Tool] = field(default_factory=list)  # 插件贡献的本地工具（source=plugin:<名字>）
    prompt_notes: list[str] = field(default_factory=list)
    plugins: list[PluginStatus] = field(default_factory=list)
    notices: list[str] = field(default_factory=list)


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
    notices: list[str] | None = None,
) -> dict[str, tuple[Plugin, str]]:
    """发现所有可用插件：名字 → (插件, 来源)。同名时内置优先。"""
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
    return available


def load_extensions(
    settings: Settings,
    root: Path,
    *,
    available: Mapping[str, tuple[Plugin, str]] | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> LoadedExtensions:
    """按配置激活插件，合并它们贡献的 MCP 服务器、工具与提示词；失败的插件只记提示。"""
    result = LoadedExtensions()
    if available is None:
        available = discover_plugins(notices=result.notices) if settings.plugins else {}
    env = os.environ if env is None else env
    home = xsgent_home() if home is None else home

    configured = {plugin.name: plugin for plugin in settings.plugins}
    plugin_servers: list[McpServerConfig] = []
    tool_owner: dict[str, str] = {}  # 工具名 → 插件名：插件之间重名先到先得
    for name in sorted(set(available) | set(configured)):
        config = configured.get(name)
        entry = available.get(name)
        if entry is None:
            assert config is not None
            status = PluginStatus(name=name, source="missing", enabled=config.enabled)
            status.error = "没有找到这个插件（拼写错误，或没有安装提供它的包）"
            result.plugins.append(status)
            if config.enabled:
                result.notices.append(f"插件 {name} 不存在，已跳过。")
            continue
        plugin, source = entry
        status = PluginStatus(
            name=name,
            source=source,
            description=plugin.description,
            enabled=config is not None and config.enabled,
        )
        result.plugins.append(status)
        if not status.enabled:
            continue
        assert config is not None
        ctx = PluginContext(
            name=name, root=root.resolve(), home=home, env=env, options=dict(config.options)
        )
        try:
            contribution = plugin.activate(ctx)
            if not isinstance(contribution, PluginContribution):
                raise PluginError("activate() 必须返回 PluginContribution")
        except PluginError as exc:
            status.error = str(exc)
            result.notices.append(f"插件 {name} 激活失败：{exc}")
            continue
        except Exception as exc:  # 插件 bug 不能拖垮启动
            status.error = f"{type(exc).__name__}：{exc}"
            result.notices.append(f"插件 {name} 激活时出错：{status.error}")
            continue
        status.active = True
        status.summary = contribution.summary
        servers = tuple(
            server.model_copy(update={"source": name}) for server in contribution.mcp_servers
        )
        status.mcp_servers = tuple(server.name for server in servers)
        plugin_servers.extend(servers)
        accepted: list[str] = []
        for tool in contribution.tools:
            if tool.name in tool_owner:
                result.notices.append(
                    f"插件 {name} 提供的工具 {tool.name} 与插件 {tool_owner[tool.name]} 重名，"
                    "已忽略。"
                )
                continue
            tool_owner[tool.name] = name
            accepted.append(tool.name)
            result.tools.append(replace(tool, source=f"plugin:{name}"))
        status.tools = tuple(accepted)
        result.prompt_notes.extend(note for note in contribution.prompt_notes if note.strip())

    # 合并：用户手写的 [mcp_servers.X] 优先；插件之间重名先到先得
    merged: dict[str, McpServerConfig] = {s.name: s for s in settings.mcp_servers}
    for server in plugin_servers:
        if server.name in merged:
            owner = merged[server.name].source
            who = f"插件 {owner}" if owner else "配置文件里的 [mcp_servers]"
            result.notices.append(
                f"插件 {server.source} 提供的 MCP 服务器 {server.name} 与{who}重名，"
                "已忽略插件版本。"
            )
            continue
        merged[server.name] = server
    result.mcp_servers = [merged[name] for name in sorted(merged)]
    return result
