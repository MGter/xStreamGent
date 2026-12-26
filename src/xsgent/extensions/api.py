"""插件契约：插件是什么、能拿到什么、能贡献什么。

插件只做“读配置、拼配置”，不做网络 I/O，也不直接改注册表、会话或 CLI；它把要
提供的东西（MCP 服务器、本地工具、提示词片段）放进 ``PluginContribution`` 交给
loader 合并，由运行时在回合开始时注册。以后新增贡献点（钩子、
斜杠命令、skill）只给 ``PluginContribution`` 加字段，不改已有字段的语义。
"""

from __future__ import annotations

from collections.abc import Mapping  # 只读映射
from dataclasses import dataclass, field  # 契约数据类
from pathlib import Path  # 工作区与 xsgent 主目录
from typing import Protocol, runtime_checkable  # 插件协议

from xsgent.agent.tools import Tool  # 插件贡献的本地工具
from xsgent.config import McpServerConfig  # 插件贡献的 MCP 服务器
from xsgent.extensions.features import HookConfig, Skill  # 插件贡献的钩子与 skill
from xsgent.extensions.snapshot import PluginCommandSpec  # 插件贡献的斜杠命令


class PluginError(Exception):
    """插件激活失败（选项不合法、找不到产品配置等）；只影响这一个插件。"""


@dataclass(frozen=True)
class PluginContext:
    """激活插件时提供的环境。"""

    name: str  # 插件名（= [plugins.<名字>]）
    root: Path  # 当前工作区
    home: Path  # xsgent 主目录（~/.xsgent）
    env: Mapping[str, str]  # 环境变量只读视图
    options: Mapping[str, object]  # 用户在 [plugins.<名字>] 下写的选项（不含 enabled）

    @property
    def state_dir(self) -> Path:
        """插件私有状态目录（不预创建，由插件按需 mkdir）。"""
        return self.home / "plugins" / self.name / "state"

    def option(self, key: str, kind: type, default: object = None) -> object:
        """取一个类型正确的选项；类型不对抛 PluginError。"""
        value = self.options.get(key, default)
        if value is None:
            return None
        # bool 是 int 的子类：要求 int/float 时拒绝 bool，要求 bool 时只接受 bool
        if kind in (int, float) and isinstance(value, bool):
            raise PluginError(f"plugins.{self.name} 的 {key} 必须是数字")
        if kind is float and isinstance(value, int):
            return float(value)
        if not isinstance(value, kind):
            raise PluginError(f"plugins.{self.name} 的 {key} 类型不对，需要 {kind.__name__}")
        return value

    def reject_unknown(self, known: set[str]) -> None:
        """拼错的选项直接报错，避免用户以为配置生效了。"""
        unknown = sorted(set(self.options) - known)
        if unknown:
            raise PluginError(f"plugins.{self.name} 有未知选项：{'、'.join(unknown)}")


@dataclass(frozen=True)
class PluginContribution:
    """插件贡献给 xsgent 的东西；全部可选。"""

    mcp_servers: tuple[McpServerConfig, ...] = ()  # 要连接的 MCP 服务器
    tools: tuple[Tool, ...] = ()  # 进程内的本地工具（启用插件后才注册，不占默认工具 schema）
    prompt_notes: tuple[str, ...] = ()  # 与具体服务器无关的系统提示词片段
    summary: tuple[str, ...] = field(default=())  # 给 /plugins 展示的说明行（不含密钥）
    hooks: tuple[HookConfig, ...] = ()  # 插件贡献的钩子（受 5 秒超时上限保护）
    commands: tuple[PluginCommandSpec, ...] = ()  # 插件贡献的斜杠命令
    skills: tuple[Skill, ...] = ()  # 插件贡献的 skill


@runtime_checkable
class Plugin(Protocol):
    """插件协议：内置插件与 entry point（组 ``xsgent.plugins``）插件都实现它。"""

    name: str
    description: str

    def activate(self, ctx: PluginContext) -> PluginContribution: ...
