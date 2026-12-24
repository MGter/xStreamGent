"""C3 工作区后端契约：内核通过此协议访问远程工作区，不直接依赖 xsgent.remote 具体类。"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class WorkspaceTarget(Protocol):
    """工作区位置描述（例如 SSH 目标的显示文案）。"""

    def display(self) -> str:
        """返回给用户/模型展示的工作区描述文本。"""
        ...


@runtime_checkable
class WorkspaceBackend(Protocol):
    """远程工作区后端协议。

    ``xsgent.remote.client.RemoteWorkspace`` 在结构上实现本协议；
    本机工作区时 ``ToolRegistry.remote`` 为 ``None``。
    """

    @property
    def target(self) -> WorkspaceTarget: ...

    @property
    def root(self) -> Path: ...

    async def call(self, method: str, params: dict[str, Any] | None = None) -> Any: ...

    def call_sync(
        self, method: str, params: dict[str, Any] | None = None, timeout: float = ...
    ) -> Any: ...

    async def execute(self, name: str, arguments: str, policy: dict[str, Any] | None) -> str: ...

    def context_notes(self, *, environment: bool) -> dict[str, str | None]: ...

    def environment_note(self) -> str: ...
