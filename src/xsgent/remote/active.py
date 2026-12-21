"""当前进程的远程工作区（``--remote`` 连接后登记在这里），以及统一的注册表入口。

CLI / TUI 里所有“为当前工作区构建工具注册表”的地方都走 ``workspace_registry``：
有远程工作区时返回远程注册表，否则返回本地默认注册表。
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from xsgent.agent.sandbox_linux import SandboxProvider, select_sandbox_provider
from xsgent.agent.tools import ToolRegistry, build_default_registry

if TYPE_CHECKING:
    from xsgent.remote.client import RemoteWorkspace

_active: RemoteWorkspace | None = None


def set_active(workspace: RemoteWorkspace | None) -> None:
    global _active
    _active = workspace


def active() -> RemoteWorkspace | None:
    return _active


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
    root: Path, *, confine_to_root: bool = True, provider: SandboxProvider | None = None
) -> ToolRegistry:
    if _active is not None:
        from xsgent.remote.registry import build_remote_registry

        return build_remote_registry(_active, confine_to_root=confine_to_root)
    return build_default_registry(root, confine_to_root=confine_to_root, provider=provider)
