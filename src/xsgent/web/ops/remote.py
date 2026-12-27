"""Web remote 域操作（由 hub.py 拆分，Phase 4 / C5）。"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from xsgent.agent.session import (
    Session,
)
from xsgent.app.view.display import (
    close_in_background,
)
from xsgent.logs import get_logger
from xsgent.remote import active as remote_active
from xsgent.remote.bundle import (
    load_remote_platform,
    normalize_platform,
    save_remote_platform,
)
from xsgent.remote.client import PASSWORD_ENV, RemoteWorkspace
from xsgent.remote.protocol import RemotePlatformRequiredError
from xsgent.remote.target import RemoteTarget
from xsgent.terminal import ssh_config_hosts
from xsgent.web.hub_types import (
    Client,
    HubError,
    text_arg,
)
from xsgent.web.protocol import (
    OpRouter,
    RemoteBrowseRequest,
    RemoteCancelRequest,
    RemoteChooseRequest,
    RemoteConnectRequest,
    RemoteOffRequest,
    SshHostsRequest,
    SshHostsResponse,
    wire_args,
)

_log = get_logger(__name__)


async def handle_remote_browse(hub: Any, client: Client, req: RemoteBrowseRequest) -> Any:
    args = wire_args(req)
    del client
    workspace = hub.pending_remote or remote_active.active()
    if workspace is None:
        raise HubError("远程连接已断开，请重新连接")
    path_arg = text_arg(args, "path")
    if not path_arg and not workspace.is_windows_remote:
        path_arg = workspace.root_remote
    return await hub.browse_remote(workspace, path_arg)


async def handle_remote_cancel(hub: Any, client: Client, req: RemoteCancelRequest) -> Any:
    del client
    hub.drop_pending()


async def handle_remote_choose(hub: Any, client: Client, req: RemoteChooseRequest) -> Any:
    """选定远端工作区目录（新连接，或 /remote cd 更换目录）。"""
    args = wire_args(req)
    async with hub.remote_lock:
        hub.remote_conflict()
        pending, hub.pending_remote = hub.pending_remote, None
        workspace = pending or remote_active.active()
        if workspace is None:
            raise HubError("远程连接已断开，请重新连接")
        path = text_arg(args, "path")
        if workspace.format_remote_path(path) != workspace.root_remote:
            moved = workspace.moved(path)
            try:
                await hub.start_workspace(moved)
            finally:
                if pending is not None:
                    close_in_background(pending)
            workspace = moved
        return await hub.enter_remote(client, workspace, None, args)


async def handle_remote_connect(hub: Any, client: Client, req: RemoteConnectRequest) -> Any:
    """连接远端。带 session 时重新打开该远端会话；没指定目录时先返回目录列表供选择。"""
    args = wire_args(req)
    async with hub.remote_lock:
        hub.remote_conflict()
        session: Session | None = None
        if session_id := text_arg(args, "session"):
            loaded = hub.load_session(session_id)
            session = loaded if isinstance(loaded, Session) else None
            if session is None:
                raise HubError("这不是远程会话")
            if session.remote is None:
                raise HubError("这不是远程会话")
            target = RemoteTarget.at(session.remote, session.cwd)
        else:
            target = RemoteTarget.from_form(
                **{name: text_arg(args, name) for name in ("host", "user", "port", "path")}
            )
        password = text_arg(args, "password") or os.environ.get(PASSWORD_ENV)
        current = remote_active.active()
        loop = asyncio.get_running_loop()

        def progress(text: str) -> None:
            loop.call_soon_threadsafe(client.send, {"type": "progress", "text": text})

        explicit_platform = normalize_platform(text_arg(args, "platform"))
        effective_platform = explicit_platform or load_remote_platform(target.origin)
        if (
            session is not None
            and current is not None
            and current.target.origin == (session.remote)
        ):
            workspace = current.moved(session.cwd)  # 同一台机器：沿用已有凭据
        else:
            workspace = RemoteWorkspace(
                target,
                password=password,
                notice=progress,
                platform=effective_platform,
            )
        try:
            await hub.start_workspace(workspace, password=bool(password))
        except RemotePlatformRequiredError as exc:
            return {
                "choosePlatform": True,
                "host": exc.host or target.destination,
                "origin": exc.origin or target.origin,
                "message": str(exc),
            }
        if explicit_platform is not None:
            save_remote_platform(target.origin, explicit_platform)
        elif workspace.remote_os in ("linux", "macos", "windows"):
            save_remote_platform(target.origin, workspace.remote_os)  # type: ignore[arg-type]
        if (
            session is not None
            and workspace.root_remote != workspace.format_remote_path(session.cwd)
        ):
            close_in_background(workspace)
            raise HubError(f"会话目录 {session.cwd} 现在指向 {workspace.root_remote}，未打开")
        if session is None and target.path == "~":
            hub.drop_pending()
            hub.pending_remote = workspace
            return {"pick": await hub.browse_remote(workspace, workspace.root_remote)}
        return await hub.enter_remote(client, workspace, session, args)


async def handle_remote_off(hub: Any, client: Client, req: RemoteOffRequest) -> Any:
    """断开远端；正在看远端会话的浏览器回到本机会话。"""
    args = wire_args(req)
    async with hub.remote_lock:
        hub.remote_conflict()
        workspace = remote_active.active()
        current = hub.views.get(text_arg(args, "session"))
        remote_active.set_active(None)
        if workspace is not None:
            close_in_background(workspace)
        hub.drop_stale_views(client, text_arg(args, "session"))
        if current is not None and current.session.remote is None:
            return hub.show_view(client, current, args)
        return await hub.handle(
            client, "session.open", {"session": "", "leave": text_arg(args, "session")}
        )


async def handle_ssh_hosts(hub: Any, client: Client, req: SshHostsRequest) -> Any:
    del client
    return await asyncio.to_thread(ssh_config_hosts)


def register(router: OpRouter) -> None:
    router.register("remote.browse", RemoteBrowseRequest, None, handle_remote_browse)
    router.register("remote.cancel", RemoteCancelRequest, None, handle_remote_cancel)
    router.register("remote.choose", RemoteChooseRequest, None, handle_remote_choose)
    router.register("remote.connect", RemoteConnectRequest, None, handle_remote_connect)
    router.register("remote.off", RemoteOffRequest, None, handle_remote_off)
    router.register("ssh.hosts", SshHostsRequest, SshHostsResponse, handle_ssh_hosts)
