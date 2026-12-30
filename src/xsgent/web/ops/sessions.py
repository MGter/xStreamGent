"""Web sessions 域操作（由 hub.py 拆分，Phase 4 / C5）。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import time
from pathlib import Path
from typing import Any

from xsgent import __version__, persona
from xsgent.agent.session import (
    SessionError,
    fork_cut,
    fork_session,
)
from xsgent.agent.telemetry import harness_fingerprint
from xsgent.app.preferences import (
    last_session,
    load_collapsed_workspaces,
    load_hidden_workspaces,
    load_known_workspaces,
    load_pinned_sessions,
    load_web_panels,
    load_workspace_order,
    merge_known_workspaces,
    merge_pinned_sessions,
    save_pinned_sessions,
    save_settings,
    save_web_panel,
    set_session_pinned,
)
from xsgent.app.settings import fresh_settings
from xsgent.app.settings_cas import run_settings_cas_transaction
from xsgent.app.view.display import (
    shorten_path,
)
from xsgent.app.view.keymap import ACTIONS, load_keymap
from xsgent.app.view.slash_menu import SLASH_COMMAND_DESCRIPTIONS
from xsgent.logs import get_logger
from xsgent.remote.active import (
    origin_for,
    workspace_for,
)
from xsgent.remote.target import RemoteTarget
from xsgent.web.hub_types import (
    Client,
    HubError,
    text_arg,
)
from xsgent.web.protocol import (
    FeedbackResponse,
    HelloRequest,
    OkResponse,
    OpRouter,
    PanelsSaveRequest,
    SessionArchiveRequest,
    SessionCloseRequest,
    SessionDeleteRequest,
    SessionFeedbackRequest,
    SessionForkRequest,
    SessionNewRequest,
    SessionOpenRequest,
    SessionPinRequest,
    SessionPinResponse,
    SessionPrefetchRequest,
    SessionRenameRequest,
    SessionsListRequest,
    SessionsListResponse,
    SessionsReorderPinnedRequest,
    SessionsReorderPinnedResponse,
    SessionSuggestRequest,
    wire_args,
)

_log = get_logger(__name__)


def _iter_first_party_static_files(static_dir: Path) -> list[Path]:
    """收集第一方静态资源文件（含嵌套 skins/avatars/variants，排除 vendor 与隐藏项）。"""
    files: list[Path] = []
    seen: set[Path] = set()

    def _add(candidate: Path) -> None:
        if candidate in seen or candidate.name.startswith("."):
            return
        try:
            if candidate.is_symlink() or not candidate.is_file():
                return
        except OSError:
            return
        seen.add(candidate)
        files.append(candidate)

    for top_name in ("index.html", "icon.svg", "cat.png", "user-slate.png"):
        _add(static_dir / top_name)
    with contextlib.suppress(OSError):
        for css in static_dir.glob("*.css"):
            _add(css)
    for sub_dir, pattern in (("js", "*.js"), ("variants", "*.css")):
        root = static_dir / sub_dir
        if root.is_dir() and not root.is_symlink() and not root.is_junction():
            with contextlib.suppress(OSError):
                for item in root.glob(pattern):
                    _add(item)
    for nested_name in ("skins", "avatars"):
        nested_root = static_dir / nested_name
        if not nested_root.is_dir() or nested_root.is_symlink() or nested_root.is_junction():
            continue
        stack = [nested_root]
        while stack:
            current = stack.pop()
            try:
                entries = list(current.iterdir())
            except OSError:
                continue
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if entry.is_symlink() or entry.is_junction():
                        continue
                    if entry.is_dir():
                        stack.append(entry)
                    elif entry.is_file():
                        _add(entry)
                except OSError:
                    continue
    files.sort(key=lambda p: p.relative_to(static_dir).as_posix())
    return files


def compute_static_asset_version(static_dir: Path | None = None) -> str:
    """计算第一方静态资源版本摘要（覆盖增删改与嵌套预设目录，不读取 XSGENT_HOME/presets）。"""
    root = static_dir or (Path(__file__).resolve().parents[1] / "static")
    if not root.is_dir():
        return "0"
    digest = hashlib.sha256()
    count = 0
    for asset in _iter_first_party_static_files(root):
        try:
            data = asset.read_bytes()
        except OSError:
            continue
        rel = asset.relative_to(root).as_posix()
        digest.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(data).digest())
        count += 1
    if count == 0:
        return "0"
    return digest.hexdigest()[:16]


async def handle_hello(hub: Any, client: Client, req: HelloRequest) -> Any:
    del client
    asset_version = await asyncio.to_thread(compute_static_asset_version)
    from xsgent.app.update_lifecycle import detect_install_info, read_maintenance_state

    install_info = await asyncio.to_thread(detect_install_info)
    maintenance = await asyncio.to_thread(read_maintenance_state)
    return {
        "version": __version__,
        "installMode": install_info.install_mode,
        "updateSupported": install_info.update_supported,
        "maintenanceMode": maintenance.active,
        "gitSha": harness_fingerprint().get("harness_git_sha") or "",
        "assetVersion": asset_version,
        "root": str(hub.root),
        "home": str(Path.home()),
        "userName": hub.settings.user_name,
        "keys": load_keymap(),
        "actions": [{"id": a.id, "label": a.label, "description": a.description} for a in ACTIONS],
        "commands": [
            {"name": name, "usage": usage, "description": text}
            for name, (usage, text) in SLASH_COMMAND_DESCRIPTIONS.items()
        ],
        "collapsed": sorted(load_collapsed_workspaces()),
        "workspaceOrder": load_workspace_order(),
        "knownWorkspaces": load_known_workspaces(),
        "hiddenWorkspaces": sorted(load_hidden_workspaces()),
        "pinnedSessions": load_pinned_sessions(),
        "avatars": persona.avatar_urls(),
        "sessionPanels": load_web_panels(),
    }


async def handle_panels_save(hub: Any, client: Client, req: PanelsSaveRequest) -> Any:
    """持久化指定会话的右侧面板布局。"""
    args = wire_args(req)
    del client
    session_id = text_arg(args, "session").strip()
    if not session_id:
        raise HubError("参数 session 不能为空")
    open_val = args.get("open")
    if not isinstance(open_val, bool):
        raise HubError("参数 open 必须是布尔值")
    layout = args.get("layout")
    if (
        not isinstance(layout, dict)
        or "root" not in layout
        or not isinstance(layout.get("panes"), list)
    ):
        raise HubError("参数 layout 必须包含 root 与 panes 列表")
    if hub.store.is_deleted(session_id):
        raise HubError("会话已删除")
    await asyncio.to_thread(save_web_panel, session_id, {"open": open_val, "layout": layout})
    return {"ok": True}


async def handle_session_archive(hub: Any, client: Client, req: SessionArchiveRequest) -> Any:
    args = wire_args(req)
    del client
    view = hub.views.get(text_arg(args, "session"))
    if view is not None and view.running:
        raise HubError("会话正在运行，结束后再归档")
    session = hub.load_session(text_arg(args, "session"))
    session.set_archived(bool(args.get("archived", True)))
    if session.archived and view is not None:
        hub.cancel_suggestions(view)
    if not session.archived:
        hub.remember_workspace(session.cwd, remote=session.remote, unhide=True)
    hub.synced(session)


async def handle_session_delete(hub: Any, client: Client, req: SessionDeleteRequest) -> Any:
    del client
    if not req.confirmed:
        raise HubError("必须确认永久删除会话")
    hub.delete_session(req.session)
    return {"ok": True}


async def handle_session_close(hub: Any, client: Client, req: SessionCloseRequest) -> Any:
    """页面上最后一个看这个会话的面板关掉了：停止推送它的事件。"""
    args = wire_args(req)
    if hub.leave_session(client, text_arg(args, "session")):
        hub.changed()


async def handle_session_feedback(hub: Any, client: Client, req: SessionFeedbackRequest) -> Any:
    """对某条助手回答点赞（up）/ 点踩（down）/ 取消（空串），持久化进会话日志。"""
    args = wire_args(req)
    del client
    view = await hub.ensure_view(args)
    item = view.renderer.find(text_arg(args, "item"))
    if item is None or item.kind != "assistant":
        raise HubError("只能对助手的回答进行评价")
    index = hub.message_index(view.session, item)
    raw_index = view.session.raw_index_for(index) if index is not None else None
    if raw_index is None:
        raise HubError("这条回复还没写完或已不在历史里，稍后再评价")
    rating = text_arg(args, "rating")
    if rating not in ("up", "down", ""):
        raise HubError("评价参数不合法")
    model = view.session.model or hub.settings.model
    view.session.set_feedback(raw_index, rating, model=model)
    if rating:
        item.data["feedback"] = rating
    else:
        item.data.pop("feedback", None)
    item.data["ratable"] = True
    view.renderer.update_item(item)
    hub.synced(view.session)
    return {"item": item.id, "rating": rating}


async def handle_session_fork(hub: Any, client: Client, req: SessionForkRequest) -> Any:
    """从某条消息分支：助手消息保留到它为止；用户消息保留到它之前，原文交回输入框。"""
    args = wire_args(req)
    view = await hub.ensure_view(args)
    item = view.renderer.find(text_arg(args, "item"))
    index = hub.message_index(view.session, item) if item is not None else None
    if item is None or index is None:
        raise HubError("这条回复还没写完或已不在历史里，稍后再分支")
    is_user = item.kind == "user"
    upto = index if is_user else fork_cut(view.session.messages, index)
    fork = fork_session(view.session, upto, cwd=view.root)
    hub.remember_workspace(fork.cwd, remote=fork.remote, unhide=True)
    snapshot = hub.show_view(client, await hub.open_view(fork.id), args, list_changed=True)
    return {**snapshot, "draft": item.data["text"].strip() if is_user else ""}


async def handle_session_new(hub: Any, client: Client, req: SessionNewRequest) -> Any:
    """新建会话；不给 cwd 时沿用 args.session（发起的面板正在看的会话）的工作区。"""
    args = wire_args(req)
    cwd = text_arg(args, "cwd")
    current = hub.views.get(text_arg(args, "session"))
    root = current.root if current is not None else hub.root
    if cwd:
        root = Path(cwd).expanduser()
        if not root.is_absolute() or not root.is_dir():
            raise HubError(f"目录不存在：{cwd}")
        root = root.resolve()
        if workspace_for(root) is not None:
            raise HubError(f"本机目录与当前远程工作区路径相同（{root}），请先断开远程")
    elif workspace_for(root) is None and not root.is_dir():
        raise HubError(f"工作区不存在：{root}")
    session = hub.create_session(root)
    hub.remember_workspace(session.cwd, remote=session.remote, unhide=True)
    return hub.show_view(client, await hub.open_view(session.id), args, list_changed=True)


async def handle_session_open(hub: Any, client: Client, req: SessionOpenRequest) -> Any:
    """打开会话并开始接收它的事件；不带 id 时恢复本目录上次的会话，没有就新建。"""
    args = wire_args(req)
    session_id = text_arg(args, "session")
    created = False
    if not session_id:
        session = await asyncio.to_thread(last_session, hub.store, hub.root)
        if session is None:
            with contextlib.suppress(SessionError):
                row = await asyncio.to_thread(
                    hub.store.latest, hub.root, remote=origin_for(hub.root)
                )
                session_id = row.id
        session_id = session.id if session is not None else session_id
        if not session_id:
            session_id = hub.create_session(hub.root).id
            created = True

    raw_known = args.get("knownVersion")
    known_version = (
        raw_known if isinstance(raw_known, int) and not isinstance(raw_known, bool) else None
    )

    # 冷打开快路径：View 尚未装配但 SQLite 快照新鲜，先亚毫秒返回快照并在后台装配 View
    if not created and session_id not in hub.views:
        disk_snap = hub.try_disk_snapshot(session_id)
        if disk_snap is not None:
            client.sessions.add(session_id)
            discarded = False
            leave = args.get("leave")
            if isinstance(leave, str) and leave and leave != session_id:
                discarded = hub.leave_session(client, leave)
            hub.prune_views()
            if discarded:
                hub.changed()
            hub.spawn(hub.open_view(session_id, cache_snapshot=False), f"hydrate-{session_id}")
            if known_version is not None and disk_snap.get("version") == known_version:
                return {
                    "unchanged": True,
                    "version": disk_snap.get("version", 1),
                    "streamRev": disk_snap.get("streamRev", 0),
                    "meta": disk_snap["meta"],
                    "status": disk_snap["status"],
                    "approvals": disk_snap.get("approvals", []),
                    "asks": disk_snap.get("asks", []),
                    "subagents": disk_snap.get("subagents", []),
                }
            return disk_snap

    view = await hub.open_view(session_id)
    return hub.show_view(client, view, args, list_changed=created, known_version=known_version)


async def handle_session_pin(hub: Any, client: Client, req: SessionPinRequest) -> Any:
    """置顶或取消置顶指定会话；新置顶项放到末尾并广播最新置顶顺序。"""
    args = wire_args(req)
    del client
    session_id = text_arg(args, "session").strip()
    if not session_id:
        raise HubError("参数 session 不能为空")
    pinned = bool(args.get("pinned", True))
    if pinned:
        session = hub.load_session(session_id)
        if session.archived:
            raise HubError("已归档会话无法置顶，请先恢复")
    updated, changed = set_session_pinned(session_id, pinned)
    if changed:
        hub.broadcast({"type": "pinnedSessions", "pinned": updated})
    return updated


async def handle_session_prefetch(hub: Any, client: Client, req: SessionPrefetchRequest) -> Any:
    """悬停预取会话快照：在后台预热服务端 View 并返回快照，不订阅事件也不改当前视图。"""
    args = wire_args(req)
    del client
    session_id = text_arg(args, "session").strip()
    if not session_id:
        raise HubError("参数 session 不能为空")
    raw_known = args.get("knownVersion")
    known_version = (
        raw_known if isinstance(raw_known, int) and not isinstance(raw_known, bool) else None
    )
    if session_id not in hub.views:
        disk_snap = hub.try_disk_snapshot(session_id)
        if disk_snap is not None:
            hub.spawn(hub.open_view(session_id, cache_snapshot=False), f"hydrate-{session_id}")
            if known_version is not None and disk_snap.get("version") == known_version:
                return {
                    "unchanged": True,
                    "version": disk_snap.get("version", 1),
                    "streamRev": disk_snap.get("streamRev", 0),
                    "meta": disk_snap["meta"],
                    "status": disk_snap["status"],
                    "approvals": disk_snap.get("approvals", []),
                    "asks": disk_snap.get("asks", []),
                    "subagents": disk_snap.get("subagents", []),
                }
            return disk_snap
    view = await hub.open_view(session_id)
    view.last_active = time.monotonic()
    hub.prune_views()
    if known_version is not None and known_version == view.version:
        return hub.unchanged_snapshot(view)
    return hub.snapshot(view)


async def handle_session_rename(hub: Any, client: Client, req: SessionRenameRequest) -> Any:
    args = wire_args(req)
    del client
    session = hub.load_session(text_arg(args, "session"))
    session.set_title(text_arg(args, "title"))
    hub.synced(session)


async def handle_session_suggest(hub: Any, client: Client, req: SessionSuggestRequest) -> Any:
    """切换下一问建议开关：scope=session（本会话覆盖/跟随全局）或 scope=global（永久全局）。"""
    args = wire_args(req)
    del client
    scope = text_arg(args, "scope") or "session"
    if scope not in ("session", "global"):
        raise HubError("下一问建议作用域只能是 session 或 global")
    enabled = args.get("enabled")
    if scope == "global":
        if not isinstance(enabled, bool):
            raise HubError("全局开关必须为布尔值")

        # Single-field compatibility path: reload the latest persisted values under
        # the same lock before rewriting the preference file.
        def write():
            base, live = fresh_settings(hub.base)
            new = live.model_copy(update={"suggest_next": enabled})
            save_settings(base, new)
            return base, new

        from xsgent.web.ops.settings import settings_lock

        async with settings_lock(hub):
            try:
                written, _ = await asyncio.to_thread(run_settings_cas_transaction, write)
            except ValueError as exc:
                raise HubError(
                    str(exc), code=getattr(exc, "code", "SETTINGS_WRITE_FAILED")
                ) from exc
            assert written is not None
            hub.base, hub.settings = written
            for item in hub.views.values():
                if not hub.suggest_enabled(item):
                    hub.cancel_suggestions(item)
                hub.publish(item, {"type": "meta", "meta": hub.meta_payload(item)})
            view = hub.views.get(text_arg(args, "session"))
            if view is not None:
                return {"suggest": hub.meta_payload(view)["suggest"]}
            return {"suggest": {"enabled": enabled, "global": enabled, "override": None}}
    if enabled is not None and not isinstance(enabled, bool):
        raise HubError("会话开关必须为布尔值或 null")
    view = await hub.ensure_view(args)
    if view.session.set_suggest_next(enabled):
        hub.synced(view.session)
    if not hub.suggest_enabled(view):
        hub.cancel_suggestions(view)
    meta = hub.meta_payload(view)
    hub.publish(view, {"type": "meta", "meta": meta})
    return {"suggest": meta["suggest"]}


async def handle_sessions_list(hub: Any, client: Client, req: SessionsListRequest) -> Any:
    del client
    task = hub.sessions_list_task
    if task is None or task.done():
        task = asyncio.create_task(
            asyncio.to_thread(
                hub.store.list_sessions,
                include_archived=True,
                include_temp=hub.is_temp_workspace(hub.root),
            )
        )
        hub.sessions_list_task = task
    try:
        rows = await task
    finally:
        if hub.sessions_list_task is task and task.done():
            hub.sessions_list_task = None
    result: list[dict[str, Any]] = []
    discovered: list[dict[str, str | None]] = []
    for row in rows:
        view = hub.views.get(row.id)
        remote = RemoteTarget.parse(row.remote).destination if row.remote is not None else None
        place = row.cwd if remote else shorten_path(Path(row.cwd), max_chars=40)
        if remote is not None or not hub.is_temp_workspace(Path(row.cwd)):
            discovered.append({"workspace": row.workspace_key, "place": place, "remote": remote})
        last_run = row.last_run_at
        if view is not None and view.last_run_at is not None:
            last_run = max(last_run or 0.0, view.last_run_at)
        result.append(
            {
                "id": row.id,
                "title": (view.session.title if view is not None else row.title) or row.id[-8:],
                "updated": row.modified_at,
                "lastRun": last_run,
                "workspace": row.workspace_key,
                "place": place,
                "remote": remote,
                "archived": row.archived,
                "badge": view.badge() if view is not None else None,
                "live": view.live_payload() if view is not None else None,
            }
        )
    if discovered:
        known, changed = merge_known_workspaces(discovered)
        if changed:
            hub.broadcast(
                {
                    "type": "workspaces",
                    "known": known,
                    "hidden": sorted(load_hidden_workspaces()),
                }
            )
    return result


async def handle_sessions_reorder_pinned(
    hub: Any, client: Client, req: SessionsReorderPinnedRequest
) -> Any:
    """更新置顶会话顺序；未显示的置顶项留在原槽位。"""
    args = wire_args(req)
    del client
    raw = args.get("order")
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise HubError("无效的置顶会话顺序")
    saved = merge_pinned_sessions(load_pinned_sessions(), raw)
    save_pinned_sessions(saved)
    hub.broadcast({"type": "pinnedSessions", "pinned": saved})
    return saved


def register(router: OpRouter) -> None:
    router.register("hello", HelloRequest, None, handle_hello)
    router.register("panels.save", PanelsSaveRequest, OkResponse, handle_panels_save)
    router.register("session.archive", SessionArchiveRequest, None, handle_session_archive)
    router.register("session.delete", SessionDeleteRequest, OkResponse, handle_session_delete)
    router.register("session.close", SessionCloseRequest, None, handle_session_close)
    router.register(
        "session.feedback", SessionFeedbackRequest, FeedbackResponse, handle_session_feedback
    )
    router.register("session.fork", SessionForkRequest, None, handle_session_fork)
    router.register("session.new", SessionNewRequest, None, handle_session_new)
    router.register("session.open", SessionOpenRequest, None, handle_session_open)
    router.register("session.pin", SessionPinRequest, SessionPinResponse, handle_session_pin)
    router.register("session.prefetch", SessionPrefetchRequest, None, handle_session_prefetch)
    router.register("session.rename", SessionRenameRequest, None, handle_session_rename)
    router.register("session.suggest", SessionSuggestRequest, None, handle_session_suggest)
    router.register(
        "sessions.list", SessionsListRequest, SessionsListResponse, handle_sessions_list
    )
    router.register(
        "sessions.reorder_pinned",
        SessionsReorderPinnedRequest,
        SessionsReorderPinnedResponse,
        handle_sessions_reorder_pinned,
    )
