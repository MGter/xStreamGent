"""当前进程的远程工作区（``--remote`` 或 ``/remote`` 连接后登记在这里），以及统一的注册表入口。

CLI / TUI 里所有“为当前工作区构建工具注册表”的地方都走 ``workspace_registry``：
root 是远程工作区时返回远程注册表，否则返回本地默认注册表：TUI 里远端会话与本地会话可以并存。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from xsgent.agent.sandbox_linux import SandboxProvider, select_sandbox_provider
from xsgent.agent.tools import ToolRegistry, build_default_registry

if TYPE_CHECKING:
    from xsgent.agent.session import Session
    from xsgent.config import WebSearchConfig
    from xsgent.remote.client import RemoteWorkspace

_active: RemoteWorkspace | None = None


def set_active(workspace: RemoteWorkspace | None) -> None:
    global _active
    _active = workspace


def active() -> RemoteWorkspace | None:
    return _active


def workspace_for(root: Path) -> RemoteWorkspace | None:
    """root 就是当前远程工作区的根时返回它；其他目录（包括远端根的子路径）都算本机。

    只认完全相等：远端根常是 /home/<user>，按前缀匹配会把本机同名主目录下的项目误当成远端。
    """
    return _active if _active is not None and root == _active.root else None


def origin_for(root: Path) -> str | None:
    """新会话要记录的来源机器（``ssh://user@host``）；本地工作区为 None。"""
    workspace = workspace_for(root)
    return workspace.target.origin if workspace is not None else None


def workspace_problem(session: Session) -> str | None:
    """会话的工作区现在能不能用；不能用时返回原因。

    会话记录了自己属于哪台机器：连着别的机器（或没连）时拒绝打开，
    本机与远端路径同名时也不会在错误的机器上执行。
    """
    root = Path(session.cwd)
    workspace = workspace_for(root if session.remote is not None else root.resolve())
    if session.remote is not None:
        if workspace is not None and workspace.target.origin == session.remote:
            return None
        target = f"{session.remote}{'' if session.cwd.startswith('/') else '/'}{session.cwd}"
        return f"该会话在远程工作区，请先连接：/remote {target}"
    if workspace is not None:
        return f"本机会话与当前远程工作区路径相同（{root}），请先 /remote off"
    return None if root.is_dir() else f"工作区不存在：{root}"


def workspace_root(local: Path) -> Path:
    """远程模式下工作区根是远端路径，否则是本地目录。"""
    return _active.root if _active is not None else local


def workspace_provider() -> SandboxProvider | None:
    """沙箱后端：远程模式下报告远端宿主使用的后端，否则探测本机。"""
    if _active is not None:
        from xsgent.remote.registry import RemoteSandboxInfo

        return RemoteSandboxInfo(_active.backend, _active.target.display())
    return select_sandbox_provider()


def workspace_registry(
    root: Path,
    *,
    command_timeout: float | None = None,
    confine_to_root: bool = True,
    provider: SandboxProvider | None = None,
    web_search: WebSearchConfig | None = None,
    additional_roots: tuple[Path, ...] = (),
    readonly_roots: tuple[Path, ...] = (),
) -> ToolRegistry:
    workspace = workspace_for(root)
    if workspace is not None:
        from xsgent.agent.web_search import register_web_tools
        from xsgent.remote.registry import build_remote_registry

        registry = build_remote_registry(workspace, confine_to_root=confine_to_root)
        register_web_tools(registry, web_search)
        return registry
    if command_timeout is not None:
        return build_default_registry(
            root,
            command_timeout=command_timeout,
            confine_to_root=confine_to_root,
            provider=provider,
            web_search=web_search,
            additional_roots=additional_roots,
            readonly_roots=readonly_roots,
        )
    return build_default_registry(
        root,
        confine_to_root=confine_to_root,
        provider=provider,
        web_search=web_search,
        additional_roots=additional_roots,
        readonly_roots=readonly_roots,
    )
