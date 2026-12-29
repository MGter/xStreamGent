"""扩展运行时：CLI / TUI 只持有它，不直接接触插件与 MCP 管理器的细节。"""

from __future__ import annotations

import contextlib  # 失败回滚时尽力恢复 MCP
import threading  # 快照与回合准备之间的代际一致性保护
from collections.abc import Callable, Mapping  # 通知回调与不可变视图
from dataclasses import dataclass, field
from pathlib import Path  # 工作区

from xsgent.agent.mcp_discovery import discovery_registry
from xsgent.agent.tools import ToolRegistry  # 每回合的工具注册表
from xsgent.config import Settings
from xsgent.extensions import features
from xsgent.extensions.loader import LoadedExtensions
from xsgent.extensions.mcp_client import McpManager
from xsgent.extensions.snapshot import (
    ExtensionBuildError,
    ExtensionSnapshot,
    PluginCommandSpec,
    PluginStatus,
    build_extension_snapshot,
)

Notice = Callable[[str], None]
DEFAULT_STARTUP_GRACE_SECONDS = 0.3
# prepare_turn 期间遇到热重载时最多重取的代际次数；超过后固定到最新快照避免饿死
MAX_PREPARE_RETRIES = 4


@dataclass(frozen=True)
class ReloadReport:
    """一次热重载的结果；失败时 version 仍为旧快照版本。"""

    applied: bool
    version: int
    errors: tuple[str, ...] = ()
    notices: tuple[str, ...] = ()


@dataclass(frozen=True)
class PreparedTurn:
    """一个回合启动时固定下来的扩展代际：快照、插件说明与已就绪 MCP 视图。"""

    snapshot: ExtensionSnapshot
    plugin_notes: tuple[str, ...] = ()
    mcp_notes: Mapping[str, str] = field(default_factory=dict)
    mcp_catalog: tuple[dict[str, object], ...] = ()

    @property
    def notes(self) -> list[str]:
        """插件提示词与 MCP 服务器说明（顺序与原 prepare_turn 一致）。"""
        return [*self.plugin_notes, *self.mcp_notes.values()]


class ExtensionRuntime:
    """一次进程生命周期内的扩展：不可变快照 + MCP 连接。"""

    def __init__(
        self, loaded: ExtensionSnapshot | LoadedExtensions, mcp: McpManager | None
    ) -> None:
        if isinstance(loaded, ExtensionSnapshot):
            snapshot = loaded
        elif loaded.snapshot is not None:
            snapshot = loaded.snapshot
        else:
            snapshot = ExtensionSnapshot(
                version=1,
                root=(loaded.root or Path.cwd()).resolve(),
                mcp_servers=tuple(loaded.mcp_servers),
                tools=tuple(loaded.tools),
                hooks=tuple(loaded.hooks),
                commands=tuple(loaded.commands),
                skills=tuple(loaded.skills),
                prompt_notes=tuple(loaded.prompt_notes),
                plugins=tuple(loaded.plugins),
                notices=tuple(loaded.notices),
            )
        self._snapshot = snapshot
        self.mcp = mcp
        self._lock = threading.RLock()
        self._pending_notices: list[str] = list(snapshot.notices)
        self._connecting_notified: set[str] = set()

    @classmethod
    def create(cls, settings: Settings, root: Path) -> ExtensionRuntime | None:
        """激活插件并在后台开始连接 MCP 服务器；什么扩展都没配置时返回 None。"""
        if not settings.mcp_servers and not settings.plugins:
            return None
        snapshot = build_extension_snapshot(settings, root, version=1)
        mcp = None
        if snapshot.mcp_servers:
            mcp = McpManager(snapshot.mcp_servers, root=snapshot.root)
            mcp.warm_up()
        return cls(snapshot, mcp)

    @property
    def snapshot(self) -> ExtensionSnapshot:
        """当前不可变快照（回合执行期间持有引用即可与热重载隔离）。"""
        with self._lock:
            return self._snapshot

    @property
    def plugins(self) -> list[PluginStatus]:
        return list(self.snapshot.plugins)

    @property
    def commands(self) -> tuple[PluginCommandSpec, ...]:
        return self.snapshot.commands

    @property
    def hooks(self) -> tuple[features.HookConfig, ...]:
        return self.snapshot.hooks

    @property
    def skills(self) -> tuple[features.Skill, ...]:
        return self.snapshot.skills

    def take_notices(self) -> list[str]:
        """启动阶段积攒的提示（插件激活失败等），只取一次。"""
        with self._lock:
            notices, self._pending_notices = self._pending_notices, []
            return notices

    def reload(self, settings: Settings, root: Path) -> ReloadReport:
        """原子重载快照并增量协调 MCP 连接；构建/协调失败时保留旧快照。"""
        new_version = self.snapshot.version + 1
        try:
            new_snapshot = build_extension_snapshot(
                settings, root, version=new_version, strict=True
            )
        except ExtensionBuildError as exc:
            with self._lock:
                self._pending_notices.extend(exc.errors)
            return ReloadReport(
                applied=False,
                version=self.snapshot.version,
                errors=tuple(exc.errors),
                notices=tuple(exc.notices),
            )
        except Exception as exc:  # 不可恢复异常同样不能替换旧快照
            message = f"扩展重载失败：{type(exc).__name__}：{exc}"
            with self._lock:
                self._pending_notices.append(message)
            return ReloadReport(
                applied=False,
                version=self.snapshot.version,
                errors=(message,),
                notices=(message,),
            )
        old_mcp_to_close: McpManager | None = None
        with self._lock:
            old_snapshot = self._snapshot
            old_mcp = self.mcp
            root_changed = new_snapshot.root != old_snapshot.root
            try:
                if root_changed:
                    # 工作区根变化：相对 cwd 与连接对象都属于旧工作区，直接换代新管理器
                    new_mcp: McpManager | None = None
                    if new_snapshot.mcp_servers:
                        new_mcp = McpManager(new_snapshot.mcp_servers, root=new_snapshot.root)
                        new_mcp.warm_up()
                    self._snapshot = new_snapshot
                    self.mcp = new_mcp
                    if old_mcp is not new_mcp:
                        old_mcp_to_close = old_mcp
                else:
                    if new_snapshot.mcp_servers:
                        if old_mcp is None:
                            new_mcp = McpManager(new_snapshot.mcp_servers, root=new_snapshot.root)
                            new_mcp.warm_up()
                            self.mcp = new_mcp
                        else:
                            old_mcp.reconcile(new_snapshot.mcp_servers)
                    elif old_mcp is not None:
                        old_mcp.reconcile(())
                    self._snapshot = new_snapshot
            except Exception as exc:
                # 协调失败：尽量把 MCP 恢复到旧快照配置，并保留旧快照不变
                if old_mcp is not None and not root_changed:
                    with contextlib.suppress(Exception):
                        old_mcp.reconcile(old_snapshot.mcp_servers)
                message = f"扩展重载协调 MCP 失败：{type(exc).__name__}：{exc}"
                self._pending_notices.append(message)
                return ReloadReport(
                    applied=False,
                    version=old_snapshot.version,
                    errors=(message,),
                    notices=(message,),
                )
            self._connecting_notified.clear()
            if new_snapshot.notices:
                self._pending_notices.extend(new_snapshot.notices)
        if old_mcp_to_close is not None:
            old_mcp_to_close.close()
        return ReloadReport(
            applied=True,
            version=new_version,
            notices=tuple(new_snapshot.notices),
        )

    async def prepare_turn(
        self,
        registry: ToolRegistry,
        notice: Notice,
        *,
        startup_grace_seconds: float = DEFAULT_STARTUP_GRACE_SECONDS,
    ) -> list[str]:
        """回合开始：报告新问题、注册插件工具与已就绪 MCP 工具，返回提示词片段。

        首轮最多等待 MCP 握手 ``startup_grace_seconds``，超时后不取消后台连接任务，
        直接开始请求模型；就绪的服务器在下一回合自动注册。
        """
        state = await self.prepare_turn_state(
            registry, notice, startup_grace_seconds=startup_grace_seconds
        )
        return state.notes

    async def prepare_turn_state(
        self,
        registry: ToolRegistry,
        notice: Notice,
        *,
        startup_grace_seconds: float = DEFAULT_STARTUP_GRACE_SECONDS,
    ) -> PreparedTurn:
        """与 ``prepare_turn`` 相同，但返回固定下来的快照供整回合（钩子/skill/说明）复用。

        等待 MCP 握手期间若发生热重载，会丢弃旧代际并重取最新快照，避免出现
        “本地工具/提示词来自 v1、MCP 工具/说明来自 v2” 的混代状态。
        """
        grace = max(0.0, startup_grace_seconds)
        last_attempt = MAX_PREPARE_RETRIES - 1
        for attempt in range(MAX_PREPARE_RETRIES):
            with self._lock:
                snapshot = self._snapshot
                mcp = self.mcp
            if mcp is not None:
                try:
                    await mcp.wait_ready(timeout=grace)
                except RuntimeError:
                    # 等待期间跨根重载可能关闭了旧管理器：有换代就重试，否则照常抛出
                    with self._lock:
                        changed = self._snapshot is not snapshot or self.mcp is not mcp
                    if not changed:
                        raise
            outgoing: list[str] = []
            with self._lock:
                if attempt < last_attempt and (
                    self._snapshot is not snapshot or self.mcp is not mcp
                ):
                    continue
                # 在锁内固定一组一致的快照与 MCP 视图（重载的交换也持同一把锁）
                snapshot = self._snapshot
                mcp = self.mcp
                outgoing = self.take_notices()
                for tool in snapshot.tools:
                    if registry.get(tool.name) is None:
                        registry.register(tool)
                plugin_notes = tuple(snapshot.prompt_notes)
                mcp_notes: dict[str, str] = {}
                mcp_catalog: tuple[dict[str, object], ...] = ()
                if mcp is not None:
                    for status in mcp.pending_failures():
                        outgoing.append(
                            f"MCP 服务器 {status.name} 连接失败：{status.error or '未知错误'}；"
                            "它的工具本次不可用（/mcp 查看，/mcp restart 重连）。"
                        )
                    connecting = mcp.connecting_names()
                    for name in connecting:
                        if name not in self._connecting_notified:
                            outgoing.append(
                                f"MCP 服务器 {name} 仍在后台连接，就绪后下一回合自动启用"
                            )
                            self._connecting_notified.add(name)
                    self._connecting_notified &= set(connecting)
                    for tool in mcp.registry_tools():
                        if registry.get(tool.name) is None:
                            registry.register(tool)
                    mcp_notes = dict(mcp.prompt_notes_by_server())
                    mcp_catalog = mcp.catalog_for_telemetry()
                result = PreparedTurn(
                    snapshot=snapshot,
                    plugin_notes=plugin_notes,
                    mcp_notes=mcp_notes,
                    mcp_catalog=mcp_catalog,
                )
            for message in outgoing:
                notice(message)
            return result
        raise AssertionError("unreachable")  # pragma: no cover  # 循环最后一项一定返回

    def plugin_prompt_notes(self) -> list[str]:
        """插件自身贡献的提示词片段（不含 MCP 服务器说明）。"""
        return list(self.snapshot.prompt_notes)

    def mcp_prompt_notes(self) -> dict[str, str]:
        """已就绪 MCP 服务器的使用说明，按服务器名索引（用于主/子代理按需裁剪）。"""
        with self._lock:
            mcp = self.mcp
        if mcp is None:
            return {}
        return mcp.prompt_notes_by_server()

    def mcp_catalog(self) -> tuple[dict[str, object], ...]:
        """已配置 MCP 服务器的暴露元信息（供遥测 context/snapshot 使用）。"""
        with self._lock:
            mcp = self.mcp
        if mcp is None:
            return ()
        return mcp.catalog_for_telemetry()

    def current_prompt_notes(self) -> list[str]:
        """不等待连接，返回此刻已知的提示词片段（插件说明 + 已就绪 MCP 服务器的说明）；预览用。"""
        with self._lock:
            snapshot = self._snapshot
            mcp = self.mcp
        notes = list(snapshot.prompt_notes)
        if mcp is not None:
            notes.extend(mcp.prompt_notes())
        return notes

    def close(self) -> None:
        with self._lock:
            mcp = self.mcp
        if mcp is not None:
            mcp.close()

    async def aclose(self) -> None:
        with self._lock:
            mcp = self.mcp
        if mcp is not None:
            await mcp.aclose()


def preview_registry(
    registry: ToolRegistry, extensions: ExtensionRuntime | None, settings: Settings | None = None
) -> ToolRegistry:
    """Preview already-ready tools using the same stable exposure profile, no network."""
    ready = (
        [t for t in extensions.mcp.registry_tools() if registry.get(t.name) is None]
        if extensions is not None and extensions.mcp is not None
        else []
    )
    merged = registry.fork(extra=ready) if ready else registry
    return discovery_registry(
        merged,
        defer_builtin=settings.defer_builtin_tools if settings is not None else False,
        defer_groups=(settings.deferred_tool_groups or None) if settings is not None else None,
        profile=settings.tool_exposure_profile if settings is not None else "full",
    )
