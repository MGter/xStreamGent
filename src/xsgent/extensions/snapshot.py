"""不可变扩展快照：某一版本全量插件装配结果的单一数据源（设计 0020 Phase 5）。"""

from __future__ import annotations

import os  # 工作区路径规范化
from collections.abc import Awaitable, Callable, Iterable, Mapping  # 契约与构建参数
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from xsgent.agent.tools import Tool
from xsgent.config import McpServerConfig, PluginConfig, Settings, xsgent_home
from xsgent.extensions.features import (
    PLUGIN_HOOK_TIMEOUT_SECONDS,
    HookConfig,
    Skill,
    discover_skills,
    load_hooks,
)

# 内置斜杠命令与别名（L2 不能 import L3 的 app/commands.py，这里保留不可覆盖名单）
RESERVED_BUILTIN_COMMANDS: frozenset[str] = frozenset(
    {
        "/tools",
        "/permission",
        "/permissions",
        "/name",
        "/model",
        "/session",
        "/compact",
        "/goal",
        "/mcp",
        "/plugins",
        "/plugin",
        "/clear",
        "/new",
        "/reset",
        "/exit",
        "/quit",
        "/help",
        "/prompt",
        "/stats",
        "/usage",
        "/cost",
        "/checkpoints",
        "/rewind",
        "/history",
        "/branch",
        "/swarm",
        "/jobs",
        "/tasks",
        "/bashes",
        "/remote",
        "/ssh",
        "/download",
        "/effort",
        "/providers",
        "/status",
        "/config",
        "/settings",
        "/theme",
        "/context",
        "/memory",
        "/doctor",
        "/export",
        "/audit",
        "/copy",
        "/resume",
        "/rename",
        "/plan",
        "/init",
        "/review",
        "/code-review",
        "/security-review",
        "/diff",
        "/hooks",
        "/agents",
        "/skills",
        "/schedule",
        "/cron",
    }
)


def normalize_workspace(path: str | Path) -> str:
    """把工作区路径规范化为可比较字符串（展开 ~、绝对化并解析符号链接）。"""
    raw = os.path.expanduser(str(path))
    return os.path.normcase(os.path.realpath(os.path.abspath(raw)))


def plugin_workspace_bindings(config: PluginConfig) -> tuple[str, ...]:
    """读取 [plugins.<名字>] 中显式绑定的项目工作区路径（支持单值与列表）。"""
    keys = (
        "project_workspace",
        "project_root",
        "workspace",
        "root",
        "project",
        "project_dir",
        "project_workspaces",
        "workspaces",
        "allowed_workspaces",
        "authorized_workspaces",
        "roots",
    )
    values: list[str] = []
    if config.project_workspace:
        values.append(normalize_workspace(config.project_workspace))
    values.extend(normalize_workspace(item) for item in config.project_workspaces if item)
    for key in keys:
        raw = config.options.get(key)
        if isinstance(raw, str) and raw.strip():
            values.append(normalize_workspace(raw.strip()))
        elif isinstance(raw, (list, tuple)):
            for item in raw:
                if isinstance(item, str) and item.strip():
                    values.append(normalize_workspace(item.strip()))
    return tuple(dict.fromkeys(values))


def workspace_authorized(config: PluginConfig, root: Path) -> bool:
    """项目级插件是否已显式授权给规范化后的当前工作区。"""
    if not config.enabled:
        return False
    return normalize_workspace(root) in plugin_workspace_bindings(config)


@dataclass(frozen=True)
class PluginCommandSpec:
    """插件声明的只读/模板型或回调型斜杠命令契约（L2，不依赖 L3）。"""

    name: str  # 必须以 "/" 开头，如 "/ov-sync"
    summary: str
    usage: str = ""
    aliases: tuple[str, ...] = ()
    plugin_name: str = ""
    prompt_template: str | None = None
    handler: Callable[[str, Path], Awaitable[str] | str] | None = None


@dataclass(frozen=True)
class PluginStatus:
    """/plugins 展示用的单个插件状态。"""

    name: str
    source: str  # builtin / entry-point:<包> / plugin.toml / project:plugin.toml / missing
    description: str = ""
    enabled: bool = False
    active: bool = False
    error: str | None = None
    summary: tuple[str, ...] = ()
    mcp_servers: tuple[str, ...] = ()
    tools: tuple[str, ...] = ()
    hooks: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExtensionSnapshot:
    """某一版本全量扩展状态的不可变快照；回合执行期间持有该引用即可与热重载隔离。"""

    version: int
    root: Path
    mcp_servers: tuple[McpServerConfig, ...] = ()
    tools: tuple[Tool, ...] = ()
    hooks: tuple[HookConfig, ...] = ()
    commands: tuple[PluginCommandSpec, ...] = ()
    skills: tuple[Skill, ...] = ()
    prompt_notes: tuple[str, ...] = ()
    plugins: tuple[PluginStatus, ...] = ()
    notices: tuple[str, ...] = ()
    remote: bool = False  # 远程工作区：禁用本地项目插件


class ExtensionBuildError(Exception):
    """严格快照构建失败：携带错误与提示，供热重载原子回退旧快照。"""

    def __init__(self, errors: tuple[str, ...], notices: tuple[str, ...] = ()) -> None:
        super().__init__("；".join(errors))
        self.errors = errors
        self.notices = notices


def _validate_command(spec: PluginCommandSpec, plugin_name: str) -> PluginCommandSpec:
    """校验插件命令契约，返回补齐 plugin_name 的副本。"""
    name = spec.name.strip()
    if not name.startswith("/") or " " in name or len(name) < 2:
        raise ValueError(f"插件命令名不合法：{spec.name!r}（必须以 / 开头且不含空白）")
    if spec.prompt_template is None and spec.handler is None:
        raise ValueError(f"插件命令 {name} 需要 prompt_template 或 handler 之一")
    if spec.prompt_template is not None and spec.handler is not None:
        raise ValueError(f"插件命令 {name} 的 prompt_template 与 handler 只能二选一")
    aliases = tuple(alias.strip() for alias in spec.aliases if alias.strip())
    for alias in aliases:
        if not alias.startswith("/") or " " in alias or len(alias) < 2:
            raise ValueError(f"插件命令 {name} 的别名不合法：{alias!r}")
    return replace(spec, name=name, aliases=aliases, plugin_name=spec.plugin_name or plugin_name)


def build_extension_snapshot(
    settings: Settings,
    root: Path,
    *,
    version: int = 1,
    available: Mapping[str, tuple[Any, str]] | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    reserved_commands: Iterable[str] = RESERVED_BUILTIN_COMMANDS,
    strict: bool = False,
    remote: bool = False,
) -> ExtensionSnapshot:
    """确定性构建扩展快照；``strict=True`` 时任一启用插件激活失败即抛错且不产出半状态。

    ``remote=True`` 表示当前根在远程机器上：不扫描本地项目插件目录，且本地项目级
    插件一律不激活（全局/内置插件不受影响）。
    """
    if remote:
        resolved_root = Path(os.path.normpath(os.path.expanduser(str(root))))
    else:
        resolved_root = Path(root).resolve()
    env_map = os.environ if env is None else env
    resolved_home = xsgent_home() if home is None else home
    notices: list[str] = []
    errors: list[str] = []

    if available is None:
        if settings.plugins:
            from xsgent.extensions.loader import discover_plugins

            available = discover_plugins(
                notices=notices,
                root=resolved_root,
                home=resolved_home,
                include_project_plugins=not remote,
            )
        else:
            available = {}

    configured = {plugin.name: plugin for plugin in settings.plugins}

    # 文件式配置（用户 hooks/skills）优先于插件贡献
    try:
        user_hook_names = {hook.name for hook in load_hooks()}
    except OSError:
        user_hook_names = set()
    try:
        user_skill_names = {skill.name for skill in discover_skills(resolved_root)}
    except OSError:
        user_skill_names = set()
    forbidden_commands = set(reserved_commands)

    plugin_servers: list[McpServerConfig] = []
    tools: list[Tool] = []
    tool_owner: dict[str, str] = {}
    hooks: list[HookConfig] = []
    hook_owner: dict[str, str] = {}
    commands: list[PluginCommandSpec] = []
    command_owner: dict[str, str] = {}
    skills: list[Skill] = []
    skill_owner: dict[str, str] = {}
    prompt_notes: list[str] = []
    statuses: list[PluginStatus] = []

    for name in sorted(set(available) | set(configured)):
        config = configured.get(name)
        entry = available.get(name)
        if entry is None:
            assert config is not None
            message = "没有找到这个插件（拼写错误，或没有安装提供它的包）"
            statuses.append(
                PluginStatus(
                    name=name,
                    source="missing",
                    enabled=config.enabled,
                    error=message,
                )
            )
            if config.enabled:
                notice = f"插件 {name} 不存在，已跳过。"
                notices.append(notice)
                errors.append(notice)
            continue

        plugin, source = entry
        configured_enabled = config is not None and config.enabled
        scoped = bool(getattr(plugin, "workspace_scoped", False))
        auth_error: str | None = None
        if configured_enabled and scoped and remote:
            auth_error = f"远程工作区禁用本地项目插件 {name}，已跳过。"
        elif (
            configured_enabled
            and scoped
            and config is not None
            and not workspace_authorized(config, resolved_root)
        ):
            auth_error = (
                f"项目插件 {name} 未授权给当前工作区 {resolved_root}："
                f'请在 [plugins.{name}] 配置 project_workspace = "{resolved_root}"'
            )
        status_enabled = configured_enabled and auth_error is None
        status = PluginStatus(
            name=name,
            source=source,
            description=plugin.description,
            enabled=status_enabled,
            error=auth_error,
        )
        statuses.append(status)
        if not status_enabled:
            if auth_error is not None:
                notices.append(auth_error)
            continue
        assert config is not None

        from xsgent.extensions.api import PluginContext, PluginContribution, PluginError

        ctx = PluginContext(
            name=name,
            root=resolved_root,
            home=resolved_home,
            env=env_map,
            options=dict(config.options),
        )
        # 单插件事务：贡献全部校验通过后才合并，任何一步失败都不留半状态
        try:
            contribution = plugin.activate(ctx)
            if not isinstance(contribution, PluginContribution):
                raise PluginError("activate() 必须返回 PluginContribution")
            local_servers = tuple(
                server.model_copy(update={"source": name}) for server in contribution.mcp_servers
            )
            local_tools = [
                replace(tool, source=f"plugin:{name}")
                for tool in contribution.tools
                if isinstance(tool, Tool)
            ]
            if len(local_tools) != len(contribution.tools):
                raise PluginError("contribution.tools 必须全部是 Tool")
            local_hooks: list[HookConfig] = []
            for hook in contribution.hooks:
                if not isinstance(hook, HookConfig):
                    raise PluginError("contribution.hooks 必须全部是 HookConfig")
                local_hooks.append(
                    hook.model_copy(
                        update={
                            "timeout": min(hook.timeout, PLUGIN_HOOK_TIMEOUT_SECONDS),
                            "source": hook.source or f"plugin:{name}",
                        }
                    )
                )
            local_commands = [
                _validate_command(spec, name)
                for spec in contribution.commands
                if isinstance(spec, PluginCommandSpec)
            ]
            if len(local_commands) != len(contribution.commands):
                raise PluginError("contribution.commands 必须全部是 PluginCommandSpec")
            local_skills: list[Skill] = []
            for skill in contribution.skills:
                if not isinstance(skill, Skill):
                    raise PluginError("contribution.skills 必须全部是 Skill")
                local_skills.append(skill)
            local_notes = [note for note in contribution.prompt_notes if note.strip()]
        except PluginError as exc:
            statuses[-1] = replace(status, error=str(exc))
            notice = f"插件 {name} 激活失败：{exc}"
            notices.append(notice)
            errors.append(notice)
            continue
        except Exception as exc:  # 插件 bug 不能拖垮启动
            detail = f"{type(exc).__name__}：{exc}"
            statuses[-1] = replace(status, error=detail)
            notice = f"插件 {name} 激活时出错：{detail}"
            notices.append(notice)
            errors.append(notice)
            continue

        status = replace(
            status,
            active=True,
            summary=tuple(contribution.summary),
            mcp_servers=tuple(server.name for server in local_servers),
        )
        statuses[-1] = status

        plugin_servers.extend(local_servers)

        accepted_tools: list[str] = []
        for tool in local_tools:
            if tool.name in tool_owner:
                notices.append(
                    f"插件 {name} 提供的工具 {tool.name} 与插件 {tool_owner[tool.name]} 重名，"
                    "已忽略。"
                )
                continue
            tool_owner[tool.name] = name
            accepted_tools.append(tool.name)
            tools.append(tool)
        status = replace(status, tools=tuple(accepted_tools))
        statuses[-1] = status

        accepted_hooks: list[str] = []
        for hook in local_hooks:
            if hook.name in user_hook_names:
                notices.append(
                    f"插件 {name} 提供的钩子 {hook.name} 与用户 hooks.json 重名，已忽略插件版本。"
                )
                continue
            if hook.name in hook_owner:
                notices.append(
                    f"插件 {name} 提供的钩子 {hook.name} 与插件 {hook_owner[hook.name]} 重名，"
                    "已忽略。"
                )
                continue
            hook_owner[hook.name] = name
            accepted_hooks.append(hook.name)
            hooks.append(hook)
        status = replace(status, hooks=tuple(accepted_hooks))
        statuses[-1] = status

        accepted_commands: list[str] = []
        local_aliases: set[str] = set()
        for spec in local_commands:
            if (
                spec.name in forbidden_commands
                or spec.name in command_owner
                or spec.name in local_aliases
            ):
                notices.append(f"插件 {name} 提供的命令 {spec.name} 与内置或已有命令重名，已忽略。")
                continue
            skipped_alias = False
            for alias in spec.aliases:
                if (
                    alias in forbidden_commands
                    or alias in command_owner
                    or alias in local_aliases
                    or alias in {item.name for item in local_commands}
                ):
                    notices.append(
                        f"插件 {name} 提供的命令 {spec.name} 的别名 {alias} 冲突，已忽略该命令。"
                    )
                    skipped_alias = True
                    break
            if skipped_alias:
                continue
            command_owner[spec.name] = name
            local_aliases.add(spec.name)
            local_aliases.update(spec.aliases)
            accepted_commands.append(spec.name)
            commands.append(spec)
        status = replace(status, commands=tuple(accepted_commands))
        statuses[-1] = status

        accepted_skills: list[str] = []
        for skill in local_skills:
            if skill.name in user_skill_names:
                notices.append(
                    f"插件 {name} 提供的 skill {skill.name} 与用户/项目 skill 重名，"
                    "已忽略插件版本。"
                )
                continue
            if skill.name in skill_owner:
                notices.append(
                    f"插件 {name} 提供的 skill {skill.name} 与插件 {skill_owner[skill.name]} 重名，"
                    "已忽略。"
                )
                continue
            skill_owner[skill.name] = name
            accepted_skills.append(skill.name)
            skills.append(skill)
        status = replace(status, skills=tuple(accepted_skills))
        statuses[-1] = status

        prompt_notes.extend(local_notes)

    merged: dict[str, McpServerConfig] = {server.name: server for server in settings.mcp_servers}
    for server in plugin_servers:
        if server.name in merged:
            owner = merged[server.name].source
            who = f"插件 {owner}" if owner else "配置文件里的 [mcp_servers]"
            notices.append(
                f"插件 {server.source} 提供的 MCP 服务器 {server.name} 与{who}重名，"
                "已忽略插件版本。"
            )
            continue
        merged[server.name] = server
    result_servers = tuple(merged[name] for name in sorted(merged))

    if strict and errors:
        raise ExtensionBuildError(tuple(errors), tuple(notices))

    return ExtensionSnapshot(
        version=version,
        root=resolved_root,
        mcp_servers=result_servers,
        tools=tuple(tools),
        hooks=tuple(hooks),
        commands=tuple(commands),
        skills=tuple(skills),
        prompt_notes=tuple(prompt_notes),
        plugins=tuple(statuses),
        notices=tuple(notices),
        remote=remote,
    )
