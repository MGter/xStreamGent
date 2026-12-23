"""扩展运行时：CLI / TUI 只持有它，不直接接触插件与 MCP 管理器的细节。"""

from __future__ import annotations

from collections.abc import Callable  # 通知回调
from pathlib import Path  # 工作区

from xsgent.agent.mcp_discovery import discovery_registry
from xsgent.agent.tools import ToolRegistry  # 每回合的工具注册表
from xsgent.config import Settings
from xsgent.extensions.loader import LoadedExtensions, PluginStatus, load_extensions
from xsgent.extensions.mcp_client import McpManager

Notice = Callable[[str], None]


class ExtensionRuntime:
    """一次进程生命周期内的扩展：插件激活结果 + MCP 连接。"""

    def __init__(self, loaded: LoadedExtensions, mcp: McpManager | None) -> None:
        self._loaded = loaded
        self.mcp = mcp
        self._pending_notices = list(loaded.notices)

    @classmethod
    def create(cls, settings: Settings, root: Path) -> ExtensionRuntime | None:
        """激活插件并在后台开始连接 MCP 服务器；什么扩展都没配置时返回 None。"""
        if not settings.mcp_servers and not settings.plugins:
            return None
        loaded = load_extensions(settings, root)
        mcp = None
        if loaded.mcp_servers:
            mcp = McpManager(loaded.mcp_servers, root=root)
            mcp.warm_up()
        return cls(loaded, mcp)

    @property
    def plugins(self) -> list[PluginStatus]:
        return list(self._loaded.plugins)

    def take_notices(self) -> list[str]:
        """启动阶段积攒的提示（插件激活失败等），只取一次。"""
        notices, self._pending_notices = self._pending_notices, []
        return notices

    async def prepare_turn(self, registry: ToolRegistry, notice: Notice) -> list[str]:
        """回合开始：报告新问题、注册插件工具与 MCP 工具，返回要追加的系统提示词片段。

        已注册的同名工具（内置工具或上一回合注册过的）优先，插件工具不覆盖它们。
        """
        for message in self.take_notices():
            notice(message)
        for tool in self._loaded.tools:
            if registry.get(tool.name) is None:
                registry.register(tool)
        notes = list(self._loaded.prompt_notes)
        if self.mcp is None:
            return notes
        for status in await self.mcp.start():
            notice(
                f"MCP 服务器 {status.name} 连接失败：{status.error or '未知错误'}；"
                "它的工具本次不可用（/mcp 查看，/mcp restart 重连）。"
            )
        for tool in self.mcp.registry_tools():
            if registry.get(tool.name) is None:
                registry.register(tool)
        notes.extend(self.mcp.prompt_notes())
        return notes

    def plugin_prompt_notes(self) -> list[str]:
        """插件自身贡献的提示词片段（不含 MCP 服务器说明）。"""
        return list(self._loaded.prompt_notes)

    def mcp_prompt_notes(self) -> dict[str, str]:
        """已就绪 MCP 服务器的使用说明，按服务器名索引（用于主/子代理按需裁剪）。"""
        if self.mcp is None:
            return {}
        return self.mcp.prompt_notes_by_server()

    def mcp_catalog(self) -> tuple[dict[str, object], ...]:
        """已配置 MCP 服务器的暴露元信息（供遥测 context/snapshot 使用）。"""
        if self.mcp is None:
            return ()
        return self.mcp.catalog_for_telemetry()

    def current_prompt_notes(self) -> list[str]:
        """不等待连接，返回此刻已知的提示词片段（插件说明 + 已就绪 MCP 服务器的说明）；预览用。"""
        notes = list(self._loaded.prompt_notes)
        if self.mcp is not None:
            notes.extend(self.mcp.prompt_notes())
        return notes

    def close(self) -> None:
        if self.mcp is not None:
            self.mcp.close()

    async def aclose(self) -> None:
        if self.mcp is not None:
            await self.mcp.aclose()


def preview_registry(registry: ToolRegistry, extensions: ExtensionRuntime | None) -> ToolRegistry:
    """仅取已就绪的 MCP 工具，预览时不等待网络或启动连接。"""
    if extensions is None or extensions.mcp is None:
        return registry
    ready = [t for t in extensions.mcp.registry_tools() if registry.get(t.name) is None]
    return discovery_registry(registry.fork(extra=ready))
