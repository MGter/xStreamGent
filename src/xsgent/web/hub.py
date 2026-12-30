"""Web 界面的会话中枢：会话、回合、审批、面板数据与远程工作区。

与 TUI 的 ``XsgentApp`` 对应，但没有“当前会话”：每个浏览器各看各的会话，回合在后台任务里跑，
关掉网页不影响。回合、斜杠命令、审批语义全部复用 CLI/TUI 已有实现。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import time
import uuid
from collections.abc import Callable, Coroutine, Sequence
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel, SecretStr, ValidationError

from xsgent import model_catalog, persona
from xsgent.agent import suggest
from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.ask import AskRequest, AskResponse
from xsgent.agent.choices import (
    DIRECTION_ORDER,
    DIRECTIONS,
    direction_label,
    record_user_choice,
)
from xsgent.agent.loop import AgentError
from xsgent.agent.permissions import (
    PRESETS,
    SandboxMode,
    confines_to_workspace,
    describe_network_enforcement,
)
from xsgent.agent.recovery import recover_interrupted_session
from xsgent.agent.sandbox_linux import SandboxProvider
from xsgent.agent.session import (
    ExternalChange,
    Session,
    SessionBusyError,
    SessionError,
    SessionStore,
    is_temp_workspace,
)
from xsgent.agent.stats import build_metrics_snapshot, is_main_usage_sample
from xsgent.app import commands, downloads
from xsgent.app import providers as provider_service
from xsgent.app import scheduler as sched
from xsgent.app.inbox import InboxState, InboxStore, max_staged_seq
from xsgent.app.preferences import (
    delete_web_panel,
    load_hidden_workspaces,
    load_tui_settings,
    merge_known_workspaces,
    set_session_pinned,
    set_workspace_hidden,
)
from xsgent.app.turns import (
    EFFORT_LABELS,
    effective_effort,
    format_child_permission_notice,
    handle_goal_command,
    handle_slash_command,
    instruction_cleaning,
    model_with_effort,
    preview_notes,
    print_permission_warning,
    remote_status_text,
    sandbox_backend_text,
    skill_command,
    swarm_command,
    swarm_kwargs,
    system_prompt_preview,
)
from xsgent.app.turns import (
    run_agent_turn as _run_agent_turn,  # 保留此名以兼容 tests/test_web.py 的 monkeypatch
)
from xsgent.app.view.branch_names import branch_names, model_label
from xsgent.app.view.display import (
    close_in_background,
    format_count,
    shorten_path,
    subagent_state,
)
from xsgent.app.view.formatting import prettify_arguments, write_file_change
from xsgent.attachments import (
    Attachment,
    attachment_display_dict,
    extract_message_parts,
)
from xsgent.config import (
    API_KINDS,
    DEFAULT_PROVIDER_ID,
    ProviderConfig,
    Settings,
    default_provider,
    find_model_price,
    model_display,
    resolve_model,
    xsgent_home,
)
from xsgent.extensions.runtime import ExtensionRuntime, preview_registry
from xsgent.llm import LLMError, ToolCall, is_model_configured
from xsgent.logs import get_logger, preview
from xsgent.remote import active as remote_active
from xsgent.remote.active import (
    origin_for,
    workspace_for,
    workspace_problem,
    workspace_registry,
)
from xsgent.remote.client import RemoteWorkspace
from xsgent.remote.protocol import RemoteError
from xsgent.remote.registry import RemoteSandboxInfo
from xsgent.remote.target import RemoteTarget
from xsgent.status import StatusPhase
from xsgent.terminal import parse_ssh_destination
from xsgent.web.hub_types import Client as _HubClientBase
from xsgent.web.hub_types import (
    HubError,
    PendingApproval,
    PendingAsk,
    QueuedInput,
    StagedMessage,
    View,
    text_arg,
)
from xsgent.web.hub_types import infer_subagent_phase_kind as _infer_subagent_phase_kind
from xsgent.web.hub_types import subagent_parent_and_depth as _subagent_parent_and_depth
from xsgent.web.network import WebNetworkPolicy
from xsgent.web.ops import build_router
from xsgent.web.protocol import (
    dump_response,
    format_validation_error,
)
from xsgent.web.read_cache import SingleflightCache
from xsgent.web.snapshot_cache import WebSnapshotCache
from xsgent.web.transcript import Item, WebRenderer, replay_items

_log = get_logger(__name__)

_MAX_IDLE_VIEWS = 48  # 没人看的空闲会话最多在内存里保留几个
_MAX_CLIENT_QUEUE = 5000  # 浏览器跟不上时断开它，重连后拿完整快照
_SUBAGENT_POLL_SECONDS = 0.5
_EXTERNAL_POLL_SECONDS = 2.0  # 检查会话是否被别处（TUI / 命令行）写过的间隔
_ARGS_MAX_CHARS = 100_000
_PREWARM_SESSION_COUNT = 10  # 启动后后台静默预热的最近会话数
_MAX_REQUEST_ID_LEN = 128


class Client(_HubClientBase):
    """hub.py 侧 Client：沿用模块级 _MAX_CLIENT_QUEUE，兼容测试 monkeypatch。"""

    def send(self, event: dict[str, Any]) -> None:
        if self._dropped:
            return
        if self.queue.qsize() > _MAX_CLIENT_QUEUE:
            self._dropped = True
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(None)
            return
        self.queue.put_nowait(event)


_text = text_arg


def _extension_root_key(root: Any) -> Path | None:
    """扩展缓存用的工作区键：规范化为 resolve 后的路径，非法/非路径对象返回 None。"""
    if not isinstance(root, (str, os.PathLike)):
        return None
    try:
        return Path(root).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


class Hub:
    """所有浏览器共享的状态；方法都在同一个事件循环里调用。"""

    runtime_bind_hosts: tuple[str, ...] = ()
    runtime_port: int = 0
    network_policy: WebNetworkPolicy | None = None
    request_restart: Callable[[], None] | None = None

    def __init__(
        self,
        *,
        settings: Settings,
        root: Path,
        store: SessionStore,
        provider: SandboxProvider | None = None,
        extensions: ExtensionRuntime | None = None,
    ) -> None:
        self.base = settings
        self.settings = load_tui_settings(settings)
        self.root = root
        self.store = store
        self.views: dict[str, View] = {}
        self.read_cache = SingleflightCache(max_entries=64)
        self.clients: set[Client] = set()
        self._provider = provider
        self._extensions = extensions
        self._extensions_by_root: dict[Path, tuple[ExtensionRuntime | None, Settings]] = {}
        default_key = _extension_root_key(root)
        if extensions is not None and default_key is not None:
            # 默认根沿用构造注入的扩展运行时（测试可注入假实现）
            self._extensions_by_root[default_key] = (extensions, self.settings)
        self._tasks: set[asyncio.Task[Any]] = set()
        self._update_workers: set[asyncio.Task[Any]] = set()
        self.update_service: Any = None
        self._closing = False
        self._started = False
        self.update_control: Any = None
        self._pending_remote: RemoteWorkspace | None = None  # 已连上、还没选工作区
        self._remote_lock = asyncio.Lock()
        self.schedules, self._schedules_sig, _ = sched.read_schedules_snapshot()
        self._running_schedules: set[str] = set()
        # request_id 贯穿持久化收件箱、队列迁移及实际回合，不能以入队当作成功。
        self._schedule_inputs: dict[str, tuple[str, float, asyncio.Future[tuple[str, str]]]] = {}
        self._schedule_active_inputs: dict[str, str] = {}
        self._sessions_list_task: asyncio.Task[list[Any]] | None = None
        self._git_status_inflight: dict[tuple[str, bool], asyncio.Task[dict[str, Any]]] = {}
        self._branch_tree_inflight: dict[
            tuple[str, bool, int, int], asyncio.Task[dict[str, Any]]
        ] = {}
        self._open_inflight: dict[str, asyncio.Task[View]] = {}
        self._interactive_opens = 0
        self._last_task_status_sig: dict[str, tuple[Any, ...]] = {}
        self._snapshot_cache = WebSnapshotCache(store.directory)
        self._inbox = InboxStore(store.directory)
        self.router = build_router()
        self._registry = self.router.ops

    # ---- 生命周期与事件 -------------------------------------------------------------

    def _on_freeze_change(self, session_id: str, payload: dict[str, Any]) -> None:
        del payload
        view = self.views.get(session_id)
        if view is None:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.call_soon_threadsafe(
                self._publish, view, {"type": "meta", "meta": self._meta(view)}
            )
        except RuntimeError:
            pass

    def start(self) -> None:
        from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

        if self._started or self._closing:
            return
        self._started = True
        self._recover_schedule_status()
        DEFAULT_FREEZE_REGISTRY.add_listener(self._on_freeze_change)
        self._spawn(self._watch_subagents(), "subagents")
        self._spawn(self._watch_external(), "external")
        self._spawn(self._watch_schedules(), "schedules")
        self._spawn(model_catalog.refresh_in_background(self.settings), "models")
        self._spawn(self._prewarm_sessions(), "prewarm")

    def _snapshot_settings_sig(self) -> str:
        """影响快照展示结果的全局设置签名（切换默认模型/思考档位/定价/下一问建议后自动失效旧缓存）。"""
        # Hash only the non-secret settings consumed by snapshots. A profile
        # edit or a price change with the same number of rows is a new revision.
        projection = self.settings.model_dump(
            mode="json",
            include={
                "model",
                "reasoning_effort",
                "max_context_tokens",
                "max_context_tokens_explicit",
                "context_ratio_profile",
                "model_context_profiles",
                "pricing",
                "suggest_next",
                "privacy_proxy",
            },
        )
        return hashlib.sha256(
            json.dumps(projection, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

    def _suggest_enabled(self, view: View) -> bool:
        """本会话实际生效的下一问建议开关（优先会话覆盖，否则跟随全局设置）。"""
        return suggest.suggestions_enabled(self.settings, view.session)

    def _cache_view_snapshot(self, view: View) -> None:
        """把非空本机空闲会话的快照异步写入 SQLite，供下次冷重启秒开。"""
        session = view.session
        if (
            self._closing
            or session.remote is not None
            or session.path is None
            or not session.messages
            or view.busy
            or view.approvals
            or view.asks
        ):
            return
        try:
            fp = self.store.fingerprint(session.id)
        except (SessionError, OSError):
            return
        if fp is None:
            return
        snap = self._snapshot(view)
        snap.pop("privacyEvents", None)  # live counters are not part of disk snapshot cache
        sig = self._snapshot_settings_sig()
        self._spawn(
            _owned_thread(
                self._snapshot_cache.put,
                session.id,
                mtime_ns=fp.mtime_ns,
                size=fp.size,
                ino=fp.ino,
                manifest_mtime_ns=fp.manifest_mtime_ns,
                manifest_size=fp.manifest_size,
                manifest_ino=fp.manifest_ino,
                settings_sig=sig,
                snapshot=snap,
            ),
            f"snap-cache-{session.id}",
        )

    async def _prewarm_sessions(self) -> None:
        """启动后错峰预热会话摘要索引与最近若干会话缓存，让首次点击也能秒开。"""
        await asyncio.sleep(0.35)
        try:
            rows = await asyncio.to_thread(
                self.store.list_sessions,
                include_archived=True,
                include_temp=is_temp_workspace(self.root),
            )
            for row in rows[:_PREWARM_SESSION_COUNT]:
                while self._interactive_opens > 0:
                    await asyncio.sleep(0.05)
                if row.archived or row.id in self.views:
                    continue
                with contextlib.suppress(SessionError, OSError):
                    await asyncio.to_thread(self.store.load, row.id)
                await asyncio.sleep(0.03)
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.debug("后台预热会话缓存失败", exc_info=True)

    @property
    def closing(self) -> bool:
        return self._closing

    def begin_shutdown(self) -> None:
        """先关闭输入和自动续跑入口，再取消、等待拥有资源的任务。"""
        self._closing = True
        self.read_cache.stop_admission()

    async def aclose(self) -> None:
        from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

        self.begin_shutdown()
        DEFAULT_FREEZE_REGISTRY.remove_listener(self._on_freeze_change)
        for view in list(self.views.values()):
            view.queue.clear()
            view.queued_item_ids.clear()
            if view.task is not None and not view.task.done():
                view.session.request_cancel("shutdown", "shutdown")
        tasks = set(self._tasks)
        tasks.update(self._open_inflight.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        update_workers = set(self._update_workers)
        if update_workers:
            await asyncio.gather(*update_workers, return_exceptions=True)
        await self.read_cache.aclose()
        self._snapshot_cache.close()
        self._inbox.close()
        runtimes = self._cached_extensions()
        self._extensions_by_root.clear()
        for runtime in runtimes:
            await runtime.aclose()
        for workspace in (self._pending_remote, remote_active.active()):
            if workspace is not None:
                await asyncio.to_thread(workspace.close)
        remote_active.set_active(None)

    def _spawn(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        if self._closing:
            coro.close()
            raise HubError("服务正在停止，请稍后重试")
        task = asyncio.create_task(coro, name=f"xsgent-web-{name}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def run_update_worker(
        self, name: str, fn: Callable[..., Any], /, *args: Any, **kwargs: Any
    ) -> Any:
        """在 hub 托管的 shielded 任务中执行写类更新 RPC，防止 WS 断连提前释放排空栅栏。"""
        if self._closing:
            raise HubError("服务正在停止，请稍后重试")
        worker: asyncio.Task[Any] = asyncio.create_task(
            asyncio.to_thread(fn, *args, **kwargs),
            name=f"xsgent-web-update-{name}",
        )
        self._update_workers.add(worker)

        def _cleanup(done: asyncio.Task[Any]) -> None:
            self._update_workers.discard(done)
            if not done.cancelled():
                done.exception()

        worker.add_done_callback(_cleanup)
        return await asyncio.shield(worker)

    async def handle(self, client: Client, op: str, args: dict[str, Any]) -> Any:
        """统一入口：查 OpRouter -> Pydantic 校验请求 -> 调域处理器 -> 序列化响应。"""
        if self._closing:
            raise HubError("服务正在停止，请稍后重试")
        control = self.update_control
        if control and control.enabled:
            if not control.allow_rpc(op):
                raise HubError("正在安全更新，请稍后再试。")
            control.rpc_inflight += 1
            try:
                return await self._handle_registered(client, op, args)
            finally:
                control.rpc_inflight -= 1
        return await self._handle_registered(client, op, args)

    async def _handle_registered(self, client: Client, op: str, args: dict[str, Any]) -> Any:
        registration = self._registry.get(op)
        if registration is None:
            raise HubError(f"未知操作：{op}")
        try:
            parsed = registration.req_model.model_validate(args)
        except ValidationError as exc:
            raise HubError(format_validation_error(exc)) from exc
        result = await registration.handler(self, client, parsed)
        if isinstance(result, BaseModel):
            return dump_response(result)
        if registration.resp_model is not None:
            try:
                validated = registration.resp_model.model_validate(result)
            except ValidationError as exc:
                _log.error("操作 %s 响应不符合协议：%s", op, exc)
                raise HubError(f"操作 {op} 响应格式不符合协议") from exc
            return dump_response(validated)
        return result

    def broadcast(self, event: dict[str, Any]) -> None:
        for client in self.clients:
            client.send(event)

    def _publish(self, view: View, event: dict[str, Any]) -> None:
        if event.get("type") in ("item", "delta"):
            view.stream_rev += 1
            payload = {**event, "rev": view.stream_rev, "session": view.session.id}
        else:
            payload = {**event, "session": view.session.id}
        for client in self.clients:
            if view.session.id in client.sessions:
                client.send(payload)

    def _viewed(self, view: View) -> bool:
        return any(view.session.id in client.sessions for client in self.clients)

    def _toast(self, text: str, level: str = "info") -> None:
        self.broadcast({"type": "toast", "text": text, "level": level})

    def _workspace_entry(
        self, cwd: str | Path, *, remote: str | None = None
    ) -> dict[str, str | None] | None:
        """构造用于持久化展示的项目工作区条目；本机临时目录（/tmp 等）不登记。"""
        if remote is not None:
            cwd_str = str(cwd)
            dest = RemoteTarget.parse(remote).destination
            return {"workspace": f"{remote}{cwd_str}", "place": cwd_str, "remote": dest}
        path = Path(cwd)
        resolved = path.resolve()
        if is_temp_workspace(resolved):
            return None
        return {
            "workspace": str(resolved),
            "place": shorten_path(resolved, max_chars=40),
            "remote": None,
        }

    def _remember_workspace(
        self,
        cwd: str | Path,
        *,
        remote: str | None = None,
        unhide: bool = False,
    ) -> None:
        """登记使用过的项目工作区；unhide=True 时若此前被隐藏则自动恢复并广播。"""
        entry = self._workspace_entry(cwd, remote=remote)
        if entry is None:
            return
        known, known_changed = merge_known_workspaces([entry])
        hidden_changed = False
        hidden: set[str] | None = None
        if unhide:
            hidden, hidden_changed = set_workspace_hidden(str(entry["workspace"]), False)
        if known_changed or hidden_changed:
            hidden_list = sorted(hidden if hidden is not None else load_hidden_workspaces())
            self.broadcast({"type": "workspaces", "known": known, "hidden": hidden_list})

    def _changed(self, view: View | None = None) -> None:
        """会话列表（标题、状态标记）可能变了；view 的状态栏与统计面板一并刷新。"""
        if view is not None:
            self._publish(view, {"type": "meta", "meta": self._meta(view)})
            self._publish(view, {"type": "metrics", "metrics": self._metrics_payload(view)})
        self.broadcast({"type": "sessions"})

    # ---- 会话 ----------------------------------------------------------------------

    def _provider_for(self, root: Path) -> SandboxProvider | None:
        workspace = workspace_for(root)
        if workspace is not None:
            return RemoteSandboxInfo(workspace.backend, workspace.target.display())
        return self._provider

    def _extension_for_key(self, key: Path) -> ExtensionRuntime | None:
        """按根取扩展运行时；设置变化时重载旧运行时以作废旧配置。"""
        settings = self.settings
        cached = self._extensions_by_root.get(key)
        if cached is not None:
            runtime, cached_settings = cached
            if cached_settings == settings:
                return runtime
            if runtime is not None:
                reload = getattr(runtime, "reload", None)
                if callable(reload):
                    reload(settings, key)
                self._extensions_by_root[key] = (runtime, settings)
                return runtime
            if not settings.plugins and not settings.mcp_servers:
                self._extensions_by_root[key] = (None, settings)
                return None
        runtime = ExtensionRuntime.create(settings, key)
        self._extensions_by_root[key] = (runtime, settings)
        return runtime

    def extensions_for(self, root: Any) -> ExtensionRuntime | None:
        """按 resolve 后的工作区根缓存扩展运行时；同一根复用同一实例。"""
        key = _extension_root_key(root)
        if key is None:
            return None
        if workspace_for(Path(root)) is not None:
            return None  # 远程工作区禁用本地项目插件
        return self._extension_for_key(key)

    def extensions_for_view(self, view: Any) -> ExtensionRuntime | None:
        """当前会话视图对应的扩展运行时；远程会话不启用本地项目插件。"""
        session = getattr(view, "session", None)
        remote = getattr(session, "remote", None) if session is not None else None
        if isinstance(remote, str):
            return None
        return self.extensions_for(getattr(view, "root", None))

    def refresh_extensions(self) -> None:
        """设置变更后按新配置刷新已缓存的扩展，丢弃旧配置快照。"""
        for key in list(self._extensions_by_root):
            self._extension_for_key(key)

    def _cached_extensions(self) -> list[ExtensionRuntime]:
        runtimes: list[ExtensionRuntime] = []
        seen: set[int] = set()
        for runtime, _ in self._extensions_by_root.values():
            if runtime is not None and id(runtime) not in seen:
                seen.add(id(runtime))
                runtimes.append(runtime)
        if self._extensions is not None and id(self._extensions) not in seen:
            runtimes.append(self._extensions)
        return runtimes

    def _new_view(
        self,
        session: Session,
        root: Path,
        *,
        prebuilt_items: list[Item] | None = None,
        suppress_publish: bool = False,
    ) -> tuple[View, list[bool]]:
        holder: list[View] = []
        publishing = [not suppress_publish]

        def on_usage_updated() -> None:
            if not holder or not publishing[0]:
                return
            current = holder[0]
            self._publish(current, {"type": "meta", "meta": self._meta(current)})
            self._publish(current, {"type": "metrics", "metrics": self._metrics_payload(current)})

        def on_transcript_changed() -> None:
            if holder:
                holder[0].bump_version()

        def emit(event: dict[str, Any]) -> None:
            if holder and publishing[0]:
                self._publish(holder[0], event)

        renderer = WebRenderer(
            session,
            emit,
            on_usage_updated=on_usage_updated,
            on_transcript_changed=on_transcript_changed,
        )
        view = View(session, root, renderer, version=0)
        holder.append(view)
        renderer.replay(session, prebuilt=prebuilt_items)
        view.synced_size = view.file_size()
        self.views[session.id] = view
        return view, publishing

    def _view(self, args: dict[str, Any]) -> View:
        view = self.views.get(_text(args, "session"))
        if view is None:
            raise HubError("会话还没打开，请刷新页面")
        return view

    def _forget_deleted(self, session_id: str) -> None:
        self.views.pop(session_id, None)
        self.read_cache.invalidate_prefix("audit:")
        for client in self.clients:
            client.sessions.discard(session_id)
            client.send(
                {"type": "closed", "session": session_id, "text": "会话已删除", "deleted": True}
            )
        self._changed()

    def delete_session(self, session_id: str) -> None:
        from xsgent.agent.background import JOBS

        view = self.views.get(session_id)
        if session_id in self._open_inflight or (
            view is not None
            and (
                view.busy
                or view.active_inbox_item
                or view.interjections
                or (view.suggest_task is not None and not view.suggest_task.done())
            )
        ):
            raise HubError("会话正在运行、等待输入或装载中，请先处理后再删除")
        if any(
            job.session_id == session_id and job.returncode is None for job in JOBS.jobs.values()
        ):
            raise HubError("会话有运行中的后台任务")
        if self._inbox.blocks_session_deletion(session_id):
            raise HubError("会话存在待处理收件箱消息或无法核查收件箱，请先处理")
        with sched.schedules_lock():
            tasks, _, valid = sched.read_schedules_snapshot()
            if not valid:
                raise HubError("无法核查定时任务绑定，暂不删除")
            if any(task.session_id == session_id for task in tasks):
                raise HubError("会话绑定了定时任务，请先解除绑定")
            try:
                self.store.delete_session(session_id)
            finally:
                if self.store.is_deleted(session_id):
                    self._forget_deleted(session_id)
        self._inbox.delete_session(session_id)
        self._snapshot_cache.delete(session_id)
        pinned, _ = set_session_pinned(session_id, False)
        self.broadcast({"type": "pinnedSessions", "pinned": pinned})
        delete_web_panel(session_id)

    async def get_view(self, session_id: str) -> View | None:
        """获取已打开会话的 View；若正处于冷快照异步装配阶段则等待装配完成。"""
        if session_id and self.store.is_deleted(session_id):
            return None
        view = self.views.get(session_id)
        if view is not None:
            return view
        inflight = self._open_inflight.get(session_id)
        if inflight is not None:
            with contextlib.suppress(HubError, SessionError, OSError):
                return await inflight
        return self.views.get(session_id)

    async def _ensure_view(self, args: dict[str, Any]) -> View:
        """取已打开会话；若命中磁盘快照快路径正异步装配 View，则顺滑等待装配完成。"""
        view = await self.get_view(_text(args, "session"))
        if view is None:
            raise HubError("会话还没打开，请刷新页面")
        return view

    def _loaded(self, session_id: str) -> Session:
        if self.store.is_deleted(session_id):
            raise HubError("会话已删除")
        view = self.views.get(session_id)
        return view.session if view is not None else self.store.load(session_id)

    async def _open(self, session_id: str, *, cache_snapshot: bool = True) -> View:
        if self.store.is_deleted(session_id):
            raise HubError("会话已删除")
        view = self.views.get(session_id)
        if view is not None:
            if not view.busy and view.file_size() > view.session.synced_offset:
                # TUI 等其他进程写过这个会话：原地同步，否则会接着旧历史往下说
                change = await asyncio.to_thread(view.session.sync_external)
                if change is not None:
                    self._apply_external(view, change)
            return view

        inflight = self._open_inflight.get(session_id)
        if inflight is not None:
            return await inflight

        async def _load_and_build() -> View:
            def _load_bundle() -> tuple[Session, list[Item], list[Any]]:
                loaded = self.store.load(session_id)
                recovered: list[Any] = []
                if loaded.remote is None and loaded.depth == 0:
                    # 用同一把租约覆盖重放和队列降级，不能只在恢复前探测锁是否空闲。
                    with (
                        contextlib.suppress(SessionBusyError),
                        self.store.acquire_lease(loaded, activity="恢复收件箱"),
                    ):
                        loaded.sync_external()
                        report = recover_interrupted_session(
                            loaded, persist=True, check_lease=False
                        )
                        recovered = self._inbox.recover_to_staged(
                            loaded.id, interrupted_claim=report.interrupted_claim
                        )
                return loaded, WebRenderer.build_replay_items(loaded), recovered

            session, prebuilt, recovered = await _owned_thread(_load_bundle)
            if self.store.is_deleted(session_id):
                raise HubError("会话已删除")
            problem = workspace_problem(session)
            if problem is not None:
                extra = {}
                if session.remote is not None:
                    extra = {"remote": session.remote, "session": session.id, "cwd": session.cwd}
                raise HubError(problem, **extra)
            existing = self.views.get(session_id)  # 等待期间可能已被另一个浏览器打开
            if existing is not None:
                return existing
            root = Path(session.cwd)
            created_view, publishing = self._new_view(
                session,
                root if session.remote else root.resolve(),
                prebuilt_items=prebuilt,
                suppress_publish=True,
            )
            items = await _owned_thread(
                self._inbox.list_items,
                session.id,
                states=[InboxState.STAGED],
            )
            if items:
                # 仅恢复为待确认暂存，绝不自动启动执行；recovered 条目标记徽标隔离自动发送
                created_view.staged = [
                    StagedMessage(
                        id=item.id,
                        text=item.text,
                        attachments=item.attachments,
                        origin=item.origin,
                        note=item.note,
                        request_id=item.request_id,
                    )
                    for item in items
                ]
                created_view.staged_seq = max(
                    created_view.staged_seq, max_staged_seq(created_view.staged)
                )
            try:
                if session.messages:
                    print_permission_warning(
                        session.permission,
                        created_view.renderer,
                        self._provider_for(created_view.root),
                        show_backend=False,
                        auto_review_enabled=self.settings.auto_review.enabled,
                    )
                    if cache_snapshot:
                        self._cache_view_snapshot(created_view)
                else:
                    await self._mount_system_prompt(created_view)
            finally:
                publishing[0] = True
            if recovered:
                created_view.renderer.warning(
                    f"检测到上次回合中断/未完成遗留的 {len(recovered)} 条消息，"
                    "已放入暂存区并标记为已从中断恢复，请手动确认发送或丢弃。"
                )
            return created_view

        task = asyncio.create_task(_load_and_build())
        self._open_inflight[session_id] = task
        self._interactive_opens += 1
        try:
            return await task
        finally:
            self._interactive_opens = max(0, self._interactive_opens - 1)
            if self._open_inflight.get(session_id) is task:
                self._open_inflight.pop(session_id, None)

    def _create(self, root: Path) -> Session:
        remote_ws = workspace_for(root)
        session = self.store.create(
            root,
            remote=origin_for(root),
            cwd_text=remote_ws.root_remote if remote_ws is not None else None,
        )
        session.set_names(user_name=self.settings.user_name, agent_name=self.settings.agent_name)
        return session

    async def _mount_system_prompt(self, view: View) -> None:
        """新会话开头挂一条折叠的系统提示词；失败不影响会话。"""
        try:
            text = await asyncio.to_thread(
                system_prompt_preview,
                self.settings,
                view.session,
                view.root,
                self._provider_for(view.root),
                self.extensions_for_view(view),
            )
        except Exception as exc:
            _log.warning("系统提示词预览失败：%s", exc)
            return
        view.renderer.info(text, folded=True)

    def _discard_if_blank(self, view: View) -> bool:
        """离开一个什么都没输入过的会话时把它删掉（还有别的浏览器在看、或在忙的保留）。"""
        if view.busy or self._viewed(view) or not self.store.discard_if_blank(view.session):
            return False
        self._cancel_suggestions(view)
        self._inbox.delete_session(view.session.id)
        self.views.pop(view.session.id, None)
        return True

    def _prune(self) -> None:
        idle = [
            view
            for view in self.views.values()
            if not view.busy and not view.unread and not self._viewed(view)
        ]
        idle.sort(key=lambda view: view.last_active)
        for view in idle[: max(0, len(idle) - _MAX_IDLE_VIEWS)]:
            self._cancel_suggestions(view)
            del self.views[view.session.id]

    def _metrics_payload(
        self,
        view: View,
        *,
        system_prompt: str | None = None,
        tool_schemas: list[Any] | None = None,
    ) -> dict[str, Any]:
        session = view.session
        model_name = session.model or self.settings.model
        budget, _ = model_catalog.effective_context_budget(self.settings, model_name)
        if system_prompt is None and tool_schemas is None:
            stats = session.stats
            cache_key = (
                len(session.messages),
                len(session.usage_history),
                session.compaction_count,
                session.usage,
                session.subagent_usage,
                model_name,
                budget,
                self._snapshot_settings_sig(),
                getattr(stats, "requests", 0) if stats is not None else 0,
                len(getattr(stats, "tools", ())) if stats is not None else 0,
                len(getattr(stats, "cache_breaks", ())) if stats is not None else 0,
                getattr(stats, "deduplicated_reads", 0) if stats is not None else 0,
            )
            cached = view.metrics_cache
            if cached is not None and cached[0] == cache_key:
                return cached[1]
            payload = build_metrics_snapshot(
                session,
                max_context_tokens=budget,
                price=find_model_price(self.settings, model_name),
                pricing=self.settings.pricing,
            )
            view.metrics_cache = (cache_key, payload)
            return payload
        return build_metrics_snapshot(
            session,
            max_context_tokens=budget,
            system_prompt=system_prompt,
            tool_schemas=tool_schemas,
            price=find_model_price(self.settings, model_name),
            pricing=self.settings.pricing,
        )

    def _compute_context_inputs(self, view: View) -> tuple[str, list[Any]]:
        from xsgent.agent.branch import branch_tool_schemas
        from xsgent.agent.loop import compose_system_prompt
        from xsgent.agent.scheduler import schedule_tool_schema
        from xsgent.agent.sleep_tool import sleep_tool_schema
        from xsgent.agent.todo import todo_tool_schema

        session = view.session
        extensions = self.extensions_for_view(view)
        registry = workspace_registry(
            view.root,
            confine_to_root=confines_to_workspace(session.permission),
            provider=self._provider_for(view.root),
            web_search=self.settings.web_search,
            additional_roots=self.settings.additional_dirs,
        )
        notes, can_delegate = preview_notes(self.settings, session, view.root, registry, extensions)
        prompt = compose_system_prompt(
            session,
            registry,
            extension_notes=notes,
            can_delegate=can_delegate,
            instruction_cleaning=instruction_cleaning(
                self.settings, session.model or self.settings.model
            ),
        )
        visible = preview_registry(registry, extensions, self.settings)
        escalation = session.permission.sandbox is not SandboxMode.DANGER_FULL_ACCESS
        schemas: list[Any] = [
            *visible.schemas(include_escalation=escalation),
            todo_tool_schema(),
            sleep_tool_schema(),
        ]
        if session.depth == 0:
            schemas.append(schedule_tool_schema())
        if can_delegate:
            schemas.extend(
                branch_tool_schemas(
                    "trunk" if session.depth == 0 else "branch",
                    depth=session.depth,
                    max_branch_depth=self.settings.max_branch_depth,
                )
            )
        return prompt, schemas

    def _meta(self, view: View) -> dict[str, Any]:
        session, permission = view.session, view.session.permission
        remote = workspace_for(view.root)
        from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

        freeze_snap = DEFAULT_FREEZE_REGISTRY.snapshot(session.id)
        goal = session.goal
        level = {
            SandboxMode.READ_ONLY: "read",
            SandboxMode.DANGER_FULL_ACCESS: "danger",
        }.get(permission.sandbox, "write" if permission.preset_name != "custom" else "custom")
        history = session.usage_history
        latest_rate = next(
            (s.tok_per_s for s in reversed(history) if s.tok_per_s is not None), None
        )
        cache_rate = session.usage.cache_hit_rate
        model_name = session.model or self.settings.model
        effort_value = effective_effort(self.settings, session)
        effort_key = effort_value or "auto"
        budget, _ = model_catalog.effective_context_budget(self.settings, model_name)
        last_main_prompt = next(
            (
                s.prompt_tokens
                for s in reversed(history)
                if s.prompt_tokens > 0 and is_main_usage_sample(s)
            ),
            0,
        )
        if last_main_prompt > 0:
            ctx_used = last_main_prompt
            ctx_estimated = False
        else:
            est_key = (len(session.messages), session.compaction_count)
            cached_est = view.ctx_estimate_cache
            if cached_est is not None and cached_est[0] == est_key:
                ctx_used = cached_est[1]
            else:
                from xsgent.agent.context import estimate_messages_tokens

                ctx_used = estimate_messages_tokens(session.messages) if session.messages else 0
                view.ctx_estimate_cache = (est_key, ctx_used)
            ctx_estimated = True
        ctx_ratio = round(ctx_used / budget, 4) if budget > 0 else 0.0
        _backend = (
            remote.backend
            if remote is not None
            else (self._provider.describe() if self._provider is not None else None)
        )
        net_view = describe_network_enforcement(permission, _backend)
        return {
            "id": session.id,
            "archived": session.archived,
            "title": session.title,
            "model": model_with_effort(model_display(self.settings, model_name), effort_value),
            "modelTarget": model_name,
            "modelConfigured": is_model_configured(self.settings, model_name),
            "modelProvider": resolve_model(self.settings, model_name).provider.id,
            "vision": model_catalog.model_supports_vision(self.settings, model_name),
            "effort": {
                "current": effort_key,
                "override": session.reasoning_effort,
                "label": EFFORT_LABELS.get(effort_key, effort_key),
            },
            "permission": {
                "preset": permission.preset_name,
                "label": permission.describe(),
                "level": level,
                "strict": permission.strict_isolation,
                "requestedNetwork": net_view.requested_network,
                "effectiveNetwork": net_view.effective_network,
                "networkSummary": net_view.summary,
            },
            "usage": format_count(session.usage.total_tokens),
            "activeSec": round(session.harness_active_ms / 1000.0, 2),
            "context": {
                "used": ctx_used,
                "max": budget,
                "ratio": ctx_ratio,
                "estimated": ctx_estimated,
                "label": f"{format_count(ctx_used)}/{format_count(budget)}",
            },
            "metrics": {
                "tokens": session.usage.total_tokens,
                "cacheRate": round(cache_rate, 4)
                if cache_rate is not None and session.usage.prompt_tokens > 0
                else None,
                "tokPerSec": round(latest_rate, 1) if latest_rate is not None else None,
                "requests": len(history),
            },
            "root": remote.root_remote if remote is not None else str(view.root),
            "workspace": (
                f"{session.remote}{'' if session.cwd.startswith('/') else '/'}{session.cwd}"
                if session.remote is not None
                else str(view.root)
            ),
            "place": (
                remote.root_remote if remote is not None else shorten_path(view.root, max_chars=48)
            ),
            "remote": remote.target.destination if remote is not None else None,
            "sandbox": sandbox_backend_text(self._provider_for(view.root)),
            "messages": len(session.messages),
            "userName": session.user_name,
            "agentName": session.agent_name,
            "goal": None
            if goal is None
            else {
                "status": goal.status.value,
                "text": goal.objective,
                "detail": f"{goal.rounds}/{self.settings.goal_max_rounds} 轮 · 用量 "
                f"{format_count(session.goal_tokens_used)}"
                + (f"/{format_count(goal.token_budget)}" if goal.token_budget is not None else ""),
            },
            "privacyEnabled": self.settings.privacy_proxy.enabled,
            "running": view.running,
            "state": view.state,
            "frozen": bool(freeze_snap.get("frozen", False)),
            "freezeReason": str(freeze_snap.get("reason") or ""),
            "frozenChildren": int(freeze_snap.get("frozen_children") or 0),
            "trackedPids": int(freeze_snap.get("tracked_pids") or 0),
            "queued": len(view.queue),
            "queuedItems": [
                item.display_text() if isinstance(item, QueuedInput) else item
                for item in view.queue
            ],
            "queuePaused": view.queue_paused,
            "staged": [item.payload() for item in view.staged],
            "suggestions": view.suggestions,
            "suggestionItems": view.suggestion_items,
            "suggesting": view.suggest_task is not None,
            "suggest": {
                "enabled": self._suggest_enabled(view),
                "global": self.settings.suggest_next,
                "override": view.session.suggest_next,
            },
        }

    def _items_payload(self, view: View) -> list[dict[str, Any]]:
        if view.items_payload_cache is None:
            view.items_payload_cache = [item.payload() for item in view.renderer.items]
        return view.items_payload_cache

    def _snapshot(self, view: View) -> dict[str, Any]:
        return {
            "version": view.version,
            "streamRev": view.stream_rev,
            "meta": self._meta(view),
            "privacyEnabled": self.settings.privacy_proxy.enabled,
            "privacyEvents": view.renderer.privacy_events(),
            "items": self._items_payload(view),
            "status": view.renderer.status_payload(),
            "approvals": [pending.payload for pending in view.approvals],
            "asks": [pending.payload for pending in view.asks],
            "subagents": self._subagent_rows(view),
            "metrics": self._metrics_payload(view),
        }

    def _unchanged_snapshot(self, view: View) -> dict[str, Any]:
        """客户端已缓存相同版本的消息条目时只回轻量元数据与运行态，跳过全量 items 与统计序列。"""
        return {
            "unchanged": True,
            "version": view.version,
            "streamRev": view.stream_rev,
            "meta": self._meta(view),
            "privacyEnabled": self.settings.privacy_proxy.enabled,
            "privacyEvents": view.renderer.privacy_events(),
            "status": view.renderer.status_payload(),
            "approvals": [pending.payload for pending in view.approvals],
            "asks": [pending.payload for pending in view.asks],
            "subagents": self._subagent_rows(view),
        }

    def _identity_payload(self) -> dict[str, Any]:
        return {
            "userName": self.settings.user_name,
            "agentName": self.settings.agent_name,
            "userProfile": persona.read_text(persona.user_profile_path()),
            "soul": persona.read_text(persona.soul_path()),
            "userEnv": persona.identity_env_override("user_name"),
            "agentEnv": persona.identity_env_override("agent_name"),
            "maxChars": persona.MAX_PERSONA_CHARS,
        }

    def _try_disk_snapshot(self, session_id: str) -> dict[str, Any] | None:
        """冷打开时尝试直接从 SQLite 命中本机已编译快照（亚毫秒级），未命中返回 None。"""
        try:
            fp = self.store.fingerprint(session_id)
        except (SessionError, OSError):
            return None
        if fp is None:
            return None
        cached = self._snapshot_cache.get(
            session_id,
            mtime_ns=fp.mtime_ns,
            size=fp.size,
            ino=fp.ino,
            manifest_mtime_ns=fp.manifest_mtime_ns,
            manifest_size=fp.manifest_size,
            manifest_ino=fp.manifest_ino,
            settings_sig=self._snapshot_settings_sig(),
        )
        if cached is None or self._inbox.has_unsettled(session_id):
            return None
        meta = cached.get("meta")
        if not isinstance(meta, dict) or meta.get("remote") is not None:
            return None
        root_str = meta.get("root")
        if not isinstance(root_str, str) or not Path(root_str).is_dir():
            return None
        snapshot = {
            **cached,
            "streamRev": int(cached.get("streamRev") or 0),
            "privacyEnabled": self.settings.privacy_proxy.enabled,
            "privacyEvents": [],
        }
        staged_summary = self._inbox.list_staged_summaries(session_id)
        snapshot["meta"] = {**meta, "staged": staged_summary}
        return snapshot

    def _show(
        self,
        client: Client,
        view: View,
        args: dict[str, Any] | None = None,
        *,
        list_changed: bool = False,
        known_version: int | None = None,
    ) -> dict[str, Any]:
        """让 client 开始接收 view 的事件并返回快照。

        ``args["leave"]`` 是发起操作的面板原来看的会话：页面上没有别的面板再看它时才会带上，
        这里停止推送，空白会话顺手删掉。普通切会话不改列表内容，不再广播 sessions 触发全量重扫。
        """
        if self.store.is_deleted(view.session.id):
            raise HubError("会话已删除")
        client.sessions.add(view.session.id)
        discarded = False
        leave = (args or {}).get("leave")
        if isinstance(leave, str) and leave and leave != view.session.id:
            discarded = self._leave(client, leave)
        view.last_active = time.monotonic()
        had_unread = view.unread
        if view.unread:
            view.unread = False
        self._prune()
        if list_changed or discarded or had_unread:
            self._changed()
        snapshot = (
            self._unchanged_snapshot(view)
            if known_version is not None and known_version == view.version
            else self._snapshot(view)
        )
        if had_unread:
            return {**snapshot, "wasUnread": True}
        return snapshot

    def _leave(self, client: Client, session_id: str) -> bool:
        client.sessions.discard(session_id)
        previous = self.views.get(session_id)
        if previous is not None:
            if not self._viewed(previous):
                self._cancel_suggestions(previous)
            return self._discard_if_blank(previous)
        return False

    def disconnect_client(self, client: Client) -> None:
        """Drop only suggestions for sessions without any remaining client."""
        self.clients.discard(client)
        for session_id in client.sessions:
            previous = self.views.get(session_id)
            if previous is not None and not self._viewed(previous):
                self._cancel_suggestions(previous)

    def _synced(self, session: Session) -> None:
        view = self.views.get(session.id)
        if view is not None:
            view.synced_size = view.file_size()
        self._changed(view)

    @staticmethod
    def _message_index(session: Session, item: Item) -> int | None:
        messages = session.messages
        if item.message is not None:
            return next((i for i, m in enumerate(messages) if m is item.message), None)
        wanted = str(item.data.get("text", "")).strip()
        for index in range(len(messages) - 1, -1, -1):
            data = cast(dict[str, Any], messages[index])
            content = data.get("content")
            same_role = data.get("role") == item.kind
            if not same_role:
                continue
            if item.kind == "user":
                plain, _ = extract_message_parts(content)
                if plain.strip() == wanted:
                    return index
            elif isinstance(content, str) and content.strip() == wanted:
                return index
        return None

    # ---- 输入与回合 -----------------------------------------------------------------

    def _persist_staged(self, view: View) -> None:
        self._inbox.save_staged(view.session.id, view.staged)

    def _enqueue(
        self,
        view: View,
        item: str | QueuedInput,
        *,
        request_id: str = "",
    ) -> str:
        """把一条输入追加到内存队列并同步写入持久化收件箱。"""
        if isinstance(item, QueuedInput):
            text, attachments = item.text, item.attachments
        else:
            text, attachments = item, ()
        inbox_item = self._inbox.enqueue(
            view.session.id,
            text=text,
            attachments=attachments,
            request_id=request_id,
        )
        view.queue.append(item)
        view.queued_item_ids.append(inbox_item.id)
        return inbox_item.id

    def _prepend_queue(self, view: View, texts: Sequence[str]) -> None:
        """把插话按原顺序放回队列头部，并同步写入持久化收件箱。"""
        for text in reversed(list(texts)):
            inbox_item = self._inbox.enqueue(view.session.id, text=text)
            view.queue.appendleft(text)
            view.queued_item_ids.appendleft(inbox_item.id)

    def _pop_queue(self, view: View) -> tuple[str | QueuedInput, str, str]:
        """弹出队首输入并标记对应持久化条目为 claimed；返回 (输入, 收件箱条目 id, request_id)。"""
        if not view.queue:
            return "", "", ""
        item = view.queue.popleft()
        item_id = view.queued_item_ids.popleft() if view.queued_item_ids else ""
        request_id = ""
        if item_id:
            claimed = self._inbox.claim_item(view.session.id, item_id)
            if claimed is not None:
                request_id = claimed.request_id
        return item, item_id, request_id

    def _clear_queue(self, view: View) -> None:
        """清空队列并删除对应未消费的持久化排队条目。"""
        requests = {
            item.id: item.request_id
            for item in self._inbox.list_items(view.session.id, states=[InboxState.QUEUED])
        }
        for item_id in view.queued_item_ids:
            self._inbox.remove(view.session.id, item_id)
            self._settle_schedule_input(requests.get(item_id, ""), "cancelled", view.session.id)
        view.queue.clear()
        view.queued_item_ids.clear()

    @staticmethod
    def _first_auto_staged_index(view: View) -> int | None:
        """仅自动发送用户暂存的条目；恢复条（origin=recovered）必须由用户手动确认。"""
        for index, item in enumerate(view.staged):
            if item.origin != "recovered":
                return index
        return None

    @staticmethod
    def _cancel_queue_note(view: View) -> str:
        if view.queue_paused:
            return "正在取消当前回合，消息已排入暂停队列"
        return "正在取消当前回合，消息已排入下一回合队列"

    async def _dispatch_input(
        self,
        view: View,
        args: dict[str, Any],
        text: str,
        attachment_tuple: tuple[Attachment, ...],
        *,
        request_id: str = "",
    ) -> dict[str, Any]:
        if self.store.is_deleted(view.session.id):
            raise HubError("会话已删除")
        self._remember_workspace(view.session.cwd, remote=view.session.remote, unhide=True)
        command, _, argument = text.partition(" ")
        argument = argument.strip()
        canonical = commands.resolve(command) if text and not attachment_tuple else None
        if canonical == "/ssh":
            if argument not in ("", "local"):
                parse_ssh_destination(argument)
            return {"ui": "ssh", "target": argument}
        if canonical == "/remote":
            return await self._remote_input(view, argument)
        if canonical == "/download":
            target, listing = await asyncio.to_thread(
                downloads.choose, view.root, view.session.messages, argument
            )
            if target is None:
                view.renderer.info(listing)
                return {}
            return {"ui": "download", "path": target}
        if canonical == "/config":
            return {"ui": "config"}
        if canonical == "/theme":
            name = argument.lower()
            if name not in ("", "dark", "light", "深色", "浅色"):
                view.renderer.error("Web 只有深色与浅色两套配色：用法 /theme [dark|light]")
                return {}
            return {"ui": "theme", "name": name}
        if canonical == "/copy":
            number = 1
            if argument:
                if not argument.isdecimal() or int(argument) < 1:
                    view.renderer.error("用法：/copy [N]（N 为正整数，默认 1）")
                    return {}
                number = int(argument)
            texts = commands.assistant_texts(view.session)
            if number > len(texts):
                view.renderer.warning(f"没有第 {number} 条助手回答（当前会话共 {len(texts)} 条）。")
                return {}
            chosen = texts[number - 1]
            view.renderer.info(f"已复制最近第 {number} 条助手回答（{len(chosen)} 字符）。")
            return {"ui": "copy", "text": chosen}
        if canonical == "/exit":
            view.renderer.info(
                "Web 服务在后台运行，直接关闭网页即可；停止服务请到启动它的终端按 Ctrl+C。"
            )
            return {}
        if view.running and canonical == "/permission" and argument in PRESETS:
            self._switch_permission(view, argument)  # 排队的话整个回合仍按旧权限跑
        elif view.running and canonical == "/effort":
            self._switch_effort(view, argument)  # 立即更新思考强度，下一次模型请求即生效
        elif view.running and (attachment_tuple or not text.startswith("/")):
            mode = _text(args, "mode", "stage")
            if mode == "inject":
                if attachment_tuple:
                    self._enqueue(
                        view,
                        QueuedInput(text, attachment_tuple),
                        request_id=request_id,
                    )
                    if view.cancelling:
                        if not view.queue_paused:
                            view.pending_after_cancel = True
                        note = self._cancel_queue_note(view)
                    else:
                        note = f"带附件的消息暂不支持直接插话，已排队（第 {len(view.queue)} 条）"
                    view.renderer.aside(note)
                    self._changed(view)
                else:
                    self._inject_or_queue(view, text, request_id=request_id)
            elif mode == "stage":
                item = self._stage_message(view, text, attachment_tuple, request_id=request_id)
                return {"staged": item.payload()}
            else:
                raise HubError(f"不支持的发送模式：{mode}")
        elif view.running:
            self._enqueue(view, text, request_id=request_id)
            view.renderer.aside(f"已排队（第 {len(view.queue)} 条），当前回合结束后执行：{text}")
            self._changed(view)
        else:
            raw_choice_meta = (
                args.get("choiceMeta") if "choiceMeta" in args else args.get("choice_meta")
            )
            choice_meta = raw_choice_meta if isinstance(raw_choice_meta, dict) else None
            self._start_input(
                view,
                text,
                attachments=attachment_tuple,
                request_id=request_id,
                choice_meta=choice_meta,
            )
        return {}

    def _stage_message(
        self,
        view: View,
        text: str,
        attachments: tuple[Attachment, ...] = (),
        *,
        origin: str = "user",
        note: str = "",
        request_id: str = "",
    ) -> StagedMessage:
        """把消息放进暂存区：不直接插入当前回合，本轮正常结束后自动按顺序提交。"""
        view.staged_seq += 1
        item = StagedMessage(
            id=f"stg_{view.staged_seq}",
            text=text,
            attachments=attachments,
            origin=origin,
            note=note,
            request_id=request_id,
        )
        view.staged.append(item)
        self._persist_staged(view)
        self._changed(view)
        return item

    def _inject_or_queue(self, view: View, text: str, *, request_id: str = "") -> str:
        """直接插入当前模型回合；若正在取消或正跑斜杠命令，则安全降级为排队。"""
        if view.cancelling:
            # 取消瞬间绝不允许写入 interjections，否则会被取消收尾误丢
            self._enqueue(view, text, request_id=request_id)
            if not view.queue_paused:
                view.pending_after_cancel = True
            view.renderer.aside(self._cancel_queue_note(view))
            self._changed(view)
            return "queued"
        if view.asked:
            view.interjections.append(text)
            if view.session.branch_engine is not None:
                view.session.branch_engine.notify_user_input()
            view.renderer.aside(f"直接插入（下一次模型请求前送达）：{text}")
            self._changed(view)
            return "injected"
        self._enqueue(view, text, request_id=request_id)
        view.renderer.aside(f"当前正在执行命令，已排队等待结束后执行：{text}")
        self._changed(view)
        return "queued"

    def _pop_staged(self, view: View, item_id: str, *, keep_claimed: bool = False) -> StagedMessage:
        for index, item in enumerate(view.staged):
            if item.id == item_id:
                popped = view.staged.pop(index)
                if keep_claimed:
                    self._inbox.claim_item(view.session.id, popped.id)
                    self._persist_staged(view)
                else:
                    self._inbox.remove(view.session.id, popped.id)
                    self._persist_staged(view)
                return popped
        raise HubError("该暂存消息不存在或已处理")

    def _start_input(
        self,
        view: View,
        text: str,
        *,
        attachments: Sequence[Attachment] = (),
        request_id: str = "",
        inbox_item_id: str = "",
        choice_meta: dict[str, Any] | None = None,
    ) -> None:
        if self._closing:
            raise HubError("服务正在停止，请稍后重试")
        att_tuple = tuple(attachments)
        summary = f"{text} [{len(att_tuple)}附件]".strip() if att_tuple else text
        _log.info("任务开始 session=%s %s", view.session.id, preview(summary, 40))
        view.state = "running"
        view.asked = bool(att_tuple) or not text.startswith("/")
        view.active_inbox_item = inbox_item_id
        self._remember_workspace(view.session.cwd, remote=view.session.remote, unhide=True)
        self._record_suggestion_choice(view, text, choice_meta=choice_meta)
        self._cancel_suggestions(view, reason="sent")
        view.task = self._spawn(
            self._run_input(
                view,
                text,
                attachments=att_tuple,
                **({"request_id": request_id} if request_id else {}),
            ),
            f"turn-{view.session.id}",
        )
        if request_id in self._schedule_inputs:
            self._schedule_active_inputs[view.session.id] = request_id
        view.task.add_done_callback(partial(self._cancelled_early, view))
        self._changed(view)

    def _cancelled_early(self, view: View, task: asyncio.Task[None]) -> None:
        """任务还没开始执行就被取消时协程体不会运行，在这里补上收尾。"""
        if view.task is task:
            view.task = None
            if view.active_inbox_item:
                self._inbox.complete(view.session.id, view.active_inbox_item)
                view.active_inbox_item = ""
            view.state = "cancelled"
            self._turn_finished(view)

    async def _run_input(
        self,
        view: View,
        text: str,
        *,
        attachments: Sequence[Attachment] = (),
        request_id: str = "",
    ) -> None:
        try:
            schedule_run = self._schedule_inputs.get(request_id)
            if schedule_run is not None:
                task_id, started, _ = schedule_run
                if not self._write_schedule_status(
                    task_id, started, "running", None, target_session_id=view.session.id
                ):
                    view.state = "cancelled"
                    return
            if not attachments and text.startswith("/"):
                await self._execute_slash(view, text)
            else:
                await self._execute_turn(view, text, attachments=attachments, request_id=request_id)
            if view.state == "running":
                view.state = "done"
        except asyncio.CancelledError:
            view.state = "cancelled"
            raise
        except Exception as exc:  # 一个会话的异常不能影响其他会话
            view.state = "failed"
            _log.exception("任务内部错误 session=%s", view.session.id)
            view.renderer.error(f"内部错误：{exc!r}，详情见 ~/.xsgent/logs/xsgent.log")
        finally:
            if view.active_inbox_item:
                self._inbox.complete(view.session.id, view.active_inbox_item)
                view.active_inbox_item = ""
            view.task = None
            self._turn_finished(view)

    def _turn_finished(self, view: View) -> None:
        schedule_input = self._schedule_active_inputs.pop(view.session.id, "")
        self._settle_schedule_input(schedule_input, view.state, view.session.id)
        auto_after_cancel = bool(
            view.cancelling and view.pending_after_cancel and not view.queue_paused and view.queue
        )
        view.cancelling = False
        view.pending_after_cancel = False
        if view.interjections:
            # 防御性保留：正常路径已由 op_interrupt 迁出，这里不再静默丢弃
            if view.state == "cancelled":
                _log.warning(
                    "取消收尾发现残留插话，已保留到暂停队列 session=%s count=%d",
                    view.session.id,
                    len(view.interjections),
                )
                self._prepend_queue(view, view.interjections)
                view.queue_paused = True
                auto_after_cancel = False
            else:  # 没来得及送达的插话作为下一条输入
                self._prepend_queue(view, view.interjections)
            view.interjections.clear()
        view.permission_note = ""  # 下一回合由 _sync_permission_notice 补发权限变更通知
        view.last_active = time.monotonic()
        view.synced_size = view.file_size()
        _log.info("任务结束 session=%s 状态=%s", view.session.id, view.state)
        if self._closing:
            # 队列留在持久收件箱；重启恢复为需人工确认的暂存，不启动新回合。
            return
        next_queued = bool(
            view.queue
            and not view.queue_paused
            and (view.state != "cancelled" or auto_after_cancel)
        )
        auto_staged_index = (
            self._first_auto_staged_index(view)
            if view.state == "done" and not view.queue_paused and not view.session.archived
            else None
        )
        next_staged = not next_queued and auto_staged_index is not None
        will_continue = next_queued or next_staged
        if view.state in ("done", "failed") and not will_continue and not self._viewed(view):
            view.unread = True
            title = view.session.title or view.session.id[-8:]
            self._toast(f"会话「{title}」{'出错' if view.state == 'failed' else '已完成'}")
        if next_queued:
            nxt, item_id, request_id = self._pop_queue(view)
            if isinstance(nxt, QueuedInput):
                self._start_input(
                    view,
                    nxt.text,
                    attachments=nxt.attachments,
                    request_id=request_id,
                    inbox_item_id=item_id,
                )
            else:
                self._start_input(view, str(nxt), request_id=request_id, inbox_item_id=item_id)
        elif next_staged and auto_staged_index is not None:
            nxt_staged = view.staged.pop(auto_staged_index)
            self._inbox.claim_item(view.session.id, nxt_staged.id)
            self._persist_staged(view)
            self._start_input(
                view,
                nxt_staged.text,
                attachments=nxt_staged.attachments,
                request_id=nxt_staged.request_id,
                inbox_item_id=nxt_staged.id,
            )
        elif view.asked and view.state == "done":
            self._start_suggestions(view)
        self._changed(view)

    def _record_suggestion_choice(
        self,
        view: View,
        text: str,
        *,
        choice_meta: dict[str, Any] | None = None,
    ) -> None:
        clean = text.strip()
        if not clean or clean.startswith("/") or not view.suggestion_items:
            return
        from xsgent.agent.trace_audit import (
            REWRITE_SIMILARITY_THRESHOLD,
            suggestion_similarity,
        )

        meta = choice_meta if isinstance(choice_meta, dict) else {}
        options = list(view.suggestion_items)
        selected_index: int | None = None
        direction = "custom"
        outcome = "custom"
        similarity: float | None = None
        closest_direction: str | None = None
        for idx, opt in enumerate(options):
            if str(opt.get("text") or "").strip() == clean:
                selected_index = idx
                direction = str(opt.get("direction") or "execute")
                outcome = "picked"
                similarity = 1.0
                closest_direction = direction
                break
        if outcome != "picked":
            picked_dir = str(meta.get("pickedDirection") or "").strip()
            picked_idx_raw = meta.get("pickedIndex")
            picked_text = str(meta.get("pickedText") or "").strip()
            best_idx, best_ratio = suggestion_similarity(clean, options)
            similarity = best_ratio
            if picked_dir:
                outcome = "extended"
                direction = picked_dir
                closest_direction = picked_dir
                if isinstance(picked_idx_raw, int) and 0 <= picked_idx_raw < len(options):
                    selected_index = picked_idx_raw
                elif picked_text:
                    for idx, opt in enumerate(options):
                        if str(opt.get("text") or "").strip() == picked_text:
                            selected_index = idx
                            break
            elif best_idx is not None:
                closest_direction = str(options[best_idx].get("direction") or "execute")
                if best_ratio >= REWRITE_SIMILARITY_THRESHOLD:
                    outcome = "rewritten"
                    direction = closest_direction
        latency_ms: int | None = None
        if view.suggestions_shown_at is not None:
            latency_ms = max(0, round((time.monotonic() - view.suggestions_shown_at) * 1000))
        raw_dwell = meta.get("activeDwellMs")
        active_dwell_ms = (
            max(0, round(float(raw_dwell)))
            if isinstance(raw_dwell, (int, float)) and not isinstance(raw_dwell, bool)
            else None
        )
        record = record_user_choice(
            view.session,
            source="suggest",
            options=options,
            selected_text=clean,
            selected_index=selected_index,
            direction=direction,
            outcome=outcome,
            latency_ms=latency_ms,
            active_dwell_ms=active_dwell_ms,
            similarity=similarity,
            closest_direction=closest_direction,
        )
        spec = DIRECTIONS.get(str(record.get("direction") or "custom")) or DIRECTIONS["custom"]
        self._publish(
            view,
            {
                "type": "choice_recorded",
                "choice": {
                    "agentName": view.session.agent_name or self.settings.agent_name or "xsgent",
                    "direction": spec.key,
                    "label": spec.label,
                    "tagline": spec.tagline,
                    "outcome": outcome,
                    "selectedText": clean,
                },
            },
        )

    def _start_suggestions(self, view: View) -> None:
        self._cancel_suggestions(view)
        if view.running or not self._suggest_enabled(view) or not self._viewed(view):
            return
        gen = view.suggest_gen
        view.suggest_task = self._spawn(self._suggest(view, gen), f"suggest-{view.session.id}")

    async def _suggest(self, view: View, gen: int | None = None) -> None:
        if gen is None:
            view.suggest_gen += 1
            gen = view.suggest_gen
        if view.suggest_gen != gen or view.running or not self._suggest_enabled(view):
            return
        structured: list[dict[str, Any]] = []
        try:
            from xsgent.agent.privacy_context import bind_session_privacy_async
            from xsgent.app.privacy import privacy_policy_for_session_async

            settings = self.settings
            pp = await privacy_policy_for_session_async(settings, view.session)
            if view.suggest_gen != gen or view.running or not self._suggest_enabled(view):
                if view.suggest_gen == gen:
                    view.suggest_task = None
                return
            async with bind_session_privacy_async(
                view.session, pp, call_site="suggest", event_sink=view.renderer.privacy_event
            ):
                if suggest.suggest_followups is not suggest._DEFAULT_SUGGEST_FOLLOWUPS:
                    raw_items = await suggest.suggest_followups(settings, view.session)
                    structured = [
                        {
                            "text": str(item),
                            "direction": DIRECTION_ORDER[idx % len(DIRECTION_ORDER)],
                            "label": direction_label(DIRECTION_ORDER[idx % len(DIRECTION_ORDER)]),
                        }
                        for idx, item in enumerate(raw_items)
                        if str(item).strip()
                    ]
                else:
                    items = await suggest.suggest_followup_items(settings, view.session)
                    structured = [item.to_dict() for item in items]
        except Exception:  # 建议只是锦上添花
            _log.exception("生成下一问建议失败 session=%s", view.session.id)
        if view.suggest_gen != gen or view.running or not self._suggest_enabled(view):
            if view.suggest_gen == gen:
                view.suggest_task = None
            return
        view.suggest_task = None
        view.suggestion_items = structured
        view.suggestions = [str(item["text"]) for item in structured]
        view.suggestions_shown_at = time.monotonic() if structured else None
        view.synced_size = view.file_size()
        self._publish(view, {"type": "meta", "meta": self._meta(view)})

    @staticmethod
    def _cancel_suggestions(view: View, *, reason: str = "dismissed") -> None:
        view.suggest_gen += 1
        if view.suggest_task is not None:
            view.suggest_task.cancel()
            view.suggest_task = None
        if reason != "sent" and view.suggestion_items:
            latency_ms: int | None = None
            if view.suggestions_shown_at is not None:
                latency_ms = max(0, round((time.monotonic() - view.suggestions_shown_at) * 1000))
            record_user_choice(
                view.session,
                source="suggest",
                options=list(view.suggestion_items),
                selected_text="",
                selected_index=None,
                direction="custom",
                outcome="ignored",
                latency_ms=latency_ms,
                ignore_reason=reason,
            )
        view.suggestions = []
        view.suggestion_items = []
        view.suggestions_shown_at = None

    def _take_interjections(self, view: View) -> list[str]:
        items = list(view.interjections)
        view.interjections.clear()
        if view.permission_note:
            items.insert(0, view.permission_note)
            view.permission_note = ""
        return items

    def _llm_error_action(self, view: View, exc: LLMError) -> dict[str, Any] | None:
        """缺 API key / 来源停用 / 鉴权失败时附带「前往配置模型与 API」快捷跳转元数据。"""
        msg = str(exc)
        msg_lower = msg.lower()
        is_key_or_auth = (
            exc.kind in ("config_error", "auth")
            or exc.status_code in (401, 403)
            or "api key" in msg_lower
            or "没有配置" in msg
            or "密钥环境变量" in msg
            or "已停用" in msg
            or "unauthorized" in msg_lower
            or "authentication" in msg_lower
        )
        if not is_key_or_auth:
            return None
        model_name = view.session.model or self.settings.model
        provider_id = resolve_model(self.settings, model_name).provider.id
        return {
            "kind": "open_settings",
            "tab": "模型来源",
            "provider": provider_id,
            "label": "前往配置模型与 API",
        }

    async def _execute_turn(
        self,
        view: View,
        question: str,
        *,
        attachments: Sequence[Attachment] = (),
        swarm_workers: int | None = None,
        swarm_budget: int | None = None,
        swarm_context: Any = None,
        read_only_turn: bool = False,
        request_id: str = "",
    ) -> None:
        renderer = view.renderer
        prev_last_run = view.last_run_at
        busy_rejected = False
        executed = False
        # 先同步别处写入的内容，让浏览器里看到的历史与模型看到的一致
        change = await asyncio.to_thread(view.session.sync_external)
        if change is not None:
            self._apply_external(view, change)
        images = [a.data_url for a in attachments if a.kind == "image" and a.data_url]
        files = [attachment_display_dict(a) for a in attachments if a.kind == "file"]
        renderer.user(question, images=images, files=files)
        try:
            uploads_dir = xsgent_home() / "uploads" / view.session.id
            registry = workspace_registry(
                view.root,
                command_timeout=self.settings.command_timeout_seconds,
                confine_to_root=confines_to_workspace(view.session.permission),
                provider=self._provider_for(view.root),
                web_search=self.settings.web_search,
                additional_roots=self.settings.additional_dirs,
                readonly_roots=(uploads_dir,),
            )
            turn_kwargs = swarm_kwargs(swarm_workers, budget=swarm_budget, context=swarm_context)
            if read_only_turn:
                turn_kwargs["read_only_turn"] = True
            if request_id:
                turn_kwargs["request_id"] = request_id
            view.last_run_at = time.time()
            executed = True
            await _run_agent_turn(
                self.settings,
                question,
                registry,
                view.session,
                renderer,
                attachments=attachments,
                responders=[partial(self._respond, view)],
                ask_responders=[partial(self._respond_ask, view)],
                extensions=self.extensions_for_view(view),
                take_interjections=partial(self._take_interjections, view),
                on_schedules_changed=self._on_schedules_changed,
                **turn_kwargs,
            )
        except (LLMError, AgentError) as exc:
            view.state = "failed"
            action = self._llm_error_action(view, exc) if isinstance(exc, LLMError) else None
            renderer.error(f"错误：{exc}", action=action)
        except SessionBusyError as exc:  # 别处正在这个会话里跑回合
            busy_rejected = True
            view.last_run_at = prev_last_run
            view.state = "failed"
            renderer.error(str(exc))
        except asyncio.CancelledError:
            renderer.info(renderer.cancel_message())
            raise
        finally:
            if executed and not busy_rejected:
                view.last_run_at = time.time()

    async def _execute_slash(self, view: View, text: str) -> None:
        name, _, argument = text.partition(" ")
        extensions = self.extensions_for_view(view)
        extra_commands = extensions.commands if extensions is not None else None
        canonical = commands.resolve(name, extra_commands)
        if canonical == "/goal":
            question = handle_goal_command(
                argument.strip(),
                session=view.session,
                renderer=view.renderer,
                max_rounds=self.settings.goal_max_rounds,
            )
            if question is not None:
                await self._execute_turn(view, question)
            return
        if canonical == "/swarm":
            parsed = swarm_command(argument, view.session, view.renderer)
            if parsed is not None:
                goal, workers, budget, ctx_mode = parsed
                await self._execute_turn(
                    view,
                    goal,
                    swarm_workers=workers,
                    swarm_budget=budget,
                    swarm_context=ctx_mode,
                )
            return
        if (
            prompt_text := commands.prompt_for(
                canonical, argument.strip(), view.root, extra_commands
            )
        ) is not None:
            # 提示词命令（/plan、/init、/review、/security-review 等）与插件 prompt_template 命令
            await self._execute_turn(view, prompt_text, read_only_turn=(canonical == "/plan"))
            return
        if canonical not in commands.names(extra_commands) and (
            skill_question := skill_command(
                name,
                argument,
                view.root,
                session=view.session,
                extensions=extensions,
            )
        ):
            await self._execute_turn(view, skill_question)
            return
        previous = view.session
        session, _ = await handle_slash_command(
            text,
            settings=self.settings,
            session=previous,
            store=self.store,
            root=view.root,
            renderer=view.renderer,
            provider=self._provider_for(view.root),
            extensions=extensions,
        )
        if canonical == "/name":  # 名称已存为全局默认：之后新建的会话也要用上
            self.settings = persona.with_saved_identity(self.settings)
        if session is not previous:  # /clear：正在看这个会话的浏览器一起切到新会话
            fresh = await self._open(session.id)
            old_queue_ids = list(view.queued_item_ids)
            old_request_ids = {
                entry.id: entry.request_id
                for entry in self._inbox.list_items(previous.id, states=[InboxState.QUEUED])
            }
            for pos, item in enumerate(view.queue):
                old_id = old_queue_ids[pos] if pos < len(old_queue_ids) else ""
                request_id = old_request_ids.get(old_id, "")
                if isinstance(item, QueuedInput):
                    new_id = self._inbox.enqueue(
                        session.id,
                        text=item.text,
                        attachments=item.attachments,
                        request_id=request_id,
                    )
                else:
                    new_id = self._inbox.enqueue(session.id, text=item, request_id=request_id)
                fresh.queue.append(item)
                fresh.queued_item_ids.append(new_id.id)
            view.queue.clear()
            view.queued_item_ids.clear()
            for old_id in old_queue_ids:
                self._inbox.remove(previous.id, old_id)
            for client in self.clients:
                if previous.id in client.sessions:
                    client.sessions.discard(previous.id)
                    client.sessions.add(session.id)
                    event = {"type": "switch", "from": previous.id, "session": previous.id}
                    client.send({**event, "snapshot": self._snapshot(fresh)})
            if fresh.queue and not self._closing:
                nxt, item_id, request_id = self._pop_queue(fresh)
                if isinstance(nxt, QueuedInput):
                    self._start_input(
                        fresh,
                        nxt.text,
                        attachments=nxt.attachments,
                        request_id=request_id,
                        inbox_item_id=item_id,
                    )
                else:
                    self._start_input(fresh, str(nxt), request_id=request_id, inbox_item_id=item_id)

    def _switch_effort(self, view: View, argument: str) -> None:
        """回合运行中立即切换思考强度：更新会话配置并在下一次模型请求起生效。"""
        from xsgent import model_catalog

        text = argument.strip().lower()
        model_name = view.session.model or self.settings.model
        supported = model_catalog.model_reasoning_efforts(self.settings, model_name)
        has_caps = model_catalog.has_model_reasoning_efforts(self.settings, model_name)
        if not text:
            current = effective_effort(self.settings, view.session) or "auto"
            source = "全局设置" if view.session.reasoning_effort is None else "本会话指定"
            option_text = " / ".join(["auto", *supported])
            view.renderer.aside(
                f"当前思考强度：{current}（{EFFORT_LABELS.get(current, current)}；{source}）；"
                f"可选：{option_text}，/effort default 回到全局设置。"
            )
            return
        target = (
            None if text in ("default", "reset", "inherit") else ("off" if text == "none" else text)
        )
        try:
            changed = view.session.set_reasoning_effort(target)
        except ValueError as exc:
            view.renderer.aside(f"切换思考强度失败：{exc}")
            return
        current = effective_effort(self.settings, view.session) or "auto"
        label = EFFORT_LABELS.get(current, current)
        state = "已切换为" if changed else "已经是"
        warn = ""
        if has_caps and current != "auto" and current not in supported:
            warn = (
                f"（注意：{model_name} 仅声明支持 {' / '.join(supported)}，"
                "下一次请求将自动回退为 auto）"
            )
        view.renderer.aside(f"思考强度{state}：{current}（{label}），下一次模型请求起生效。{warn}")
        self._synced(view.session)

    def _switch_permission(self, view: View, preset: str) -> None:
        """立即切换权限；回合运行中也生效：每次工具调用都现读会话权限。"""
        if preset == "auto" and not self.settings.auto_review.enabled:
            raise HubError(
                "auto 预设是实验性功能，需要先在配置文件启用 [auto_review] enabled = true。"
            )
        if view.session.set_permission(preset, propagate=False):
            updated, clamped = view.session.propagate_permission_to_children()
            if view.running:
                label = view.session.permission.describe()
                extra = format_child_permission_notice(
                    view.session, updated=updated, clamped=clamped
                )
                suffix = f"；{extra}" if extra else ""
                view.renderer.aside(f"权限已切换为：{label}（从下一次工具调用起生效）{suffix}")
                view.permission_note = (
                    f"[系统权限变更] 我已把本会话权限切换为 {preset}，立即生效；"
                    "系统提示词里关于沙箱与审批模式的说明以此为准。"
                )
        self._synced(view.session)

    # ---- 审批 ----------------------------------------------------------------------

    async def _respond(self, view: View, request: ApprovalRequest) -> ApprovalOutcome:
        """审批应答者：推给正在看该会话的浏览器；没人看时一直挂起，等打开会话再处理。"""
        call: ToolCall | None = view.renderer.last_call
        change = None
        if (
            request.tool_name in ("write_file", "edit_file", "multi_edit")
            and workspace_for(view.root) is None
        ):
            change = write_file_change(call, view.root)
        same_call = call is not None and call.name == request.tool_name
        payload = {
            "id": request.request_id,
            "tool": request.tool_name,
            "agent": request.agent if request.agent != "main" else "",
            "mode": request.requested_mode.value if request.requested_mode is not None else "",
            "writableRoots": list(request.requested_roots),
            "reason": request.display_reason or request.reason or "",
            "rule": request.rule or "",
            "arguments": prettify_arguments(call, max_chars=_ARGS_MAX_CHARS)
            if call is not None and same_call
            else "",
            "change": None
            if change is None
            else {
                "newFile": change.new_file,
                "added": change.added,
                "removed": change.removed,
                "lines": list(change.diff_lines),
                "truncated": change.truncated,
            },
        }
        pending = PendingApproval(request, payload, asyncio.get_running_loop().create_future())
        view.approvals.append(pending)
        _log.info("审批请求 session=%s 工具=%s", view.session.id, request.tool_name)
        self._publish(view, {"type": "approval", "approval": payload})
        if not self._viewed(view):
            title = view.session.title or view.session.id[-8:]
            self._toast(f"会话「{title}」等待审批：{request.tool_name}", "warning")
        self._changed()
        try:
            outcome = await pending.future
            _log.info("审批结果 session=%s %s", view.session.id, outcome.value)
            return outcome
        finally:  # 回合被中断时同样撤下弹窗
            view.approvals.remove(pending)
            self._publish(view, {"type": "approval.done", "id": request.request_id})
            self._changed()

    # ---- 交互式提问 ----------------------------------------------------------------

    async def _respond_ask(self, view: View, request: AskRequest) -> AskResponse:
        """提问应答者：推给正在看该会话的浏览器；没人看时一直挂起，等打开会话再处理。"""
        payload = {
            "id": request.request_id,
            "header": request.header,
            "question": request.question,
            "options": [
                {
                    "id": option.id,
                    "label": option.label,
                    "description": option.description,
                    "recommended": option.recommended,
                }
                for option in request.options
            ],
            "allowCustom": request.allow_custom,
            "allowSkip": request.allow_skip,
            "agent": request.agent if request.agent != "main" else "",
        }
        pending = PendingAsk(request, payload, asyncio.get_running_loop().create_future())
        view.asks.append(pending)
        _log.info("提问请求 session=%s 标题=%s", view.session.id, request.header or "-")
        self._publish(view, {"type": "ask", "ask": payload})
        if not self._viewed(view):
            title = view.session.title or view.session.id[-8:]
            summary = (request.header or request.question or "等待选择")[:60]
            self._toast(f"会话「{title}」等待回答：{summary}", "warning")
        self._changed()
        try:
            response = await pending.future
            _log.info("提问结果 session=%s %s", view.session.id, response.outcome.value)
            return response
        finally:  # 回合被中断时同样撤下弹窗
            if pending in view.asks:
                view.asks.remove(pending)
            self._publish(view, {"type": "ask.done", "id": request.request_id})
            self._changed()

    # ---- 子代理 --------------------------------------------------------------------

    @staticmethod
    def _compact_line(text: str, limit: int = 180) -> str:
        collapsed = " ".join(text.split())
        if len(collapsed) <= limit:
            return collapsed
        return collapsed[: max(1, limit - 1)] + "…"

    @classmethod
    def _compact_tool_args(cls, raw_args: Any, limit: int = 80) -> str:
        parsed: dict[str, Any] | None = None
        if isinstance(raw_args, dict):
            parsed = raw_args
        elif isinstance(raw_args, str) and raw_args.strip():
            with contextlib.suppress(ValueError, TypeError):
                loaded = json.loads(raw_args)
                if isinstance(loaded, dict):
                    parsed = loaded
        if parsed is not None:
            for key in (
                "path",
                "command",
                "pattern",
                "query",
                "description",
                "role",
                "name",
                "url",
            ):
                value = parsed.get(key)
                if isinstance(value, str) and value.strip():
                    return cls._compact_line(value, limit)
            return cls._compact_line(json.dumps(parsed, ensure_ascii=False), limit)
        if isinstance(raw_args, str):
            return cls._compact_line(raw_args, limit)
        return ""

    @staticmethod
    def _parse_started_at(row: dict[str, Any]) -> float | None:
        raw_ts = row.get("started_at")
        if raw_ts is None:
            raw_ts = row.get("ts")
        if isinstance(raw_ts, bool):
            return None
        if isinstance(raw_ts, int | float):
            return float(raw_ts)
        if isinstance(raw_ts, str) and raw_ts.strip():
            with contextlib.suppress(ValueError):
                return datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00")).timestamp()
        return None

    @staticmethod
    def _subagent_phase_kind(
        status: str,
        phase: Any,
        detail: str,
        latest_tool: tuple[str, Any, str] | None,
    ) -> str:
        return _infer_subagent_phase_kind(status, phase, detail, latest_tool)

    def _inspect_child_messages(
        self,
        child: Session | None,
        status: str,
        row: dict[str, Any],
    ) -> tuple[int, int, list[dict[str, str]], tuple[str, Any, str] | None, str]:
        turn_count = 0
        tool_entries: list[tuple[str, Any, str]] = []
        last_output = ""
        if child is not None:
            results: dict[str, str] = {}
            for msg in child.messages:
                if isinstance(msg, dict) and msg.get("role") == "tool":
                    call_id = str(msg.get("tool_call_id") or "")
                    if call_id:
                        content = msg.get("content")
                        results[call_id] = content if isinstance(content, str) else ""
            for msg in child.messages:
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                turn_count += 1
                content = msg.get("content")
                if isinstance(content, str) and content.strip():
                    last_output = self._compact_line(content, 180)
                elif isinstance(content, list):
                    plain, _ = extract_message_parts(content)
                    if plain.strip():
                        last_output = self._compact_line(plain, 180)
                raw_calls = msg.get("tool_calls")
                if isinstance(raw_calls, list):
                    for tc in raw_calls:
                        if not isinstance(tc, dict):
                            continue
                        func = tc.get("function")
                        if not isinstance(func, dict):
                            continue
                        tc_name = str(func.get("name") or "")
                        if not tc_name:
                            continue
                        tc_args = func.get("arguments")
                        tc_id = str(tc.get("id") or "")
                        if tc_id and tc_id in results:
                            tc_status = (
                                "error" if results[tc_id].startswith("错误：") else "success"
                            )
                        elif status == "running":
                            tc_status = "running"
                        elif status in ("failed", "timeout"):
                            tc_status = "error"
                        else:
                            tc_status = "success"
                        tool_entries.append((tc_name, tc_args, tc_status))
        stream = row.get("stream")
        if status == "running" and isinstance(stream, tuple) and len(stream) >= 2 and stream[1]:
            last_output = self._compact_line(str(stream[1]), 180)
        elif not last_output and row.get("summary"):
            last_output = self._compact_line(str(row.get("summary") or ""), 180)
        recent_tools = [
            {
                "name": name,
                "args": self._compact_tool_args(raw_args),
                "status": tc_status,
            }
            for name, raw_args, tc_status in tool_entries[-5:]
        ]
        latest_tool = tool_entries[-1] if tool_entries else None
        return turn_count, len(tool_entries), recent_tools, latest_tool, last_output

    def _subagent_rows(self, view: View, *, allow_disk: bool = False) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        names = branch_names(view.session.subagents)
        for child_id, row in view.session.subagents.items():
            usage = row.get("usage")
            status = str(row.get("status", ""))
            started_mono = row.get("started_mono")
            elapsed = (
                round(max(0.0, time.monotonic() - float(started_mono)), 1)
                if status == "running" and isinstance(started_mono, (int, float))
                else None
            )
            raw_wt = row.get("worktree")
            wt_info = raw_wt if isinstance(raw_wt, dict) else {}
            wt_id = str(row.get("worktree_id") or wt_info.get("id") or "")
            raw_phase = row.get("phase")
            phase_str = (
                raw_phase.value if isinstance(raw_phase, StatusPhase) else str(raw_phase or "")
            )
            detail = str(row.get("detail") or "")
            description = str(row.get("description", ""))
            task_id = str(row.get("task_id") or "")
            child = view.session.subagent_sessions.get(child_id)
            if child is not None:
                turn_count, tool_count, recent_tools, latest_tool, last_output = (
                    self._inspect_child_messages(child, status, row)
                )
            elif status != "running":
                cache_key = (child_id, status)
                cached = view.subagent_cache.get(cache_key)
                if cached is None and allow_disk:
                    loaded_child: Session | None = None
                    with contextlib.suppress(SessionError, OSError):
                        loaded_child = self.store.load(child_id)
                    cached = self._inspect_child_messages(loaded_child, status, row)
                    view.subagent_cache[cache_key] = cached
                if cached is not None:
                    turn_count, tool_count, recent_tools, latest_tool, last_output = cached
                else:
                    turn_count, tool_count, recent_tools, latest_tool, last_output = (
                        self._inspect_child_messages(None, status, row)
                    )
            else:
                turn_count, tool_count, recent_tools, latest_tool, last_output = (
                    self._inspect_child_messages(None, status, row)
                )
            raw_duration = row.get("duration")
            duration = (
                round(float(raw_duration), 1)
                if isinstance(raw_duration, int | float) and not isinstance(raw_duration, bool)
                else elapsed
            )
            parent_id, depth = _subagent_parent_and_depth(view.session, child_id, row)
            recent_signals: list[dict[str, Any]] = []
            handoff_id = str(row.get("handoff_id") or "")
            raw_events = getattr(view.session, "telemetry_events", None) or []
            if isinstance(raw_events, list):
                branch_ref = str(row.get("branch_id") or row.get("label") or child_id)
                for ev in raw_events:
                    if not isinstance(ev, dict):
                        continue
                    etype = str(ev.get("type") or "")
                    if etype == "branch/handoff" and (
                        ev.get("child_id") == child_id or ev.get("branch_id") == branch_ref
                    ):
                        if ev.get("handoff_id"):
                            handoff_id = str(ev.get("handoff_id"))
                    elif etype in ("branch/signal", "signal/routed", "signal/router_failed") and (
                        ev.get("child_id") == child_id
                        or ev.get("branch_id") == branch_ref
                        or ev.get("from_branch") == branch_ref
                        or ev.get("target_branch") == branch_ref
                    ):
                        recent_signals.append(
                            {
                                "type": etype,
                                "kind": str(ev.get("kind") or ev.get("signal_kind") or ""),
                                "summary": str(
                                    ev.get("summary") or ev.get("reason") or ev.get("error") or ""
                                )[:240],
                                "from": str(ev.get("from_branch") or ev.get("branch_id") or ""),
                                "to": str(ev.get("target_branch") or ev.get("route") or ""),
                                "ts": str(ev.get("ts") or ""),
                            }
                        )
                recent_signals = recent_signals[-8:]
            comp_check: dict[str, Any] | None = None
            if wt_id and view.session.remote is None:
                with contextlib.suppress(Exception):
                    from xsgent.agent.worktrees import WorktreeStore

                    rec = WorktreeStore(view.root).resolve(wt_id)
                    if isinstance(rec.composition_check, dict):
                        comp_check = dict(rec.composition_check)
            rows.append(
                {
                    "id": child_id,
                    "parentId": parent_id,
                    "depth": depth,
                    "status": status,
                    "state": subagent_state(row)[0],
                    "label": str(row.get("label", "")),
                    "displayName": names[child_id],
                    "modelLabel": model_label(row),
                    "spawnStep": row.get("step"),
                    "receivedStep": row.get("received_step"),
                    "runCount": int(row.get("turns") or 0),
                    "receivedLaterRun": bool(
                        row.get("received_turn")
                        and row.get("spawn_turn")
                        and row.get("received_turn") != row.get("spawn_turn")
                    ),
                    "reviewerOf": row.get("reviewer_of"),
                    "description": description,
                    "model": str(row.get("model") or ""),
                    "effort": str(row.get("reasoning_effort") or ""),
                    "worktree_id": wt_id,
                    "worktree_state": str(row.get("worktree_state") or ""),
                    "stale": bool(row.get("stale", False)),
                    "stale_reason": str(row.get("stale_reason") or ""),
                    "signals_emitted": int(row.get("signals_emitted") or 0),
                    "signals_received": int(row.get("signals_received") or 0),
                    "depends_on": list(row.get("depends_on") or []),
                    "handoff_id": handoff_id,
                    "recent_signals": recent_signals,
                    "composition_check": comp_check,
                    "context_mode": str(row.get("context_mode") or ""),
                    "task_id": task_id,
                    "elapsed": elapsed,
                    "duration": duration,
                    "startedAt": self._parse_started_at(row),
                    "tokens": usage.get("total_tokens", 0) if isinstance(usage, dict) else 0,
                    "error": str(row.get("error") or ""),
                    "role": str(row.get("role") or ""),
                    "phase": phase_str,
                    "phaseKind": _infer_subagent_phase_kind(status, raw_phase, detail, latest_tool),
                    "detail": detail,
                    "turnCount": turn_count,
                    "toolCount": tool_count,
                    "recentTools": recent_tools,
                    "lastOutput": last_output,
                    "isSwarm": bool(description.startswith("蜂群成员") or task_id),
                }
            )
        return rows[::-1]

    async def _watch_external(self) -> None:
        """定期检查已打开的会话有没有被别处（TUI / 命令行 / 另一个 Web）写过，有就同步并提示。"""
        while True:
            await asyncio.sleep(_EXTERNAL_POLL_SECONDS)
            for view in list(self.views.values()):
                if self.store.is_deleted(view.session.id):
                    self._forget_deleted(view.session.id)
                    continue
                if view.busy:
                    continue  # 本进程正在写：回合开始时已同步过，结束后再看
                if view.file_size() <= view.session.synced_offset:
                    continue
                try:
                    change = await asyncio.to_thread(view.session.sync_external)
                except SessionError as exc:
                    _log.info("同步会话 %s 失败：%s", view.session.id, exc)
                    continue
                if change is not None:
                    self._apply_external(view, change)

    def _apply_external(self, view: View, change: ExternalChange) -> None:
        """会话已按磁盘内容原地更新：重建对话条目，推给正在看的浏览器，并说明是谁改的。"""
        _log.info("会话 %s 在别处有更新：%s", view.session.id, change.describe())
        self._cancel_suggestions(view)
        view.renderer.replay(view.session)
        view.renderer.info(f"⚠ 此会话在别处有更新，已同步：{change.describe()}")
        view.synced_size = view.file_size()
        self._publish(view, {"type": "switch", "snapshot": self._snapshot(view)})
        self._changed(view)

    async def _hydrate_subagent_cache(self, view: View) -> None:
        """在后台线程按需补齐已完成历史子代理的工具统计，避免阻塞 session.open 事件循环。"""
        missing = [
            (child_id, str(row.get("status", "")), row)
            for child_id, row in list(view.session.subagents.items())
            if str(row.get("status", "")) != "running"
            and child_id not in view.session.subagent_sessions
            and (child_id, str(row.get("status", ""))) not in view.subagent_cache
        ]
        if not missing:
            return

        def _load_missing() -> dict[
            tuple[str, str],
            tuple[int, int, list[dict[str, str]], tuple[str, Any, str] | None, str],
        ]:
            result: dict[
                tuple[str, str],
                tuple[int, int, list[dict[str, str]], tuple[str, Any, str] | None, str],
            ] = {}
            for child_id, status, row in missing:
                loaded_child: Session | None = None
                with contextlib.suppress(SessionError, OSError):
                    loaded_child = self.store.load(child_id)
                result[(child_id, status)] = self._inspect_child_messages(loaded_child, status, row)
            return result

        hydrated = await asyncio.to_thread(_load_missing)
        view.subagent_cache.update(hydrated)

    async def _watch_subagents(self) -> None:
        """子代理与后台会话阶段状态轮询：有变化时轻量推送，不触发全量列表重扫。"""
        while True:
            await asyncio.sleep(_SUBAGENT_POLL_SECONDS)
            tasks_payload: dict[str, dict[str, Any]] = {}
            tasks_sig: dict[str, tuple[Any, ...]] = {}
            for view in list(self.views.values()):
                if self._viewed(view):
                    if view.session.subagents:
                        await self._hydrate_subagent_cache(view)
                    rows = self._subagent_rows(view)
                    if rows != view.subagents:
                        view.subagents = rows
                        self._publish(view, {"type": "subagents", "rows": rows})
                has_running_subagent = any(
                    isinstance(r, dict) and str(r.get("status", "")) == "running"
                    for r in view.session.subagents.values()
                )
                if (
                    view.running
                    or view.approvals
                    or view.asks
                    or view.unread
                    or view.staged
                    or has_running_subagent
                ):
                    live = view.live_payload()
                    tasks_payload[view.session.id] = live
                    tasks_sig[view.session.id] = (
                        live["state"],
                        live["unread"],
                        live["phaseKind"],
                        live["label"],
                        live["detail"],
                        live["staged"],
                        live["queued"],
                        live["runningSubagents"],
                        tuple(
                            (
                                s["id"],
                                s["parentId"],
                                s["depth"],
                                s["phaseKind"],
                                s["state"],
                                s["detail"],
                                s["label"],
                                s["displayName"],
                                s["description"],
                                s["model"],
                            )
                            for s in live["subagents"]
                        ),
                    )
            if tasks_sig != self._last_task_status_sig:
                self._last_task_status_sig = tasks_sig
                if self.clients:
                    self.broadcast({"type": "taskStatus", "tasks": tasks_payload})

    def _child_items(self, view: View, child_id: str) -> tuple[Session, list[Item]]:
        row = view.session.subagents.get(child_id)
        if row is None:
            raise HubError("找不到这个子代理")
        child = view.session.subagent_sessions.get(child_id) or self.store.load(child_id)
        running = row.get("status") == "running"
        name = str(row.get("label") or child.label or "subagent")
        items = replay_items(child.messages, user_name="委派任务", agent_name=name, running=running)
        stream = row.get("stream")
        if running and isinstance(stream, tuple) and stream[0] == len(child.messages) and stream[1]:
            items.append(Item("draft", "assistant", {"name": name, "text": str(stream[1])}))
        return child, items

    # ---- 文件与 Git -----------------------------------------------------------------

    @staticmethod
    def _path(view: View, args: dict[str, Any], name: str = "path") -> Path:
        """把浏览器给的相对路径拼到工作区；是否越界由各操作在解析后再确认。"""
        path = Path(os.path.normpath(view.root / _text(args, name)))
        if not path.is_relative_to(view.root):
            raise HubError("路径超出工作区")
        return path

    # ---- 设置 ----------------------------------------------------------------------

    def _provider_form(self, args: dict[str, Any]) -> ProviderConfig:
        """设置页里正在编辑的一个来源（可以还没保存）；默认来源密钥留空时沿用。"""
        form = args.get("provider")
        if not isinstance(form, dict):
            raise HubError("参数 provider 不合法")
        if form.get("id") == DEFAULT_PROVIDER_ID:
            update = {
                "api": _text(form, "api", self.settings.api),
                "base_url": _text(form, "baseUrl", self.settings.base_url).strip().rstrip("/"),
            }
            if update["api"] not in API_KINDS or not update["base_url"].startswith("http"):
                raise HubError("请先填写有效的 API 地址与接口形式")
            provider = default_provider(self.settings).model_copy(update=update)
            if key := _text(form, "apiKey").strip():
                provider = provider.model_copy(update={"api_key": SecretStr(key)})
            if "proxy" in form:
                raw_proxy = _text(form, "proxy").strip()
                if raw_proxy:
                    from xsgent.config import normalize_proxy_url

                    provider = provider.model_copy(
                        update={
                            "proxy_mode": "custom",
                            "proxy": normalize_proxy_url(raw_proxy, "全局代理地址"),
                        }
                    )
                else:
                    provider = provider.model_copy(update={"proxy_mode": "inherit", "proxy": None})
            return provider
        return provider_service.parse_provider(form, self.settings.providers)

    # ---- 远程工作区 -----------------------------------------------------------------

    async def _remote_input(self, view: View, argument: str) -> dict[str, Any]:
        action, _, rest = argument.partition(" ")
        current = remote_active.active()
        if action == "status":
            view.renderer.info(remote_status_text())
            return {}
        if action in ("off", "cd") and current is None:
            view.renderer.info("当前没有远程连接；/remote 连接。")
            return {}
        if action == "off":
            return {"ui": "remote.off"}
        if action == "cd":
            return {"ui": "remote.cd", "path": rest.strip()}
        target = RemoteTarget.parse_login(argument) if argument else None
        if target is None and current is not None:
            target = current.target
        form = {"host": "", "user": "", "port": "", "path": ""}
        if target is not None:
            form = {
                "host": target.host,
                "user": target.user or "",
                "port": str(target.port or ""),
                "path": "" if target.path == "~" else target.path,
            }
        return {"ui": "remote.connect", "form": form}

    def _remote_conflict(self, new_root: Path | None = None) -> None:
        for view in self.views.values():
            if view.running and (view.session.remote is not None or view.root == new_root):
                title = view.session.title or view.session.id[-8:]
                raise HubError(f"会话「{title}」还在运行，请等它结束或中断后再切换远程工作区")

    @staticmethod
    async def _start_workspace(workspace: RemoteWorkspace, *, password: bool = False) -> None:
        try:
            await workspace.start_async()
        except BaseException as exc:
            close_in_background(workspace)
            if isinstance(exc, RemoteError) and "Permission denied" in str(exc):
                hint = "请检查账号和密码" if password else "密钥登录被拒绝，请填写密码"
                raise HubError(f"{hint}。\n{exc}") from exc
            raise

    def _drop_pending(self) -> None:
        if self._pending_remote is not None:
            close_in_background(self._pending_remote)
            self._pending_remote = None

    @staticmethod
    async def _browse(workspace: RemoteWorkspace, path: str) -> dict[str, Any]:
        import ntpath
        import posixpath

        folder, names, drives = await workspace.browse_detail(path)
        if workspace.is_windows_remote:
            norm = ntpath.normpath(folder) if folder else ""
            parent = ntpath.dirname(norm) if norm else ""
            if parent == norm:
                parent = ""
            res: dict[str, Any] = {
                "path": folder,
                "parent": parent,
                "folders": [name for name in names if not name.startswith(".")],
                "sep": "\\",
            }
            if drives:
                res["drives"] = drives
            return res
        return {
            "path": folder,
            "parent": posixpath.dirname(folder) or "/",
            "folders": [name for name in names if not name.startswith(".")],
            "sep": "/",
        }

    async def _enter_remote(
        self,
        client: Client,
        workspace: RemoteWorkspace,
        session: Session | None,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        previous = remote_active.active()
        try:  # 连接期间排队的输入可能又跑了起来，切换前再确认一次
            self._remote_conflict(workspace.root)
        except HubError:
            if workspace is not previous:
                close_in_background(workspace)
            raise
        remote_active.set_active(workspace)
        if previous is not None and previous is not workspace:
            close_in_background(previous)
        self._drop_stale_views(client, _text(args, "leave"))
        session_id = session.id if session is not None else self._create(workspace.root).id
        view = await self._open(session_id)
        view.renderer.info(
            f"已连接：{workspace.describe()}\n工作区：{workspace.root_remote}；"
            "/remote cd 更换目录，/remote off 断开。"
        )
        return self._show(client, view, args, list_changed=session is None)

    def _drop_stale_views(self, origin: Client, origin_session: str) -> None:
        """丢掉已不属于当前远端的会话界面；会话文件保留，重新连接后可再打开。

        发起切换的那个面板（origin 的 origin_session）会拿到新快照，不另发“已关闭”。
        """
        for view in list(self.views.values()):
            if view.running or workspace_problem(view.session) is None:
                continue
            self._cancel_suggestions(view)
            del self.views[view.session.id]
            for client in self.clients:
                if view.session.id not in client.sessions:
                    continue
                client.sessions.discard(view.session.id)
                if client is not origin or view.session.id != origin_session:
                    text = "远程工作区已切换，此会话已关闭"
                    client.send({"type": "closed", "session": view.session.id, "text": text})

    # ---- 定时任务 ------------------------------------------------------------------

    def _schedule_rows(self) -> list[dict[str, object]]:
        return [sched.task_payload(task) for task in self.schedules]

    def _broadcast_schedules(self) -> None:
        self.broadcast({"type": "schedules", "rows": self._schedule_rows()})

    def _sync_schedules_from_disk(self, *, force_broadcast: bool = False) -> bool:
        """检测磁盘 schedules.json 外部变更；有变化则重载并在需要时广播。"""
        sig = sched.schedules_file_signature()
        if sig == self._schedules_sig:
            return False
        loaded, new_sig, valid = sched.read_schedules_snapshot()
        if not valid:
            _log.warning("schedules.json 内容暂不可解析，保留内存中的定时任务列表")
            return False
        self.schedules = loaded
        self._schedules_sig = new_sig
        if force_broadcast:
            self._broadcast_schedules()
        return True

    def _on_schedules_changed(self) -> None:
        """同进程 Agent schedule 工具变更后的即时同步与广播回调。"""
        self._sync_schedules_from_disk(force_broadcast=True)

    def _find_schedule(self, task_id: str) -> tuple[int, sched.ScheduleTask]:
        for index, task in enumerate(self.schedules):
            if task.id == task_id:
                return index, task
        raise HubError(f"未找到定时任务：{task_id}")

    def _recover_schedule_status(self) -> None:
        """启动时只恢复没有持有跨进程运行租约的旧状态。"""
        try:
            self.schedules, self._schedules_sig = sched.recover_interrupted_schedules()
        except (ValueError, OSError):
            _log.exception("恢复定时任务状态失败，保留原记录")

    def _write_schedule_status(
        self,
        task_id: str,
        started: float,
        status: sched.ScheduleStatus,
        error: str | None,
        *,
        target_session_id: str | None = None,
        bound_session_id: str | None = None,
    ) -> bool:
        def _mutate(
            tasks: list[sched.ScheduleTask],
        ) -> tuple[list[sched.ScheduleTask], bool]:
            index = next((i for i, item in enumerate(tasks) if item.id == task_id), None)
            if index is None:
                return tasks, False
            task = tasks[index]
            # 不能用旧结算覆盖另一轮（或删除后重建的任务）。
            if task.last_run_at != started:
                return tasks, False
            updates: dict[str, Any] = {"last_status": status, "last_error": error}
            if target_session_id is not None:
                updates["last_session_id"] = target_session_id
            if bound_session_id is not None and task.session_mode == "reuse":
                updates["session_id"] = bound_session_id
            tasks[index] = task.model_copy(update=updates)
            return tasks, True

        self.schedules, updated, self._schedules_sig = sched.update_schedules_with_signature(
            _mutate
        )
        self._broadcast_schedules()
        return updated

    def _settle_schedule_input(self, request_id: str, state: str, session_id: str) -> None:
        entry = self._schedule_inputs.get(request_id)
        if entry is not None and not entry[2].done():
            entry[2].set_result((state, session_id))

    async def _watch_schedules(self) -> None:
        while not self._closing:
            try:
                if self.update_control and self.update_control.draining():
                    await asyncio.sleep(0.2)
                    continue
                self._sync_schedules_from_disk(force_broadcast=True)
                now = time.time()
                due = [
                    task.id
                    for task in self.schedules
                    if task.enabled
                    and task.next_run_at is not None
                    and task.next_run_at <= now
                    and task.id not in self._running_schedules
                ]
                for task_id in due:
                    self._spawn(self._run_schedule(task_id, manual=False), f"schedule-{task_id}")
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                raise
            except Exception:
                _log.exception("定时任务检查失败")
                await asyncio.sleep(2)

    async def _run_schedule(self, task_id: str, *, manual: bool) -> None:
        if self._closing or (self.update_control and self.update_control.draining()):
            return
        if task_id in self._running_schedules:
            from xsgent.agent.trace_audit import append_global_trace

            append_global_trace(
                "schedule/skipped",
                task_id=task_id,
                reason="already_running",
            )
            return
        # 同一 schedules.json 可能受多个 Web 进程访问，运行/启动恢复使用同一把租约。
        with sched.schedule_run_lock(task_id) as locked:
            if not locked:
                return
            self._running_schedules.add(task_id)
            try:
                await self._run_schedule_owned(task_id, manual=manual)
            finally:
                self._running_schedules.discard(task_id)

    async def _run_schedule_owned(self, task_id: str, *, manual: bool) -> None:
        now = time.time()
        from xsgent.agent.trace_audit import append_global_trace

        append_global_trace(
            "schedule/triggered",
            task_id=task_id,
            manual=bool(manual),
        )

        def _mark_running(
            tasks: list[sched.ScheduleTask],
        ) -> tuple[list[sched.ScheduleTask], sched.ScheduleTask]:
            idx = sched.find_schedule_index(tasks, task_id)
            if idx is None:
                raise ValueError(f"未找到定时任务：{task_id}")
            item = tasks[idx]
            if not manual and (
                not item.enabled or item.next_run_at is None or item.next_run_at > now
            ):
                raise ValueError("该定时任务已由其他进程触发或停用")
            next_enabled = item.enabled
            next_run: float | None = item.next_run_at
            if not manual:
                if item.kind == "once":
                    next_enabled = False
                    next_run = None
                else:
                    try:
                        next_run = sched.compute_next_run(item, now)
                    except ValueError as exc:
                        _log.warning("计算下次定时失败 task=%s: %s", item.id, exc)
                        next_run = None
            updated = item.model_copy(
                update={
                    "enabled": next_enabled,
                    "next_run_at": next_run,
                    "last_run_at": now,
                    "last_status": "running",
                    "last_error": None,
                }
            )
            tasks[idx] = updated
            return tasks, updated

        try:
            self.schedules, task, self._schedules_sig = sched.update_schedules_with_signature(
                _mark_running
            )
        except ValueError:
            return
        self._broadcast_schedules()

        request_id = f"schedule-{uuid.uuid4().hex}"
        future: asyncio.Future[tuple[str, str]] = asyncio.get_running_loop().create_future()
        self._schedule_inputs[request_id] = (task_id, now, future)
        final_status: sched.ScheduleStatus = "failed"
        final_error: str | None = None
        target_session_id: str | None = None
        bound_session_id: str | None = None
        try:
            mode = task.session_mode
            view: View | None = None
            if mode == "session":
                if not task.session_id:
                    raise HubError("定时任务未绑定目标会话")
                view = await self._open(task.session_id)
                if view.session.archived:
                    raise HubError("目标会话已归档")
            elif mode == "reuse" and task.session_id:
                try:
                    existing_view = await self._open(task.session_id)
                    if not existing_view.session.archived:
                        view = existing_view
                except HubError:
                    view = None
            if view is None:
                cwd = Path(task.workspace).expanduser() if task.workspace else self.root
                if not cwd.exists():
                    raise HubError(f"工作区目录不存在：{cwd}")
                session = self._create(cwd)
                session.set_title(f"[定时] {task.name}")
                if task.model:
                    session.set_model(task.model)
                if task.reasoning_effort:
                    session.set_reasoning_effort(task.reasoning_effort)
                view = await self._open(session.id)
                if mode == "reuse":
                    bound_session_id = session.id
            target_session_id = view.session.id
            if view.running or view.queue_paused:
                if not self._write_schedule_status(
                    task_id,
                    now,
                    "queued",
                    None,
                    target_session_id=target_session_id,
                    bound_session_id=bound_session_id,
                ):
                    return
                self._enqueue(view, task.prompt, request_id=request_id)
                view.renderer.aside(
                    f"定时任务「{task.name}」已入队（第 {len(view.queue)} 条），"
                    "当前回合结束后自动执行"
                )
                self._changed(view)
            else:
                self._start_input(view, task.prompt, request_id=request_id)
                # 同步完成的调用（例如无工作即返回）也必须结算。
                if view.task is None:
                    self._settle_schedule_input(request_id, view.state, view.session.id)
            outcome, target_session_id = await asyncio.shield(future)
            if outcome == "done":
                final_status = "ok"
            elif outcome == "cancelled":
                final_status = "skipped"
                final_error = "任务已取消或排队消息已清除"
            else:
                final_status = "failed"
                final_error = "会话执行失败"
        except asyncio.CancelledError:
            # 不把取消等待等同于执行成功；若已经启动回合，等其自己的收尾再释放运行租约。
            final_status = "interrupted"
            final_error = "服务或任务停止，执行结果待确认；未自动重试"
            for sid, active_id in list(self._schedule_active_inputs.items()):
                if active_id != request_id:
                    continue
                active_view = self.views.get(sid)
                active_task = active_view.task if active_view is not None else None
                if active_task is not None:
                    active_task.cancel()
                    while not active_task.done():
                        try:
                            await asyncio.shield(active_task)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                break
            if not self._closing:
                # 独立取消调度协程时撤销尚未执行的该请求，不影响其他排队消息。
                for queued_view in list(self.views.values()):
                    entries = {
                        row.id: row.request_id
                        for row in self._inbox.list_items(
                            queued_view.session.id, states=[InboxState.QUEUED]
                        )
                    }
                    for i in range(len(queued_view.queued_item_ids) - 1, -1, -1):
                        item_id = queued_view.queued_item_ids[i]
                        if entries.get(item_id) == request_id:
                            self._inbox.remove(queued_view.session.id, item_id)
                            del queued_view.queued_item_ids[i]
                            del queued_view.queue[i]
            raise
        except Exception as exc:
            final_status = "failed"
            final_error = str(exc)
            _log.exception("定时任务执行失败 task=%s", task_id)
        finally:
            self._schedule_inputs.pop(request_id, None)
            if not future.done():
                future.cancel()
            try:
                self._write_schedule_status(
                    task_id,
                    now,
                    final_status,
                    final_error,
                    target_session_id=target_session_id,
                    bound_session_id=bound_session_id,
                )
            except (ValueError, OSError):
                _log.exception("定时任务状态结算失败 task=%s", task_id)
            if final_status == "ok":
                self._toast(f"定时任务「{task.name}」已完成")
            elif final_status == "failed":
                self._toast(f"定时任务「{task.name}」失败：{final_error or '未知错误'}", "error")

    # ---- 公开辅助接口（web/ops/*.py 与 Hub 内部共用；保留旧私有方法兼容测试） ----

    def broadcast_schedules(self) -> None:
        self._broadcast_schedules()

    def clear_queue(self, *args: Any, **kwargs: Any) -> Any:
        return self._clear_queue(*args, **kwargs)

    def enqueue(self, *args: Any, **kwargs: Any) -> Any:
        return self._enqueue(*args, **kwargs)

    def first_auto_staged_index(self, *args: Any, **kwargs: Any) -> Any:
        return self._first_auto_staged_index(*args, **kwargs)

    def is_temp_workspace(self, path: Path) -> bool:
        return is_temp_workspace(path)

    def prepend_queue(self, *args: Any, **kwargs: Any) -> Any:
        return self._prepend_queue(*args, **kwargs)

    def pop_queue(self, *args: Any, **kwargs: Any) -> Any:
        return self._pop_queue(*args, **kwargs)

    async def browse_remote(self, *args: Any, **kwargs: Any) -> Any:
        return await self._browse(*args, **kwargs)

    def cancel_queue_note(self, *args: Any, **kwargs: Any) -> Any:
        return self._cancel_queue_note(*args, **kwargs)

    def cancel_suggestions(self, *args: Any, **kwargs: Any) -> Any:
        return self._cancel_suggestions(*args, **kwargs)

    def changed(self, *args: Any, **kwargs: Any) -> Any:
        return self._changed(*args, **kwargs)

    def child_items(self, *args: Any, **kwargs: Any) -> Any:
        return self._child_items(*args, **kwargs)

    def compute_context_inputs(self, *args: Any, **kwargs: Any) -> Any:
        return self._compute_context_inputs(*args, **kwargs)

    def create_session(self, *args: Any, **kwargs: Any) -> Any:
        return self._create(*args, **kwargs)

    async def dispatch_input(self, *args: Any, **kwargs: Any) -> Any:
        return await self._dispatch_input(*args, **kwargs)

    def drop_pending(self, *args: Any, **kwargs: Any) -> Any:
        return self._drop_pending(*args, **kwargs)

    def drop_stale_views(self, *args: Any, **kwargs: Any) -> Any:
        return self._drop_stale_views(*args, **kwargs)

    async def ensure_view(self, *args: Any, **kwargs: Any) -> Any:
        return await self._ensure_view(*args, **kwargs)

    async def enter_remote(self, *args: Any, **kwargs: Any) -> Any:
        return await self._enter_remote(*args, **kwargs)

    def find_schedule(self, *args: Any, **kwargs: Any) -> Any:
        return self._find_schedule(*args, **kwargs)

    def identity_payload(self, *args: Any, **kwargs: Any) -> Any:
        return self._identity_payload(*args, **kwargs)

    def inject_or_queue(self, *args: Any, **kwargs: Any) -> Any:
        return self._inject_or_queue(*args, **kwargs)

    def leave_session(self, *args: Any, **kwargs: Any) -> Any:
        return self._leave(*args, **kwargs)

    def load_session(self, *args: Any, **kwargs: Any) -> Any:
        return self._loaded(*args, **kwargs)

    def message_index(self, *args: Any, **kwargs: Any) -> Any:
        return self._message_index(*args, **kwargs)

    def meta_payload(self, *args: Any, **kwargs: Any) -> Any:
        return self._meta(*args, **kwargs)

    def metrics_payload(self, *args: Any, **kwargs: Any) -> Any:
        return self._metrics_payload(*args, **kwargs)

    async def open_view(self, *args: Any, **kwargs: Any) -> Any:
        return await self._open(*args, **kwargs)

    def persist_staged(self, *args: Any, **kwargs: Any) -> Any:
        return self._persist_staged(*args, **kwargs)

    def pop_staged(self, *args: Any, **kwargs: Any) -> Any:
        return self._pop_staged(*args, **kwargs)

    def provider_form(self, *args: Any, **kwargs: Any) -> Any:
        return self._provider_form(*args, **kwargs)

    def prune_views(self, *args: Any, **kwargs: Any) -> Any:
        return self._prune(*args, **kwargs)

    def publish(self, *args: Any, **kwargs: Any) -> Any:
        return self._publish(*args, **kwargs)

    def remember_workspace(self, *args: Any, **kwargs: Any) -> Any:
        return self._remember_workspace(*args, **kwargs)

    def remote_conflict(self, *args: Any, **kwargs: Any) -> Any:
        return self._remote_conflict(*args, **kwargs)

    async def run_schedule(self, *args: Any, **kwargs: Any) -> Any:
        return await self._run_schedule(*args, **kwargs)

    def schedule_rows(self, *args: Any, **kwargs: Any) -> Any:
        return self._schedule_rows(*args, **kwargs)

    def show_view(self, *args: Any, **kwargs: Any) -> Any:
        return self._show(*args, **kwargs)

    def snapshot(self, *args: Any, **kwargs: Any) -> Any:
        return self._snapshot(*args, **kwargs)

    def spawn(self, *args: Any, **kwargs: Any) -> Any:
        return self._spawn(*args, **kwargs)

    def start_input(self, *args: Any, **kwargs: Any) -> Any:
        return self._start_input(*args, **kwargs)

    async def start_workspace(self, *args: Any, **kwargs: Any) -> Any:
        return await self._start_workspace(*args, **kwargs)

    def suggest_enabled(self, *args: Any, **kwargs: Any) -> Any:
        return self._suggest_enabled(*args, **kwargs)

    def switch_permission(self, *args: Any, **kwargs: Any) -> Any:
        return self._switch_permission(*args, **kwargs)

    def sync_schedules_from_disk(self, *args: Any, **kwargs: Any) -> Any:
        return self._sync_schedules_from_disk(*args, **kwargs)

    def synced(self, *args: Any, **kwargs: Any) -> Any:
        return self._synced(*args, **kwargs)

    def toast(self, *args: Any, **kwargs: Any) -> Any:
        return self._toast(*args, **kwargs)

    def try_disk_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        return self._try_disk_snapshot(*args, **kwargs)

    def unchanged_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        return self._unchanged_snapshot(*args, **kwargs)

    def workspace_path(self, *args: Any, **kwargs: Any) -> Any:
        return self._path(*args, **kwargs)

    @property
    def extensions(self) -> ExtensionRuntime | None:
        return self.extensions_for(self.root)

    @property
    def git_status_inflight(self) -> dict[tuple[str, bool], asyncio.Task[dict[str, Any]]]:
        return self._git_status_inflight

    @property
    def branch_tree_inflight(
        self,
    ) -> dict[tuple[str, bool, int, int], asyncio.Task[dict[str, Any]]]:
        return self._branch_tree_inflight

    @property
    def inbox(self) -> InboxStore:
        return self._inbox

    @property
    def remote_lock(self) -> asyncio.Lock:
        return self._remote_lock

    @property
    def running_schedules(self) -> set[str]:
        return self._running_schedules

    @property
    def pending_remote(self) -> RemoteWorkspace | None:
        return self._pending_remote

    @pending_remote.setter
    def pending_remote(self, value: RemoteWorkspace | None) -> None:
        self._pending_remote = value

    @property
    def schedules_sig(self) -> tuple[Any, ...] | None:
        return self._schedules_sig

    @schedules_sig.setter
    def schedules_sig(self, value: tuple[Any, ...] | None) -> None:
        self._schedules_sig = value

    @property
    def sessions_list_task(self) -> asyncio.Task[list[Any]] | None:
        return self._sessions_list_task

    @sessions_list_task.setter
    def sessions_list_task(self, value: asyncio.Task[list[Any]] | None) -> None:
        self._sessions_list_task = value


async def _owned_thread(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Do not close a shared resource while its sync worker is still using it."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise
