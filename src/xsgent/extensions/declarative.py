"""声明式插件清单 plugin.toml（设计 0020 Phase 5 / E2）。

不写 Python 即可用清单声明 MCP 服务器、提示词、钩子、斜杠命令与 skill。
项目目录下的清单默认不启用，且必须由用户在 ~/.xsgent/config.toml 中显式绑定
规范化后的工作区路径（project_workspace）才生效，避免同名插件跨仓库串权。
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from xsgent.config import (
    DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS,
    DEFAULT_MCP_TOOL_TIMEOUT_SECONDS,
    MCP_SERVER_NAME_PATTERN,
    McpServerConfig,
)
from xsgent.extensions.api import PluginContext, PluginContribution, PluginError
from xsgent.extensions.features import HookConfig, Skill, parse_frontmatter
from xsgent.extensions.snapshot import PluginCommandSpec


class DeclarativeMcpServer(BaseModel):
    """plugin.toml 中 [[mcp_servers]] 的一项。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    env_vars: tuple[str, ...] = ()
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    bearer_token_env_var: str | None = None
    enabled: bool = True
    trust: bool = False
    trusted_tools: tuple[str, ...] = ()
    enabled_tools: tuple[str, ...] | None = None
    disabled_tools: tuple[str, ...] = ()
    startup_timeout_seconds: float = DEFAULT_MCP_STARTUP_TIMEOUT_SECONDS
    tool_timeout_seconds: float = DEFAULT_MCP_TOOL_TIMEOUT_SECONDS
    instructions: str | None = None
    tool_notes: dict[str, str] = Field(default_factory=dict)
    # Phase 2B 接入只读护栏；这里先接受字段以便清单校验通过
    read_only_tools: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_shape(self) -> DeclarativeMcpServer:
        if not MCP_SERVER_NAME_PATTERN.fullmatch(self.name):
            raise ValueError(f"MCP 服务器名 {self.name!r} 不合法")
        if (self.command is None) == (self.url is None):
            raise ValueError(f"mcp 服务器 {self.name} 必须且只能配置 command 或 url 之一")
        if self.url is not None and not self.url.startswith(("http://", "https://")):
            raise ValueError(f"mcp 服务器 {self.name} 的 url 必须以 http:// 或 https:// 开头")
        if self.url is not None and (self.args or self.env or self.env_vars or self.cwd):
            raise ValueError(f"mcp 服务器 {self.name} 是 HTTP 服务器，不支持 args/env/env_vars/cwd")
        if self.command is not None and (self.headers or self.bearer_token_env_var):
            raise ValueError(
                f"mcp 服务器 {self.name} 是 stdio 服务器，不支持 headers/bearer_token_env_var"
            )
        if self.startup_timeout_seconds <= 0 or self.tool_timeout_seconds <= 0:
            raise ValueError(f"mcp 服务器 {self.name} 的超时必须是正数")
        return self

    def to_config(self) -> McpServerConfig:
        values: dict[str, Any] = {
            "name": self.name,
            "command": self.command,
            "args": self.args,
            "env": tuple(sorted(self.env.items())),
            "env_vars": self.env_vars,
            "cwd": self.cwd,
            "url": self.url,
            "headers": tuple(sorted(self.headers.items())),
            "bearer_token_env_var": self.bearer_token_env_var,
            "enabled": self.enabled,
            "trust": self.trust,
            "trusted_tools": self.trusted_tools,
            "enabled_tools": self.enabled_tools,
            "disabled_tools": self.disabled_tools,
            "startup_timeout_seconds": self.startup_timeout_seconds,
            "tool_timeout_seconds": self.tool_timeout_seconds,
            "instructions": self.instructions,
            "tool_notes": tuple(sorted(self.tool_notes.items())),
        }
        if self.read_only_tools and "read_only_tools" in McpServerConfig.model_fields:
            values["read_only_tools"] = self.read_only_tools
        return McpServerConfig(**values)


class DeclarativeCommand(BaseModel):
    """plugin.toml 中 [[commands]] 的一项（prompt 模板型斜杠命令）。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    summary: str = ""
    usage: str = ""
    aliases: tuple[str, ...] = ()
    prompt_template: str

    @model_validator(mode="after")
    def _validate_command(self) -> DeclarativeCommand:
        if not self.name.startswith("/") or " " in self.name or len(self.name) < 2:
            raise ValueError(f"命令名不合法：{self.name!r}（必须以 / 开头且不含空白）")
        return self


class DeclarativeManifest(BaseModel):
    """plugin.toml 顶层结构。"""

    model_config = ConfigDict(extra="forbid")

    name: str
    description: str = ""
    prompt_notes: tuple[str, ...] = ()
    mcp_servers: tuple[DeclarativeMcpServer, ...] = ()
    commands: tuple[DeclarativeCommand, ...] = ()
    hooks: tuple[HookConfig, ...] = ()
    skills: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_name(self) -> DeclarativeManifest:
        if not MCP_SERVER_NAME_PATTERN.fullmatch(self.name):
            raise ValueError(f"插件名 {self.name!r} 不合法：只能包含字母、数字、_ 和 -")
        return self


def load_manifest(path: Path) -> DeclarativeManifest:
    """读取并校验一个 plugin.toml。"""
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise PluginError(f"无法读取插件清单 {path}：{exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise PluginError(f"插件清单 {path} 不是合法的 TOML：{exc}") from exc
    try:
        return DeclarativeManifest.model_validate(raw)
    except ValueError as exc:
        raise PluginError(f"插件清单 {path} 校验失败：{exc}") from exc


def _scan_manifest_skills(
    plugin_dir: Path, rel_dirs: tuple[str, ...], plugin_name: str
) -> tuple[Skill, ...]:
    """扫描清单声明的 skill 目录（必须位于 plugin.toml 所在目录内）。"""
    base_root = plugin_dir.resolve()
    skills: list[Skill] = []
    seen: set[str] = set()
    for rel in rel_dirs:
        candidate = (plugin_dir / rel).resolve()
        if not candidate.is_relative_to(base_root):
            raise PluginError(f"插件 {plugin_name} 的 skill 目录不能越出插件目录：{rel}")
        files: list[Path] = []
        if candidate.is_file() and candidate.name == "SKILL.md":
            files = [candidate]
        elif candidate.is_dir():
            if (candidate / "SKILL.md").is_file():
                files.append(candidate / "SKILL.md")
            files.extend(sorted(candidate.glob("*/SKILL.md")))
        for skill_md in files:
            try:
                meta, _ = parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            name = meta.get("name") or skill_md.parent.name
            if name in seen:
                continue
            seen.add(name)
            skills.append(
                Skill(
                    name=name,
                    description=meta.get("description", "").strip() or "（无说明）",
                    path=skill_md,
                    source="plugin",
                    enabled=True,
                )
            )
    return tuple(skills)


class DeclarativePlugin:
    """把 plugin.toml 包装成实现 Plugin 协议的插件对象。"""

    def __init__(
        self,
        manifest: DeclarativeManifest,
        manifest_path: Path,
        *,
        source: str,
        workspace_scoped: bool = False,
        workspace_root: Path | None = None,
    ) -> None:
        self.manifest = manifest
        self.manifest_path = manifest_path
        self.name = manifest.name
        self.description = manifest.description or f"声明式插件 {manifest.name}（{source}）"
        self.source = source
        self.workspace_scoped = workspace_scoped
        self.workspace_root = workspace_root.resolve() if workspace_root is not None else None

    def activate(self, ctx: PluginContext) -> PluginContribution:
        del ctx
        manifest = self.manifest
        servers = tuple(server.to_config() for server in manifest.mcp_servers)
        commands = tuple(
            PluginCommandSpec(
                name=command.name,
                summary=command.summary,
                usage=command.usage,
                aliases=command.aliases,
                plugin_name=self.name,
                prompt_template=command.prompt_template,
            )
            for command in manifest.commands
        )
        skills = _scan_manifest_skills(self.manifest_path.parent, manifest.skills, self.name)
        hooks = tuple(
            hook.model_copy(update={"source": hook.source or f"plugin:{self.name}"})
            for hook in manifest.hooks
        )
        return PluginContribution(
            mcp_servers=servers,
            hooks=hooks,
            commands=commands,
            skills=skills,
            prompt_notes=manifest.prompt_notes,
        )


def discover_declarative_plugins(
    *,
    notices: list[str],
    root: Path | None,
    home: Path,
) -> list[tuple[DeclarativePlugin, str]]:
    """发现全局与项目目录下的 plugin.toml（发现不等于启用）。"""
    found: list[tuple[DeclarativePlugin, str]] = []
    locations: list[tuple[Path, str, bool, Path | None]] = [
        (home / "plugins", "plugin.toml", False, None),
    ]
    if root is not None:
        locations.append((root / ".xsgent" / "plugins", "project:plugin.toml", True, root))
    for base, source, scoped, workspace_root in locations:
        try:
            paths = sorted(base.glob("*/plugin.toml")) if base.is_dir() else []
        except OSError:
            continue
        for manifest_path in paths:
            try:
                manifest = load_manifest(manifest_path)
            except PluginError as exc:
                notices.append(str(exc))
                continue
            plugin = DeclarativePlugin(
                manifest,
                manifest_path,
                source=source,
                workspace_scoped=scoped,
                workspace_root=workspace_root,
            )
            found.append((plugin, source))
    return found
