"""Web 界面的会话中枢：会话、回合、审批、面板数据与远程工作区。

与 TUI 的 ``XsgentApp`` 对应，但没有“当前会话”：每个浏览器各看各的会话，回合在后台任务里跑，
关掉网页不影响。回合、斜杠命令、审批语义全部复用 CLI/TUI 已有实现。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

from pydantic import SecretStr

from xsgent import __version__, model_catalog, persona
from xsgent.agent import suggest
from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.ask import AskOutcome, AskRequest, AskResponse, normalize_response
from xsgent.agent.loop import AgentError
from xsgent.agent.permissions import PRESETS, SandboxMode, confines_to_workspace
from xsgent.agent.recovery import recover_interrupted_session
from xsgent.agent.sandbox_linux import SandboxProvider
from xsgent.agent.session import (
    ExternalChange,
    Session,
    SessionBusyError,
    SessionError,
    SessionStore,
    fork_cut,
    fork_session,
    is_temp_workspace,
)
from xsgent.agent.stats import build_metrics_snapshot
from xsgent.agent.telemetry import harness_fingerprint
from xsgent.app import commands, downloads
from xsgent.app import providers as provider_service
from xsgent.app import scheduler as sched
from xsgent.app.audit import diff_context_snapshots
from xsgent.app.commands import CompletionContext
from xsgent.app.inbox import InboxState, InboxStore, max_staged_seq
from xsgent.app.preferences import (
    last_session,
    load_collapsed_workspaces,
    load_hidden_workspaces,
    load_known_workspaces,
    load_pinned_sessions,
    load_tui_settings,
    load_web_panels,
    load_workspace_order,
    merge_known_workspaces,
    merge_pinned_sessions,
    merge_workspace_order,
    save_collapsed_workspaces,
    save_pinned_sessions,
    save_settings,
    save_web_panel,
    save_workspace_order,
    set_session_pinned,
    set_workspace_hidden,
)
from xsgent.app.settings import SettingsSaveRequest, save_all_settings
from xsgent.app.turns import (
    EFFORT_LABELS,
    effective_effort,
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
from xsgent.app.view import files as app_files
from xsgent.app.view.display import (
    close_in_background,
    format_count,
    shorten_path,
    subagent_state,
)
from xsgent.app.view.formatting import prettify_arguments, write_file_change
from xsgent.app.view.keymap import ACTIONS, DEFAULT_KEYS, load_keymap
from xsgent.app.view.slash_menu import SLASH_COMMAND_DESCRIPTIONS, build_slash_menu_items
from xsgent.app.view.usage_overview import build_usage_overview
from xsgent.attachments import (
    MAX_ATTACHMENTS_PER_MESSAGE,
    Attachment,
    attachment_from_dict,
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
    normalize_display_name,
    xsgent_home,
)
from xsgent.extensions import features as feat
from xsgent.extensions.runtime import ExtensionRuntime, preview_registry
from xsgent.llm import LLMError, ToolCall
from xsgent.logs import get_logger, preview
from xsgent.protocols._convert import parse_data_uri
from xsgent.remote import active as remote_active
from xsgent.remote.active import (
    origin_for,
    workspace_for,
    workspace_problem,
    workspace_registry,
)
from xsgent.remote.client import PASSWORD_ENV, RemoteWorkspace
from xsgent.remote.protocol import RemoteError
from xsgent.remote.registry import RemoteSandboxInfo
from xsgent.remote.target import RemoteTarget
from xsgent.status import StatusActivity, StatusPhase, activity_for_tool
from xsgent.terminal import parse_ssh_destination, ssh_config_hosts
from xsgent.web.preview import (
    BINARY_PREVIEW_KINDS,
    PreviewError,
    find_libreoffice,
    list_archive,
    preview_kind,
)
from xsgent.web.snapshot_cache import WebSnapshotCache
from xsgent.web.transcript import Item, WebRenderer, relative_label, replay_items

_log = get_logger(__name__)

_MAX_IDLE_VIEWS = 48  # 没人看的空闲会话最多在内存里保留几个
_MAX_CLIENT_QUEUE = 5000  # 浏览器跟不上时断开它，重连后拿完整快照
_SUBAGENT_POLL_SECONDS = 0.5
_EXTERNAL_POLL_SECONDS = 2.0  # 检查会话是否被别处（TUI / 命令行）写过的间隔
_ARGS_MAX_CHARS = 100_000
_PREWARM_SESSION_COUNT = 10  # 启动后后台静默预热的最近会话数
_MAX_REQUEST_ID_LEN = 128


_LIVE_PHASE_LABELS: dict[str, str] = {
    "thinking": "思考中",
    "responding": "输出中",
    "reading": "读取中",
    "searching": "检索中",
    "editing": "编辑中",
    "executing": "执行中",
    "verifying": "校验中",
    "delegating": "委派中",
    "compacting": "压缩中",
    "waiting": "等待中",
    "awaiting_approval": "待审批",
    "awaiting_user": "等待回答",
    "done": "已完成",
    "error": "出错",
    "idle": "空闲",
}


class HubError(Exception):
    """可以直接展示给用户的错误；extra 附带界面需要的结构化信息。"""

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.extra = extra


class Client:
    """一个浏览器连接：待发送的事件队列与它正在看的会话。

    一个页面可以分成多个面板，每个对话面板看一个会话，几个面板也可以看同一个会话（像 tmux
    的多个窗格挂在同一会话上）：所以记的是会话集合，事件按会话 id 推送，由页面分发给面板。
    """

    def __init__(self) -> None:
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.sessions: set[str] = set()
        self._dropped = False

    def send(self, event: dict[str, Any]) -> None:
        if self._dropped:
            return
        if self.queue.qsize() > _MAX_CLIENT_QUEUE:  # 丢掉积压，None 让发送方断开连接
            self._dropped = True
            while not self.queue.empty():
                self.queue.get_nowait()
            self.queue.put_nowait(None)
            return
        self.queue.put_nowait(event)


@dataclass(eq=False)
class PendingApproval:
    request: ApprovalRequest
    payload: dict[str, Any]
    future: asyncio.Future[ApprovalOutcome]


@dataclass(eq=False)
class PendingAsk:
    """挂起的一次交互式提问：等浏览器通过 ask.respond 作答，结果交回 Agent。"""

    request: AskRequest
    payload: dict[str, Any]
    future: asyncio.Future[AskResponse]


@dataclass(frozen=True)
class QueuedInput:
    """排队中等待执行的一条用户输入（可附带图片/文件附件）。"""

    text: str
    attachments: tuple[Attachment, ...] = ()

    def preview(self) -> str:
        """生成排队消息的简短预览，区分图片与文件附件数量。"""
        if not self.attachments:
            return self.text
        images = sum(1 for item in self.attachments if item.kind == "image")
        files = len(self.attachments) - images
        parts: list[str] = []
        if images:
            parts.append(f"{images} 张图片")
        if files:
            parts.append(f"{files} 个文件")
        tag = f"[{' · '.join(parts)}]"
        return f"{self.text} {tag}".strip()

    def display_text(self) -> str:
        return self.preview()


@dataclass(frozen=True)
class StagedMessage:
    """暂存区里的一条待发送消息：不自动插话，本轮结束后保留等待用户补充或发送。"""

    id: str
    text: str
    attachments: tuple[Attachment, ...] = ()
    origin: str = "user"  # user | recovered（中断恢复条需用户确认，绝不自动发送）
    note: str = ""
    request_id: str = ""

    def payload(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "text": self.text,
            "origin": self.origin,
        }
        if self.note:
            data["note"] = self.note
        if self.attachments:
            data["attachmentCount"] = len(self.attachments)
            data["attachmentNames"] = [item.name for item in self.attachments]
            data["attachmentKinds"] = [item.kind for item in self.attachments]
        return data


@dataclass(eq=False)
class View:
    """一个已打开的会话及其运行状态（对应 TUI 的 SessionView）。"""

    session: Session
    root: Path
    renderer: WebRenderer
    task: asyncio.Task[None] | None = None
    queue: deque[str | QueuedInput] = field(default_factory=deque)
    queued_item_ids: deque[str] = field(default_factory=deque)
    active_inbox_item: str = ""
    queue_paused: bool = False
    cancelling: bool = False  # 正在取消当前 task：期间新插话只能降级入队，不能写 interjections
    pending_after_cancel: bool = False  # 取消期间且无旧暂停队列时新到达的消息，取消完成后自动跑
    staged: list[StagedMessage] = field(default_factory=list)
    staged_seq: int = 0
    interjections: deque[str] = field(default_factory=deque)
    permission_note: str = ""  # 回合中途切换了权限，下一次模型请求前告诉模型
    approvals: list[PendingApproval] = field(default_factory=list)
    asks: list[PendingAsk] = field(default_factory=list)
    state: str = "idle"  # idle / running / done / failed / cancelled
    unread: bool = False
    asked: bool = False
    suggestions: list[str] = field(default_factory=list)
    suggest_task: asyncio.Task[None] | None = None
    subagents: list[dict[str, Any]] = field(default_factory=list)
    subagent_cache: dict[
        tuple[str, str],
        tuple[int, int, list[dict[str, str]], tuple[str, Any, str] | None, str],
    ] = field(default_factory=dict)
    last_active: float = field(default_factory=time.monotonic)
    last_run_at: float | None = None  # 最近回合运行的墙钟时间，供「最近任务」排序
    synced_size: int = 0  # 上次由本进程写完后的会话文件大小：变了说明别的进程（TUI）写过
    version: int = 1  # 条目变更版本号：供前端缓存校验 unchanged 快路径
    stream_rev: int = 0  # 流式逐帧修订号（仅 item/delta 严格单调递增），供前端缺帧重同步
    items_payload_cache: list[dict[str, Any]] | None = None
    metrics_cache: tuple[tuple[Any, ...], dict[str, Any]] | None = None
    ctx_estimate_cache: tuple[tuple[int, int], int] | None = None

    def bump_version(self) -> None:
        self.version += 1
        self.items_payload_cache = None

    @property
    def running(self) -> bool:
        return self.task is not None

    @property
    def busy(self) -> bool:
        return self.running or bool(self.approvals or self.asks or self.queue or self.staged)

    def file_size(self) -> int:
        try:
            return self.session.path.stat().st_size if self.session.path is not None else 0
        except OSError:
            return 0

    def badge(self) -> dict[str, str] | None:
        if self.approvals:
            return {"kind": "approval", "text": "待审批"}
        if self.asks:
            return {"kind": "question", "text": "待回答"}
        if self.running:
            parts = ["运行中"]
            if self.staged:
                parts.append(f"暂存 {len(self.staged)}")
            if self.queue:
                parts.append(f"排队 {len(self.queue)}")
            return {"kind": "running", "text": " · ".join(parts)}
        if self.unread:
            failed = self.state == "failed"
            return {"kind": "failed" if failed else "done", "text": "出错" if failed else "已完成"}
        if self.staged:
            return {"kind": "staged", "text": f"暂存 {len(self.staged)}"}
        return None

    def _running_subagents_payload(self) -> list[dict[str, Any]]:
        """零磁盘 IO 收集当前会话所有运行中子代理摘要，顺序与 ``_subagent_rows`` 一致。"""
        now_mono = time.monotonic()
        items: list[dict[str, Any]] = []
        for child_id, row in reversed(list(self.session.subagents.items())):
            if not isinstance(row, dict) or str(row.get("status", "")) != "running":
                continue
            child_session = self.session.subagent_sessions.get(child_id)
            parent_id, depth = _subagent_parent_and_depth(self.session, child_id, row)
            started_mono = row.get("started_mono")
            elapsed = (
                round(max(0.0, now_mono - float(started_mono)), 1)
                if isinstance(started_mono, int | float) and not isinstance(started_mono, bool)
                else None
            )
            detail = str(row.get("detail") or "")
            label = str(
                row.get("label")
                or (child_session.label if child_session is not None else "")
                or child_id[-8:]
            )
            items.append(
                {
                    "id": child_id,
                    "parentId": parent_id,
                    "depth": depth,
                    "label": label,
                    "description": str(row.get("description") or ""),
                    "model": str(row.get("model") or ""),
                    "role": str(row.get("role") or ""),
                    "status": "running",
                    "state": subagent_state(row)[0],
                    "phaseKind": _infer_subagent_phase_kind(
                        "running", row.get("phase"), detail, None
                    ),
                    "detail": detail,
                    "elapsed": elapsed,
                }
            )
        return items

    def live_payload(self) -> dict[str, Any]:
        """任务卡实时摘要（供右侧新建面板「正在运行 / 待查看 / 最近任务」展示，零磁盘开销）。"""
        subagents = self._running_subagents_payload()
        running_subagents = len(subagents)
        if self.approvals:
            head = self.approvals[0].payload
            tool_name = str(head.get("tool") or head.get("title") or "").strip()
            return {
                "state": "approval",
                "unread": False,
                "phaseKind": "awaiting_approval",
                "label": "待审批",
                "detail": tool_name or "等待确认",
                "elapsed": round(float(self.renderer.status_payload().get("turn") or 0.0), 1),
                "staged": len(self.staged),
                "queued": len(self.queue),
                "runningSubagents": running_subagents,
                "subagents": subagents,
            }
        if self.asks:
            head = self.asks[0].payload
            detail = str(head.get("header") or head.get("question") or "").strip()
            return {
                "state": "question",
                "unread": False,
                "phaseKind": "awaiting_user",
                "label": "待回答",
                "detail": detail[:60] or "等待选择",
                "elapsed": round(float(self.renderer.status_payload().get("turn") or 0.0), 1),
                "staged": len(self.staged),
                "queued": len(self.queue),
                "runningSubagents": running_subagents,
                "subagents": subagents,
            }
        if self.running:
            st = self.renderer.status_payload()
            kind = str(st.get("kind") or "")
            if not kind or kind == "idle":
                kind = "thinking"
            raw_label = str(st.get("label") or "")
            label = (
                "评估目标" if raw_label == "评估目标" else _LIVE_PHASE_LABELS.get(kind, "运行中")
            )
            detail = str(st.get("detail") or "")
            if (
                not detail
                and self.renderer.last_call is not None
                and kind
                in (
                    "reading",
                    "searching",
                    "editing",
                    "executing",
                    "verifying",
                    "delegating",
                    "waiting",
                )
            ):
                detail = self.renderer.last_call.name
            return {
                "state": "running",
                "unread": False,
                "phaseKind": kind,
                "label": label,
                "detail": detail,
                "elapsed": round(float(st.get("turn") or 0.0), 1),
                "staged": len(self.staged),
                "queued": len(self.queue),
                "runningSubagents": running_subagents,
                "subagents": subagents,
            }
        if self.unread:
            failed = self.state == "failed"
            return {
                "state": "failed" if failed else "done",
                "unread": True,
                "phaseKind": "error" if failed else "done",
                "label": "出错" if failed else "已完成",
                "detail": "待查看结果",
                "elapsed": None,
                "staged": len(self.staged),
                "queued": len(self.queue),
                "runningSubagents": running_subagents,
                "subagents": subagents,
            }
        if self.state in ("failed", "cancelled"):
            return {
                "state": self.state,
                "unread": False,
                "phaseKind": "error",
                "label": "出错" if self.state == "failed" else "已取消",
                "detail": "",
                "elapsed": None,
                "staged": len(self.staged),
                "queued": len(self.queue),
                "runningSubagents": running_subagents,
                "subagents": subagents,
            }
        if self.staged:
            return {
                "state": "staged",
                "unread": False,
                "phaseKind": "idle",
                "label": f"暂存 {len(self.staged)}",
                "detail": "",
                "elapsed": None,
                "staged": len(self.staged),
                "queued": len(self.queue),
                "runningSubagents": running_subagents,
                "subagents": subagents,
            }
        return {
            "state": "idle",
            "unread": False,
            "phaseKind": "idle",
            "label": "空闲",
            "detail": "",
            "elapsed": None,
            "staged": 0,
            "queued": len(self.queue),
            "runningSubagents": running_subagents,
            "subagents": subagents,
        }


def _infer_subagent_phase_kind(
    status: str,
    phase: Any,
    detail: str,
    latest_tool: tuple[str, Any, str] | None = None,
) -> str:
    """根据子代理状态、阶段、当前细节与最近工具推断统一的 phaseKind。"""
    if status == "completed":
        return "done"
    if status in ("failed", "timeout"):
        return "error"
    if status == "cancelled":
        return "done"
    phase_enum: StatusPhase | None = phase if isinstance(phase, StatusPhase) else None
    if phase_enum is None and isinstance(phase, str) and phase:
        with contextlib.suppress(ValueError):
            phase_enum = StatusPhase(phase)
    if phase_enum is StatusPhase.THINKING or phase_enum is StatusPhase.COMPACTING:
        return StatusActivity.THINKING.value
    if phase_enum is StatusPhase.RESPONDING:
        return StatusActivity.RESPONDING.value
    if phase_enum is StatusPhase.AWAITING_APPROVAL:
        return StatusActivity.AWAITING_APPROVAL.value
    if phase_enum is StatusPhase.AWAITING_USER:
        return StatusActivity.AWAITING_USER.value
    if phase_enum is StatusPhase.EVALUATING:
        return StatusActivity.VERIFYING.value
    if phase_enum is StatusPhase.TOOL_RUNNING:
        if latest_tool is not None and latest_tool[2] == "running":
            return activity_for_tool(latest_tool[0], latest_tool[1])[0].value
        if detail.strip():
            token = detail.strip().split()[0]
            return activity_for_tool(token)[0].value
        return StatusActivity.EXECUTING.value
    return StatusActivity.THINKING.value


def _subagent_parent_and_depth(
    session: Session,
    child_id: str,
    row: dict[str, Any],
) -> tuple[str, int]:
    """统一提取子代理的直接父会话 id 与委派树深度（最小为 1）。"""
    child_session = session.subagent_sessions.get(child_id)
    raw_parent = (
        child_session.parent_id
        if child_session is not None and child_session.parent_id
        else row.get("parent_id")
    )
    parent_id = raw_parent if isinstance(raw_parent, str) and raw_parent else session.id
    if child_session is not None and child_session.depth >= 1:
        depth = child_session.depth
    else:
        raw_depth = row.get("depth")
        depth = (
            raw_depth
            if isinstance(raw_depth, int) and not isinstance(raw_depth, bool) and raw_depth >= 1
            else 1
        )
    return parent_id, depth


def _list_drives() -> list[str]:
    """本机可用磁盘根目录（Windows 盘符列表）；POSIX 没有“磁盘”概念，返回空列表。"""
    if os.name != "nt":
        return []
    lister = getattr(os, "listdrives", None)
    if lister is not None:
        try:
            return sorted(lister(), key=str.casefold)
        except OSError:
            pass
    return [
        f"{letter}:\\"
        for letter in (chr(code) for code in range(ord("A"), ord("Z") + 1))
        if os.path.exists(f"{letter}:\\")
    ]


def _text(args: dict[str, Any], name: str, default: str = "") -> str:
    value = args.get(name, default)
    if not isinstance(value, str):
        raise HubError(f"参数 {name} 不合法")
    return value


class Hub:
    """所有浏览器共享的状态；方法都在同一个事件循环里调用。"""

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
        self.clients: set[Client] = set()
        self._provider = provider
        self._extensions = extensions
        self._tasks: set[asyncio.Task[Any]] = set()
        self._pending_remote: RemoteWorkspace | None = None  # 已连上、还没选工作区
        self._remote_lock = asyncio.Lock()
        self.schedules, self._schedules_sig, _ = sched.read_schedules_snapshot()
        self._running_schedules: set[str] = set()
        self._sessions_list_task: asyncio.Task[list[Any]] | None = None
        self._git_status_inflight: dict[tuple[str, bool], asyncio.Task[dict[str, Any]]] = {}
        self._open_inflight: dict[str, asyncio.Task[View]] = {}
        self._interactive_opens = 0
        self._last_task_status_sig: dict[str, tuple[Any, ...]] = {}
        self._snapshot_cache = WebSnapshotCache(store.directory)
        self._inbox = InboxStore(store.directory)
        self._ops: dict[str, Callable[[Client, dict[str, Any]], Awaitable[Any]]] = {
            name.removeprefix("op_").replace("__", "."): getattr(self, name)
            for name in dir(self)
            if name.startswith("op_")
        }

    # ---- 生命周期与事件 -------------------------------------------------------------

    def start(self) -> None:
        self._spawn(self._watch_subagents(), "subagents")
        self._spawn(self._watch_external(), "external")
        self._spawn(self._watch_schedules(), "schedules")
        self._spawn(model_catalog.refresh_in_background(self.settings), "models")
        self._spawn(self._prewarm_sessions(), "prewarm")

    def _snapshot_settings_sig(self) -> str:
        """影响快照展示结果的全局设置签名（切换默认模型/思考档位/定价/下一问建议后自动失效旧缓存）。"""
        s = self.settings
        return (
            f"{s.model}|{s.reasoning_effort or ''}|{s.max_context_tokens}"
            f"|{len(s.pricing)}|{int(s.suggest_next)}"
        )

    def _suggest_enabled(self, view: View) -> bool:
        """本会话实际生效的下一问建议开关（优先会话覆盖，否则跟随全局设置）。"""
        if view.session.suggest_next is not None:
            return view.session.suggest_next
        return self.settings.suggest_next

    def _cache_view_snapshot(self, view: View) -> None:
        """把非空本机空闲会话的快照异步写入 SQLite，供下次冷重启秒开。"""
        session = view.session
        if (
            session.remote is not None
            or session.path is None
            or not session.messages
            or view.busy
            or view.approvals
            or view.asks
        ):
            return
        try:
            st = session.path.stat()
        except OSError:
            return
        snap = self._snapshot(view)
        sig = self._snapshot_settings_sig()
        self._spawn(
            asyncio.to_thread(
                self._snapshot_cache.put,
                session.id,
                mtime_ns=st.st_mtime_ns,
                size=st.st_size,
                ino=st.st_ino,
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

    async def aclose(self) -> None:
        for view in self.views.values():
            view.queue.clear()
            view.queued_item_ids.clear()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._snapshot_cache.close()
        self._inbox.close()
        if self._extensions is not None:
            await self._extensions.aclose()
        for workspace in (self._pending_remote, remote_active.active()):
            if workspace is not None:
                await asyncio.to_thread(workspace.close)
        remote_active.set_active(None)

    def _spawn(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=f"xsgent-web-{name}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def handle(self, client: Client, op: str, args: dict[str, Any]) -> Any:
        handler = self._ops.get(op)
        if handler is None:
            raise HubError(f"未知操作：{op}")
        return await handler(client, args)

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

    async def get_view(self, session_id: str) -> View | None:
        """获取已打开会话的 View；若正处于冷快照异步装配阶段则等待装配完成。"""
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
        view = self.views.get(session_id)
        return view.session if view is not None else self.store.load(session_id)

    async def _open(self, session_id: str, *, cache_snapshot: bool = True) -> View:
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
                    with contextlib.suppress(SessionBusyError), self.store.acquire_lease(
                        loaded, activity="恢复收件箱"
                    ):
                        loaded.sync_external()
                        report = recover_interrupted_session(
                            loaded, persist=True, check_lease=False
                        )
                        recovered = self._inbox.recover_to_staged(
                            loaded.id, interrupted_claim=report.interrupted_claim
                        )
                return loaded, WebRenderer.build_replay_items(loaded), recovered

            session, prebuilt, recovered = await asyncio.to_thread(_load_bundle)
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
            items = await asyncio.to_thread(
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
        session = self.store.create(root, remote=origin_for(root))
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
                self._extensions,
                hint="；点击展开",
            )
        except Exception as exc:
            _log.warning("系统提示词预览失败：%s", exc)
            return
        view.renderer.info(text)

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
        registry = workspace_registry(
            view.root,
            confine_to_root=confines_to_workspace(session.permission),
            provider=self._provider_for(view.root),
            web_search=self.settings.web_search,
            additional_roots=self.settings.additional_dirs,
        )
        notes, can_delegate = preview_notes(
            self.settings, session, view.root, registry, self._extensions
        )
        prompt = compose_system_prompt(
            session,
            registry,
            extension_notes=notes,
            can_delegate=can_delegate,
            instruction_cleaning=instruction_cleaning(
                self.settings, session.model or self.settings.model
            ),
        )
        visible = preview_registry(registry, self._extensions)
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

    async def op_metrics(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """返回当前会话的完整可视化统计快照（用量、tok/s、缓存、上下文构成与工具）。"""
        del client
        view = await self._ensure_view(args)
        if args.get("includeContext"):
            prompt, schemas = await asyncio.to_thread(self._compute_context_inputs, view)
            return self._metrics_payload(view, system_prompt=prompt, tool_schemas=schemas)
        return self._metrics_payload(view)

    async def op_audit__context_diff(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """按 prompt_hash / tools_hash 对比两次上下文原文快照差异（供审计面板按需展开）。"""
        del client
        kind = _text(args, "kind", "prompt").strip().lower()
        if kind not in ("prompt", "tools"):
            raise HubError(f"不支持的快照对比类型：{kind}")
        from_hash = (_text(args, "fromHash") or _text(args, "from_hash")).strip()
        to_hash = (_text(args, "toHash") or _text(args, "to_hash")).strip()
        return await asyncio.to_thread(
            diff_context_snapshots,
            cast("Any", kind),
            from_hash,
            to_hash,
        )

    async def op_usage__overview(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """返回本机跨会话用量总览（待机卡片：KPI、贡献热力图、世界经典书籍换算、模型与项目排行）。"""
        del client
        workspace = _text(args, "workspace", "")
        current_workspace = _text(args, "currentWorkspace", "")
        raw_include_archived = args.get("includeArchived", True)
        if not isinstance(raw_include_archived, bool):
            raise HubError("参数 includeArchived 必须是布尔值")
        raw_days = args.get("days")
        days: int | None
        if raw_days is None or raw_days == "":
            days = None
        elif isinstance(raw_days, bool) or not isinstance(raw_days, int) or raw_days not in (7, 30):
            raise HubError("参数 days 仅支持 7、30 或 null")
        else:
            days = raw_days
        overview = await asyncio.to_thread(
            build_usage_overview,
            self.store,
            settings=self.settings,
            workspace=workspace or None,
            include_archived=raw_include_archived,
            days=days,
            current_workspace=current_workspace or None,
        )
        overview["userName"] = self.settings.user_name
        return overview

    def _meta(self, view: View) -> dict[str, Any]:
        session, permission = view.session, view.session.permission
        remote = workspace_for(view.root)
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
                if s.prompt_tokens > 0
                and getattr(s, "purpose", "") not in ("title", "suggest", "compaction")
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
        return {
            "id": session.id,
            "archived": session.archived,
            "title": session.title,
            "model": model_with_effort(model_display(self.settings, model_name), effort_value),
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
            "root": str(view.root),
            "workspace": (
                f"{session.remote}{session.cwd}" if session.remote is not None else str(view.root)
            ),
            "place": str(view.root) if remote else shorten_path(view.root, max_chars=48),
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
            "running": view.running,
            "state": view.state,
            "queued": len(view.queue),
            "queuedItems": [
                item.display_text() if isinstance(item, QueuedInput) else item
                for item in view.queue
            ],
            "queuePaused": view.queue_paused,
            "staged": [item.payload() for item in view.staged],
            "suggestions": view.suggestions,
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
            "status": view.renderer.status_payload(),
            "approvals": [pending.payload for pending in view.approvals],
            "asks": [pending.payload for pending in view.asks],
            "subagents": self._subagent_rows(view),
        }

    async def op_hello(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        del client, args
        static_dir = Path(__file__).parent / "static"
        latest_mtime = 0
        with contextlib.suppress(OSError):
            for path in (
                static_dir / "index.html",
                *static_dir.glob("*.css"),
                *(static_dir / "js").glob("*.js"),
            ):
                latest_mtime = max(latest_mtime, path.stat().st_mtime_ns)
        return {
            "version": __version__,
            "gitSha": harness_fingerprint().get("harness_git_sha") or "",
            "assetVersion": str(latest_mtime),
            "root": str(self.root),
            "home": str(Path.home()),
            "userName": self.settings.user_name,
            "keys": load_keymap(),
            "actions": [
                {"id": a.id, "label": a.label, "description": a.description} for a in ACTIONS
            ],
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

    async def op_avatar__set(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """保存用户或助手头像并广播给所有已连接浏览器。"""
        del client
        role = _text(args, "role").strip()
        if role not in persona.AVATAR_ROLES:
            raise HubError(f"非法的头像角色：{role}（仅支持 user / agent）")
        data_url = _text(args, "dataUrl").strip()
        parsed = parse_data_uri(data_url)
        if parsed is None:
            raise HubError("头像数据格式不合法，需要 base64 data URI")
        declared_type, b64_payload = parsed
        try:
            raw = base64.b64decode(b64_payload, validate=False)
        except Exception as exc:
            raise HubError("头像 base64 解码失败") from exc
        try:
            await asyncio.to_thread(persona.save_avatar, role, raw, declared_type)
        except ValueError as exc:
            raise HubError(str(exc)) from exc
        urls = await asyncio.to_thread(persona.avatar_urls)
        self.broadcast({"type": "avatars", "avatars": urls})
        return {"avatars": urls}

    async def op_avatar__clear(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """清除用户或助手头像并广播给所有已连接浏览器。"""
        del client
        role = _text(args, "role").strip()
        if role not in persona.AVATAR_ROLES:
            raise HubError(f"非法的头像角色：{role}（仅支持 user / agent）")
        await asyncio.to_thread(persona.delete_avatar, role)
        urls = await asyncio.to_thread(persona.avatar_urls)
        self.broadcast({"type": "avatars", "avatars": urls})
        return {"avatars": urls}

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

    async def op_identity__load(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """读取全局身份名称与人设文件（USER.md / SOUL.md）及环境变量覆盖信息。"""
        del client, args
        return await asyncio.to_thread(self._identity_payload)

    async def op_identity__save(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """校验并保存全局身份名称与人设文件，并同步更新已打开会话与广播。"""
        del client
        prev_user = self.settings.user_name
        prev_agent = self.settings.agent_name
        raw_user = args.get("userName")
        raw_agent = args.get("agentName")
        try:
            new_user = (
                prev_user if raw_user is None else normalize_display_name(str(raw_user), "用户名称")
            )
            new_agent = (
                prev_agent
                if raw_agent is None
                else normalize_display_name(str(raw_agent), "助手名称")
            )
        except ValueError as exc:
            raise HubError(str(exc)) from exc

        names_changed = new_user != prev_user or new_agent != prev_agent
        if names_changed:
            await asyncio.to_thread(persona.save_identity, user_name=new_user, agent_name=new_agent)
            self.base = self.base.model_copy(
                update={"user_name": new_user, "agent_name": new_agent}
            )
            self.settings = self.settings.model_copy(
                update={"user_name": new_user, "agent_name": new_agent}
            )
            target_sid = _text(args, "session").strip()
            for sid, view in list(self.views.items()):
                update_user = sid == target_sid or view.session.user_name == prev_user
                update_agent = sid == target_sid or view.session.agent_name == prev_agent
                if not update_user and not update_agent:
                    continue
                u_val = new_user if update_user else None
                a_val = new_agent if update_agent else None
                view.session.set_names(user_name=u_val, agent_name=a_val)
                view.renderer.set_names(user_name=u_val, agent_name=a_val)
                for item in view.renderer.items:
                    if item.kind == "user" and u_val is not None:
                        item.data["name"] = u_val
                    elif item.kind == "assistant" and a_val is not None:
                        item.data["name"] = a_val
                view.bump_version()
                self._synced(view.session)
                self._changed(view)
            self.broadcast({"type": "identity", "userName": new_user, "agentName": new_agent})

        user_profile = args.get("userProfile")
        if isinstance(user_profile, str):
            await asyncio.to_thread(persona.write_text, persona.user_profile_path(), user_profile)
        soul = args.get("soul")
        if isinstance(soul, str):
            await asyncio.to_thread(persona.write_text, persona.soul_path(), soul)

        return await asyncio.to_thread(self._identity_payload)

    async def op_panels__save(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """持久化指定会话的右侧面板布局。"""
        del client
        session_id = _text(args, "session").strip()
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
        await asyncio.to_thread(save_web_panel, session_id, {"open": open_val, "layout": layout})
        return {"ok": True}

    async def op_sessions__list(self, client: Client, args: dict[str, Any]) -> list[dict[str, Any]]:
        del client, args
        task = self._sessions_list_task
        if task is None or task.done():
            task = asyncio.create_task(
                asyncio.to_thread(
                    self.store.list_sessions,
                    include_archived=True,
                    include_temp=is_temp_workspace(self.root),
                )
            )
            self._sessions_list_task = task
        try:
            rows = await task
        finally:
            if self._sessions_list_task is task and task.done():
                self._sessions_list_task = None
        result: list[dict[str, Any]] = []
        discovered: list[dict[str, str | None]] = []
        for row in rows:
            view = self.views.get(row.id)
            remote = RemoteTarget.parse(row.remote).destination if row.remote is not None else None
            place = row.cwd if remote else shorten_path(Path(row.cwd), max_chars=40)
            if remote is not None or not is_temp_workspace(Path(row.cwd)):
                discovered.append(
                    {"workspace": row.workspace_key, "place": place, "remote": remote}
                )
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
                self.broadcast(
                    {
                        "type": "workspaces",
                        "known": known,
                        "hidden": sorted(load_hidden_workspaces()),
                    }
                )
        return result

    def _try_disk_snapshot(self, session_id: str) -> dict[str, Any] | None:
        """冷打开时尝试直接从 SQLite 命中本机已编译快照（亚毫秒级），未命中返回 None。"""
        try:
            path = self.store.path_for(session_id)
            st = path.stat()
        except (SessionError, OSError):
            return None
        cached = self._snapshot_cache.get(
            session_id,
            mtime_ns=st.st_mtime_ns,
            size=st.st_size,
            ino=st.st_ino,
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
        snapshot = {**cached, "streamRev": int(cached.get("streamRev") or 0)}
        staged_summary = self._inbox.list_staged_summaries(session_id)
        snapshot["meta"] = {**meta, "staged": staged_summary}
        return snapshot

    async def op_session__open(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """打开会话并开始接收它的事件；不带 id 时恢复本目录上次的会话，没有就新建。"""
        session_id = _text(args, "session")
        created = False
        if not session_id:
            session = await asyncio.to_thread(last_session, self.store, self.root)
            if session is None:
                with contextlib.suppress(SessionError):
                    row = await asyncio.to_thread(
                        self.store.latest, self.root, remote=origin_for(self.root)
                    )
                    session_id = row.id
            session_id = session.id if session is not None else session_id
            if not session_id:
                session_id = self._create(self.root).id
                created = True

        raw_known = args.get("knownVersion")
        known_version = (
            raw_known if isinstance(raw_known, int) and not isinstance(raw_known, bool) else None
        )

        # 冷打开快路径：View 尚未装配但 SQLite 快照新鲜，先亚毫秒返回快照并在后台装配 View
        if not created and session_id not in self.views:
            disk_snap = self._try_disk_snapshot(session_id)
            if disk_snap is not None:
                client.sessions.add(session_id)
                discarded = False
                leave = args.get("leave")
                if isinstance(leave, str) and leave and leave != session_id:
                    discarded = self._leave(client, leave)
                self._prune()
                if discarded:
                    self._changed()
                self._spawn(self._open(session_id, cache_snapshot=False), f"hydrate-{session_id}")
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

        view = await self._open(session_id)
        return self._show(client, view, args, list_changed=created, known_version=known_version)

    async def op_session__prefetch(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """悬停预取会话快照：在后台预热服务端 View 并返回快照，不订阅事件也不改当前视图。"""
        del client
        session_id = _text(args, "session").strip()
        if not session_id:
            raise HubError("参数 session 不能为空")
        raw_known = args.get("knownVersion")
        known_version = (
            raw_known if isinstance(raw_known, int) and not isinstance(raw_known, bool) else None
        )
        if session_id not in self.views:
            disk_snap = self._try_disk_snapshot(session_id)
            if disk_snap is not None:
                self._spawn(self._open(session_id, cache_snapshot=False), f"hydrate-{session_id}")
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
        view = await self._open(session_id)
        view.last_active = time.monotonic()
        self._prune()
        if known_version is not None and known_version == view.version:
            return self._unchanged_snapshot(view)
        return self._snapshot(view)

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
            return self._discard_if_blank(previous)
        return False

    async def op_session__close(self, client: Client, args: dict[str, Any]) -> None:
        """页面上最后一个看这个会话的面板关掉了：停止推送它的事件。"""
        if self._leave(client, _text(args, "session")):
            self._changed()

    async def op_session__new(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """新建会话；不给 cwd 时沿用 args.session（发起的面板正在看的会话）的工作区。"""
        cwd = _text(args, "cwd")
        current = self.views.get(_text(args, "session"))
        root = current.root if current is not None else self.root
        if cwd:
            root = Path(cwd).expanduser()
            if not root.is_absolute() or not root.is_dir():
                raise HubError(f"目录不存在：{cwd}")
            root = root.resolve()
            if workspace_for(root) is not None:
                raise HubError(f"本机目录与当前远程工作区路径相同（{root}），请先断开远程")
        elif workspace_for(root) is None and not root.is_dir():
            raise HubError(f"工作区不存在：{root}")
        session = self._create(root)
        self._remember_workspace(session.cwd, remote=session.remote, unhide=True)
        return self._show(client, await self._open(session.id), args, list_changed=True)

    async def op_session__rename(self, client: Client, args: dict[str, Any]) -> None:
        del client
        session = self._loaded(_text(args, "session"))
        session.set_title(_text(args, "title"))
        self._synced(session)

    async def op_session__archive(self, client: Client, args: dict[str, Any]) -> None:
        del client
        view = self.views.get(_text(args, "session"))
        if view is not None and view.running:
            raise HubError("会话正在运行，结束后再归档")
        session = self._loaded(_text(args, "session"))
        session.set_archived(bool(args.get("archived", True)))
        if session.archived and view is not None:
            self._cancel_suggestions(view)
        if not session.archived:
            self._remember_workspace(session.cwd, remote=session.remote, unhide=True)
        self._synced(session)

    async def op_session__pin(self, client: Client, args: dict[str, Any]) -> list[str]:
        """置顶或取消置顶指定会话；新置顶项放到末尾并广播最新置顶顺序。"""
        del client
        session_id = _text(args, "session").strip()
        if not session_id:
            raise HubError("参数 session 不能为空")
        pinned = bool(args.get("pinned", True))
        if pinned:
            session = self._loaded(session_id)
            if session.archived:
                raise HubError("已归档会话无法置顶，请先恢复")
        updated, changed = set_session_pinned(session_id, pinned)
        if changed:
            self.broadcast({"type": "pinnedSessions", "pinned": updated})
        return updated

    async def op_sessions__reorder_pinned(self, client: Client, args: dict[str, Any]) -> list[str]:
        """更新置顶会话顺序；未显示的置顶项留在原槽位。"""
        del client
        raw = args.get("order")
        if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
            raise HubError("无效的置顶会话顺序")
        saved = merge_pinned_sessions(load_pinned_sessions(), raw)
        save_pinned_sessions(saved)
        self.broadcast({"type": "pinnedSessions", "pinned": saved})
        return saved

    def _synced(self, session: Session) -> None:
        view = self.views.get(session.id)
        if view is not None:
            view.synced_size = view.file_size()
        self._changed(view)

    async def op_session__fork(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """从某条消息分支：助手消息保留到它为止；用户消息保留到它之前，原文交回输入框。"""
        view = await self._ensure_view(args)
        item = view.renderer.find(_text(args, "item"))
        index = self._message_index(view.session, item) if item is not None else None
        if item is None or index is None:
            raise HubError("这条回复还没写完或已不在历史里，稍后再分支")
        is_user = item.kind == "user"
        upto = index if is_user else fork_cut(view.session.messages, index)
        fork = fork_session(view.session, upto, cwd=view.root)
        self._remember_workspace(fork.cwd, remote=fork.remote, unhide=True)
        snapshot = self._show(client, await self._open(fork.id), args, list_changed=True)
        return {**snapshot, "draft": item.data["text"].strip() if is_user else ""}

    async def op_session__feedback(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """对某条助手回答点赞（up）/ 点踩（down）/ 取消（空串），持久化进会话日志。"""
        del client
        view = await self._ensure_view(args)
        item = view.renderer.find(_text(args, "item"))
        if item is None or item.kind != "assistant":
            raise HubError("只能对助手的回答进行评价")
        index = self._message_index(view.session, item)
        raw_index = view.session.raw_index_for(index) if index is not None else None
        if raw_index is None:
            raise HubError("这条回复还没写完或已不在历史里，稍后再评价")
        rating = _text(args, "rating")
        if rating not in ("up", "down", ""):
            raise HubError("评价参数不合法")
        model = view.session.model or self.settings.model
        view.session.set_feedback(raw_index, rating, model=model)
        if rating:
            item.data["feedback"] = rating
        else:
            item.data.pop("feedback", None)
        item.data["ratable"] = True
        view.renderer.update_item(item)
        self._synced(view.session)
        return {"item": item.id, "rating": rating}

    async def op_session__suggest(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """切换下一问建议开关：scope=session（本会话覆盖/跟随全局）或 scope=global（永久全局）。"""
        del client
        scope = _text(args, "scope") or "session"
        if scope not in ("session", "global"):
            raise HubError("下一问建议作用域只能是 session 或 global")
        enabled = args.get("enabled")
        if scope == "global":
            if not isinstance(enabled, bool):
                raise HubError("全局开关必须为布尔值")
            new_settings = self.settings.model_copy(update={"suggest_next": enabled})
            save_settings(self.base, new_settings)
            self.settings = new_settings
            for item in self.views.values():
                if not self._suggest_enabled(item):
                    self._cancel_suggestions(item)
                self._publish(item, {"type": "meta", "meta": self._meta(item)})
            view = self.views.get(_text(args, "session"))
            if view is not None:
                return {"suggest": self._meta(view)["suggest"]}
            return {"suggest": {"enabled": enabled, "global": enabled, "override": None}}
        if enabled is not None and not isinstance(enabled, bool):
            raise HubError("会话开关必须为布尔值或 null")
        view = await self._ensure_view(args)
        if view.session.set_suggest_next(enabled):
            self._synced(view.session)
        if not self._suggest_enabled(view):
            self._cancel_suggestions(view)
        meta = self._meta(view)
        self._publish(view, {"type": "meta", "meta": meta})
        return {"suggest": meta["suggest"]}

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

    async def op_workspaces__collapse(self, client: Client, args: dict[str, Any]) -> None:
        del client
        collapsed = load_collapsed_workspaces()
        key = _text(args, "workspace")
        (collapsed.add if args.get("collapsed") else collapsed.discard)(key)
        save_collapsed_workspaces(collapsed)

    async def op_workspaces__reorder(self, client: Client, args: dict[str, Any]) -> list[str]:
        del client
        raw = args.get("order")
        if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
            raise HubError("无效的工作区顺序")
        saved = merge_workspace_order(load_workspace_order(), raw)
        save_workspace_order(saved)
        self.broadcast({"type": "workspaceOrder", "order": saved})
        return saved

    async def op_workspaces__hide(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """隐藏或恢复侧栏中的项目工作区（隐藏后在新建或继续聊该目录会话时自动复现）。"""
        del client
        workspace = _text(args, "workspace").strip()
        if not workspace:
            raise HubError("参数 workspace 不能为空")
        hidden = bool(args.get("hidden", True))
        updated, changed = set_workspace_hidden(workspace, hidden)
        known = load_known_workspaces()
        payload = {"known": known, "hidden": sorted(updated)}
        if changed:
            self.broadcast({"type": "workspaces", **payload})
        return payload

    async def op_folders(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """浏览本机目录（新建会话时选工作区）。"""
        del client
        folder = Path(_text(args, "path") or str(self.root)).expanduser()

        def scan() -> dict[str, Any]:
            resolved = folder.resolve(strict=True)
            names = sorted(
                (p.name for p in resolved.iterdir() if p.is_dir() and not p.name.startswith(".")),
                key=str.casefold,
            )
            return {
                "path": str(resolved),
                "parent": str(resolved.parent),
                "folders": names,
                "sep": os.sep,
                "drives": _list_drives(),
            }

        return await asyncio.to_thread(scan)

    async def op_folders__create(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """在本机 parent 目录下新建一个名为 name 的子目录（新建会话前用），返回它的路径。"""
        del client
        name = _text(args, "name").strip()
        if (
            not name
            or name in (".", "..")
            or any(ch in name for ch in "/\\\0")
            or len(name.encode("utf-8")) > 255
        ):
            raise HubError(f"目录名不合法：{name!r}（不能为空、不能含 / 或 \\，也不能是 . 或 ..）")
        parent = Path(_text(args, "parent") or str(self.root)).expanduser()

        def create() -> str:
            base = parent.resolve(strict=True)
            if not base.is_dir():
                raise HubError(f"不是目录：{base}")
            target = base / name
            try:
                target.mkdir()
            except FileExistsError as exc:
                raise HubError(f"已存在同名文件或目录：{target}") from exc
            return str(target)

        try:
            path = await asyncio.to_thread(create)
        except FileNotFoundError as exc:
            raise HubError(f"目录不存在：{parent}") from exc
        except PermissionError as exc:
            raise HubError(f"没有权限在 {parent} 下创建目录") from exc
        _log.info("新建目录 %s", path)
        return {"path": path}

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

    def _pop_queue(self, view: View) -> tuple[str | QueuedInput, str]:
        """弹出队首输入并标记对应持久化条目为 claimed；返回 (输入, 收件箱条目 id)。"""
        if not view.queue:
            return "", ""
        item = view.queue.popleft()
        item_id = view.queued_item_ids.popleft() if view.queued_item_ids else ""
        if item_id:
            self._inbox.claim_item(view.session.id, item_id)
        return item, item_id

    def _clear_queue(self, view: View) -> None:
        """清空队列并删除对应未消费的持久化排队条目。"""
        for item_id in view.queued_item_ids:
            self._inbox.remove(view.session.id, item_id)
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

    async def op_input(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """提交一条输入；需要界面配合的命令返回 ``{"ui": …}`` 由浏览器打开对应窗口。"""
        del client
        view = await self._ensure_view(args)
        if view.session.archived:
            raise HubError("会话已归档，请先恢复再运行")
        raw_req_id = args.get("requestId") if "requestId" in args else args.get("request_id")
        if raw_req_id is None:
            request_id = ""
        elif isinstance(raw_req_id, str):
            request_id = raw_req_id.strip()
        else:
            raise HubError("参数 requestId 不合法")
        if len(request_id) > _MAX_REQUEST_ID_LEN:
            raise HubError(f"参数 requestId 长度不能超过 {_MAX_REQUEST_ID_LEN}")
        text = _text(args, "text").strip()
        raw_attachments = args.get("attachments")
        attachments: list[Attachment] = []
        if raw_attachments is not None:
            if not isinstance(raw_attachments, list):
                raise HubError("参数 attachments 不合法")
            if len(raw_attachments) > MAX_ATTACHMENTS_PER_MESSAGE:
                raise HubError(f"单条消息最多附带 {MAX_ATTACHMENTS_PER_MESSAGE} 个附件")
            uploads_dir = xsgent_home() / "uploads" / view.session.id
            for raw in raw_attachments:
                if not isinstance(raw, dict):
                    raise HubError("附件格式不合法")
                try:
                    attachments.append(
                        attachment_from_dict(raw, uploads_dir=uploads_dir, root=view.root)
                    )
                except ValueError as exc:
                    raise HubError(str(exc)) from exc
        attachment_tuple = tuple(attachments)
        if not text and not attachment_tuple:
            return {}
        if request_id:
            is_dup, cached = await self._inbox.begin_idempotent(view.session.id, request_id)
            if is_dup:
                base = dict(cached) if isinstance(cached, dict) else {}
                return {**base, "deduplicated": True}
        committed = False
        try:
            result = await self._dispatch_input(
                view, args, text, attachment_tuple, request_id=request_id
            )
            if request_id:
                self._inbox.commit_idempotent(view.session.id, request_id, result)
                committed = True
            return result
        finally:
            if request_id and not committed:
                self._inbox.abort_idempotent(view.session.id, request_id)

    async def _dispatch_input(
        self,
        view: View,
        args: dict[str, Any],
        text: str,
        attachment_tuple: tuple[Attachment, ...],
        *,
        request_id: str = "",
    ) -> dict[str, Any]:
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
            self._start_input(
                view,
                text,
                attachments=attachment_tuple,
                request_id=request_id,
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

    async def op_staged__inject(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """将暂存消息立即插入当前运行回合；若正在取消则降级入队，空闲则直接启动。"""
        del client
        view = await self._ensure_view(args)
        if view.session.archived:
            raise HubError("会话已归档，请先恢复再运行")
        self._remember_workspace(view.session.cwd, remote=view.session.remote, unhide=True)
        item_id = _text(args, "id")
        idle_start = not view.running
        item = self._pop_staged(view, item_id, keep_claimed=idle_start)
        if view.running:
            if view.cancelling:
                self._enqueue(
                    view,
                    QueuedInput(item.text, item.attachments) if item.attachments else item.text,
                    request_id=item.request_id,
                )
                if not view.queue_paused:
                    view.pending_after_cancel = True
                view.renderer.aside(self._cancel_queue_note(view))
                self._changed(view)
                return {"mode": "queued"}
            if item.attachments:
                self._enqueue(
                    view,
                    QueuedInput(item.text, item.attachments),
                    request_id=item.request_id,
                )
                view.renderer.aside(
                    f"带附件的消息暂不支持直接插话，已排队（第 {len(view.queue)} 条）"
                )
                self._changed(view)
                return {"mode": "queued"}
            return {"mode": self._inject_or_queue(view, item.text, request_id=item.request_id)}
        self._start_input(
            view,
            item.text,
            attachments=item.attachments,
            request_id=item.request_id,
            inbox_item_id=item.id,
        )
        return {"mode": "started"}

    async def op_staged__take(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """取出一条暂存消息放回输入框，方便编辑或补充。"""
        del client
        view = await self._ensure_view(args)
        item = self._pop_staged(view, _text(args, "id"))
        self._changed(view)
        result: dict[str, Any] = {"text": item.text}
        if item.attachments:
            result["attachments"] = [att.payload() for att in item.attachments]
        return result

    async def op_staged__take_all(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """按顺序取出全部暂存消息，供用户在输入框里统一补充或合并发送。"""
        del client
        view = await self._ensure_view(args)
        texts = [item.text for item in view.staged if item.text]
        attachments = [att.payload() for item in view.staged for att in item.attachments]
        for item in view.staged:
            self._inbox.remove(view.session.id, item.id)
        view.staged.clear()
        self._persist_staged(view)
        self._changed(view)
        result: dict[str, Any] = {"text": "\n\n".join(texts)}
        if attachments:
            result["attachments"] = attachments
        return result

    async def op_staged__remove(self, client: Client, args: dict[str, Any]) -> None:
        """从暂存区删除一条消息。"""
        del client
        view = await self._ensure_view(args)
        self._pop_staged(view, _text(args, "id"))
        self._changed(view)

    def _start_input(
        self,
        view: View,
        text: str,
        *,
        attachments: Sequence[Attachment] = (),
        request_id: str = "",
        inbox_item_id: str = "",
    ) -> None:
        att_tuple = tuple(attachments)
        summary = f"{text} [{len(att_tuple)}附件]".strip() if att_tuple else text
        _log.info("任务开始 session=%s %s", view.session.id, preview(summary, 40))
        view.state = "running"
        view.asked = bool(att_tuple) or not text.startswith("/")
        view.active_inbox_item = inbox_item_id
        self._remember_workspace(view.session.cwd, remote=view.session.remote, unhide=True)
        self._cancel_suggestions(view)
        view.task = self._spawn(
            self._run_input(
                view,
                text,
                attachments=att_tuple,
                **({"request_id": request_id} if request_id else {}),
            ),
            f"turn-{view.session.id}",
        )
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
            nxt, item_id = self._pop_queue(view)
            if isinstance(nxt, QueuedInput):
                self._start_input(
                    view,
                    nxt.text,
                    attachments=nxt.attachments,
                    inbox_item_id=item_id,
                )
            else:
                self._start_input(view, str(nxt), inbox_item_id=item_id)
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
        elif view.asked and view.state == "done" and self._suggest_enabled(view):
            view.suggest_task = self._spawn(self._suggest(view), f"suggest-{view.session.id}")
        self._changed(view)

    async def _suggest(self, view: View) -> None:
        items: list[str] = []
        try:
            items = await suggest.suggest_followups(self.settings, view.session)
        except Exception:  # 建议只是锦上添花
            _log.exception("生成下一问建议失败 session=%s", view.session.id)
        view.suggest_task = None
        view.suggestions = items
        view.synced_size = view.file_size()
        self._publish(view, {"type": "meta", "meta": self._meta(view)})

    @staticmethod
    def _cancel_suggestions(view: View) -> None:
        if view.suggest_task is not None:
            view.suggest_task.cancel()
            view.suggest_task = None
        view.suggestions = []

    def _take_interjections(self, view: View) -> list[str]:
        items = list(view.interjections)
        view.interjections.clear()
        if view.permission_note:
            items.insert(0, view.permission_note)
            view.permission_note = ""
        return items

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
        renderer.user(question, images=images)
        try:
            registry = workspace_registry(
                view.root,
                command_timeout=self.settings.command_timeout_seconds,
                confine_to_root=confines_to_workspace(view.session.permission),
                provider=self._provider_for(view.root),
                web_search=self.settings.web_search,
                additional_roots=self.settings.additional_dirs,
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
                extensions=self._extensions,
                take_interjections=partial(self._take_interjections, view),
                on_schedules_changed=self._on_schedules_changed,
                **turn_kwargs,
            )
        except (LLMError, AgentError) as exc:
            view.state = "failed"
            renderer.error(f"错误：{exc}")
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
        canonical = commands.resolve(name)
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
        if (prompt_text := commands.prompt_for(canonical, argument.strip(), view.root)) is not None:
            # 提示词命令（/plan、/init、/review、/security-review 及其别名）：展开成提问交给模型
            await self._execute_turn(view, prompt_text, read_only_turn=(canonical == "/plan"))
            return
        if canonical not in commands.names() and (
            skill_question := skill_command(name, argument, view.root, session=view.session)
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
            extensions=self._extensions,
        )
        if canonical == "/name":  # 名称已存为全局默认：之后新建的会话也要用上
            self.settings = persona.with_saved_identity(self.settings)
        if session is not previous:  # /clear：正在看这个会话的浏览器一起切到新会话
            fresh = await self._open(session.id)
            old_queue_ids = list(view.queued_item_ids)
            for item in view.queue:
                if isinstance(item, QueuedInput):
                    new_id = self._inbox.enqueue(
                        session.id, text=item.text, attachments=item.attachments
                    )
                else:
                    new_id = self._inbox.enqueue(session.id, text=item)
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
            if fresh.queue:
                nxt, item_id = self._pop_queue(fresh)
                if isinstance(nxt, QueuedInput):
                    self._start_input(
                        fresh,
                        nxt.text,
                        attachments=nxt.attachments,
                        inbox_item_id=item_id,
                    )
                else:
                    self._start_input(fresh, str(nxt), inbox_item_id=item_id)

    async def op_interrupt(self, client: Client, args: dict[str, Any]) -> None:
        del client
        view = await self._ensure_view(args)
        if view.task is None or view.cancelling:
            return
        view.cancelling = True
        view.pending_after_cancel = False
        # 中断时保留排队/未送达的插话消息，置为暂停态，便于用户通过发送按钮恢复
        if view.interjections:
            self._prepend_queue(view, view.interjections)
            view.interjections.clear()
        kept = len(view.queue)
        if kept:
            view.queue_paused = True
        view.task.cancel()
        if kept:
            self._toast(f"已中断，保留 {kept} 条排队消息（点击发送按钮可恢复）")

    async def op_queue__resume(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """恢复发送因中断而暂停的排队消息；若队列为空但暂存区有消息则启动暂存消息。"""
        del client
        view = await self._ensure_view(args)
        if view.session.archived:
            raise HubError("会话已归档，请先恢复再运行")
        self._remember_workspace(view.session.cwd, remote=view.session.remote, unhide=True)
        if view.queue:
            view.queue_paused = False
            view.pending_after_cancel = False
            if not view.running:
                nxt, item_id = self._pop_queue(view)
                if isinstance(nxt, QueuedInput):
                    self._start_input(
                        view,
                        nxt.text,
                        attachments=nxt.attachments,
                        inbox_item_id=item_id,
                    )
                else:
                    self._start_input(view, str(nxt), inbox_item_id=item_id)
            self._changed(view)
            return {"resumed": True}
        staged_index = self._first_auto_staged_index(view)
        if staged_index is not None:
            view.queue_paused = False
            view.pending_after_cancel = False
            if not view.running:
                nxt_staged = view.staged.pop(staged_index)
                self._inbox.claim_item(view.session.id, nxt_staged.id)
                self._persist_staged(view)
                self._start_input(
                    view,
                    nxt_staged.text,
                    attachments=nxt_staged.attachments,
                    request_id=nxt_staged.request_id,
                    inbox_item_id=nxt_staged.id,
                )
            self._changed(view)
            return {"resumed": True, "source": "staged"}
        view.queue_paused = False
        view.pending_after_cancel = False
        self._changed(view)
        return {"resumed": False}

    async def op_queue__clear(self, client: Client, args: dict[str, Any]) -> None:
        """清空暂停或等待中的排队消息。"""
        del client
        view = await self._ensure_view(args)
        self._clear_queue(view)
        view.queue_paused = False
        view.pending_after_cancel = False
        self._changed(view)

    async def op_permission__cycle(self, client: Client, args: dict[str, Any]) -> None:
        """与 Shift+Tab 相同：只在两档安全预设之间切换，不会切入 danger-full-access。"""
        del client
        view = await self._ensure_view(args)
        writable = view.session.permission.preset_name == "workspace-write"
        self._switch_permission(view, "read-only" if writable else "workspace-write")

    def _switch_permission(self, view: View, preset: str) -> None:
        """立即切换权限；回合运行中也生效：每次工具调用都现读会话权限。"""
        if view.session.set_permission(preset) and view.running:
            label = view.session.permission.describe()
            view.renderer.aside(f"权限已切换为：{label}（从下一次工具调用起生效）")
            view.permission_note = (
                f"[系统权限变更] 我已把本会话权限切换为 {preset}，立即生效；"
                "系统提示词里关于沙箱与审批模式的说明以此为准。"
            )
        self._synced(view.session)

    async def op_complete(self, client: Client, args: dict[str, Any]) -> list[dict[str, str]]:
        del client
        view = await self._ensure_view(args)
        context = CompletionContext(
            settings=self.settings,
            session=view.session,
            store=self.store,
            root=view.root,
            extensions=self._extensions,
        )
        items = build_slash_menu_items(
            _text(args, "line"), self.settings, view.session, context=context
        )
        return [{"value": value, "label": label, "text": text} for value, label, text in items]

    async def op_item(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """展开工具行：取完整参数与结果。带 child 时查子代理会话里的条目。"""
        del client
        view = await self._ensure_view(args)
        item_id = _text(args, "item")
        if child := _text(args, "child"):
            items = self._child_items(view, child)[1]
            item = next((entry for entry in items if entry.id == item_id), None)
        else:
            item = view.renderer.find(item_id)
        if item is None:
            raise HubError("找不到这条记录")
        return item.details()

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

    async def op_approve(self, client: Client, args: dict[str, Any]) -> None:
        """只有明确的允许才放行；其余取值一律按拒绝处理。"""
        del client
        view = await self._ensure_view(args)
        wanted = _text(args, "approval")
        pending = next((p for p in view.approvals if p.request.request_id == wanted), None)
        if pending is None or pending.future.done():
            raise HubError("这条审批已经处理过了")
        outcome = {
            "once": ApprovalOutcome.ALLOWED_ONCE,
            "session": ApprovalOutcome.ALLOWED_SESSION
            if pending.request.rule is not None
            else ApprovalOutcome.REJECTED,
        }.get(_text(args, "outcome"), ApprovalOutcome.REJECTED)
        pending.future.set_result(outcome)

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

    async def op_ask__respond(self, client: Client, args: dict[str, Any]) -> None:
        """回答一次挂起的提问：answer 选项 / custom 自定义文本 / skip 跳过。"""
        del client
        view = await self._ensure_view(args)
        wanted = _text(args, "ask")
        pending = next((p for p in view.asks if p.request.request_id == wanted), None)
        if pending is None or pending.future.done():
            raise HubError("这条提问已经处理过了")
        choice = _text(args, "outcome")
        if choice == "answer":
            response = AskResponse(AskOutcome.ANSWERED, option_id=_text(args, "option"))
        elif choice == "custom":
            response = AskResponse(AskOutcome.CUSTOM, text=_text(args, "text"))
        elif choice == "skip":
            response = AskResponse(AskOutcome.SKIPPED)
        else:
            raise HubError("不支持的提问回答类型")
        normalized = normalize_response(pending.request, response)
        if normalized is None:
            raise HubError("回答内容不符合这道题的要求")
        pending.future.set_result(normalized)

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
            rows.append(
                {
                    "id": child_id,
                    "parentId": parent_id,
                    "depth": depth,
                    "status": status,
                    "state": subagent_state(row)[0],
                    "label": str(row.get("label", "")),
                    "description": description,
                    "model": str(row.get("model") or ""),
                    "effort": str(row.get("reasoning_effort") or ""),
                    "worktree_id": wt_id,
                    "worktree_state": str(row.get("worktree_state") or ""),
                    "stale": bool(row.get("stale", False)),
                    "stale_reason": str(row.get("stale_reason") or ""),
                    "signals_emitted": int(row.get("signals_emitted") or 0),
                    "signals_received": int(row.get("signals_received") or 0),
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

    async def op_subagent(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """子代理内部调用；``seen`` 与当前版本相同时只回版本号，供浏览器轮询。"""
        del client
        view = await self._ensure_view(args)
        child_id = _text(args, "child")
        child, items = self._child_items(view, child_id)
        row = view.session.subagents[child_id]
        draft = len(items[-1].data["text"]) if items and items[-1].id == "draft" else 0
        version = f"{subagent_state(row)[0]}:{len(child.messages)}:{draft}"
        if version == _text(args, "seen"):
            return {"version": version}
        usage = child.usage.total_tokens or (row.get("usage") or {}).get("total_tokens", 0)
        return {
            "version": version,
            "running": row.get("status") == "running",
            "title": str(row.get("label", "")),
            "header": f"{subagent_state(row)[0]} · {row.get('description', '')} · "
            f"{len(child.messages)} 条消息 · {usage} tokens",
            "items": [item.payload() for item in items],
        }

    async def op_worktree(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """一等 worktree 控制面：list / status / diff / apply / rm / prune。"""
        del client
        from xsgent.agent.worktrees import WorktreeError, WorktreeStore

        view = await self._ensure_view(args)
        action = _text(args, "action") or "list"
        store = WorktreeStore(view.root)
        try:
            if action == "list":
                data: Any = await asyncio.to_thread(
                    store.list, include_all=bool(args.get("all", False))
                )
            elif action == "status":
                data = await asyncio.to_thread(store.status, _text(args, "worktree_id"))
            elif action == "diff":
                data = await asyncio.to_thread(
                    store.diff,
                    _text(args, "worktree_id"),
                    stat_only=bool(args.get("stat_only", False)),
                    max_bytes=int(args.get("max_bytes", 12000)),
                )
            elif action == "apply":
                data = await asyncio.to_thread(
                    store.apply,
                    _text(args, "worktree_id"),
                    check_only=bool(args.get("check_only", False)),
                    cleanup=bool(args.get("cleanup", False)),
                    session_id=view.session.id,
                )
            elif action == "rm":
                data = await asyncio.to_thread(
                    store.rm,
                    _text(args, "worktree_id"),
                    force=bool(args.get("force", False)),
                    keep_branch=bool(args.get("keep_branch", False)),
                )
            elif action == "prune":
                data = await asyncio.to_thread(
                    store.prune, dry_run=bool(args.get("dry_run", False))
                )
            else:
                raise HubError(f"不支持的 worktree 操作：{action}")
        except WorktreeError as exc:
            raise HubError(exc.to_tool_message()) from exc
        return {"ok": True, "action": action, "data": data}

    # ---- 文件与 Git -----------------------------------------------------------------

    @staticmethod
    def _path(view: View, args: dict[str, Any], name: str = "path") -> Path:
        """把浏览器给的相对路径拼到工作区；是否越界由各操作在解析后再确认。"""
        path = Path(os.path.normpath(view.root / _text(args, name)))
        if not path.is_relative_to(view.root):
            raise HubError("路径超出工作区")
        return path

    async def op_files__list(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        del client
        view = await self._ensure_view(args)
        folder = self._path(view, args)
        entries = await asyncio.to_thread(app_files.list_entries, view.root, folder)
        return {
            "path": relative_label(folder, view.root),
            "entries": [
                {"name": path.name, "path": relative_label(path, view.root), "folder": is_dir}
                for path, is_dir in entries
                if path != folder.parent
            ],
        }

    async def op_files__read(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        del client
        view = await self._ensure_view(args)
        path = self._path(view, args)

        def load() -> dict[str, Any]:
            target, stamp, size = app_files.cache_key(view.root, path)
            workspace = workspace_for(view.root)
            rel = relative_label(path, view.root)
            result = {
                "path": rel,
                "stamp": str(stamp),  # 纳秒时间戳超出 JS 整数精度，用字符串
                "size": size,
                "truncated": False,
                "editable": False,
            }
            kind = preview_kind(target)
            if kind in BINARY_PREVIEW_KINDS:
                if kind == "archive":
                    if workspace is not None:
                        return {
                            **result,
                            "kind": "message",
                            "text": "远程工作区的压缩包暂不支持在线展开，请下载后查看",
                        }
                    try:
                        archive = list_archive(target)
                    except PreviewError as exc:
                        return {**result, "kind": "message", "text": str(exc)}
                    return {**result, "kind": "archive", "archive": archive}
                extra: dict[str, Any] = {}
                if kind in ("docx", "pptx", "office", "spreadsheet"):
                    extra["libreoffice"] = workspace is None and find_libreoffice() is not None
                return {**result, "kind": kind, **extra}
            limit = app_files.PREVIEW_LIMIT
            if workspace is not None:
                data = workspace.read_bytes(target, limit + 1)
            else:
                with target.open("rb") as stream:
                    data = stream.read(limit + 1)
            truncated = len(data) > limit
            result["truncated"] = truncated
            if b"\0" in data:
                return {**result, "kind": "message", "text": "二进制文件，无法预览"}
            try:
                # 截断可能切断最后一个多字节字符，只有这时才忽略解码错误
                text = data[:limit].decode("utf-8", "ignore" if truncated else "strict")
            except UnicodeDecodeError:
                return {**result, "kind": "message", "text": "无法按 UTF-8 解码"}
            return {
                **result,
                "kind": kind or "code",
                "text": text,
                "editable": workspace is None and not truncated,
            }

        return await asyncio.to_thread(load)

    async def op_files__write(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """保存网页里编辑的文件；打开后被别人（比如 Agent）改过时拒绝覆盖。"""
        view = await self._ensure_view(args)
        if workspace_for(view.root) is not None:
            raise HubError("远程工作区的文件请在终端里用编辑器修改")
        path, text, stamp = self._path(view, args), _text(args, "text"), _text(args, "stamp")

        def save() -> None:
            target, current, _ = app_files.cache_key(view.root, path)
            if str(current) != stamp:
                raise HubError("文件在你打开之后被修改过，请重新打开再编辑")
            body = text.replace("\r\n", "\n")
            if b"\r\n" in target.read_bytes():  # 文本框会把换行统一成 \n：按原文件还原
                body = body.replace("\n", "\r\n")
            target.write_bytes(body.encode("utf-8"))  # 原地写入，保留权限与硬链接

        await asyncio.to_thread(save)
        return await self.op_files__read(client, args)

    async def op_files__search(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        del client
        view = await self._ensure_view(args)
        query = _text(args, "query").casefold().strip()
        problem = ""
        if not query:
            return {"results": [], "problem": ""}
        if args.get("text"):
            results, problem = await app_files.search_text(view.root, query)
        else:
            results = await app_files.filter_folder(view.root, self._path(view, args), query)
        return {
            "results": [
                {"path": relative_label(path, view.root), "kind": kind, "folder": kind == "目录"}
                for path, kind in results
            ],
            "problem": problem,
        }

    async def op_files__locate(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """对话里提到的一批路径里，哪些是工作区里真实存在的文件或目录（给它们配下载按钮）。"""
        del client
        view = await self._ensure_view(args)
        paths = args.get("paths")
        if not isinstance(paths, list):
            raise HubError("参数 paths 不合法")
        return await asyncio.to_thread(downloads.locate, view.root, paths)

    async def op_files__inspect(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """下载前确认：能不能下、保存成什么名字、多大；目录先数一遍，超限在这里就报错。"""
        del client
        view = await self._ensure_view(args)
        plan = await asyncio.to_thread(downloads.plan, view.root, _text(args, "path"))
        return plan.summary()

    async def op_git__status(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        del client
        view = await self._ensure_view(args)
        staged = bool(args.get("staged"))
        key = (str(view.root), staged)
        inflight = self._git_status_inflight.get(key)
        if inflight is not None and not inflight.done():
            return await inflight

        async def _compute() -> dict[str, Any]:
            changes, status_raw = await asyncio.gather(
                app_files.git_changes(view.root, staged),
                app_files.git_bytes(view.root, *app_files.STATUS_ARGS),
            )
            branch = app_files.parse_branch(status_raw)
            return {
                "branch": branch,
                "changes": [
                    {"path": relative_label(path, view.root), "status": status}
                    for path, status in sorted(changes.items())
                ],
            }

        task = asyncio.create_task(_compute())
        self._git_status_inflight[key] = task
        try:
            return await task
        finally:
            if self._git_status_inflight.get(key) is task:
                self._git_status_inflight.pop(key, None)

    async def op_git__log(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        del client
        from xsgent.app import git_graph

        view = await self._ensure_view(args)
        scope = git_graph.normalize_scope(_text(args, "scope"))
        raw_limit = args.get("limit")
        limit = (
            raw_limit
            if isinstance(raw_limit, int) and not isinstance(raw_limit, bool)
            else git_graph.DEFAULT_LOG_LIMIT
        )
        command = git_graph.log_command(scope=scope, limit=limit)
        raw, status_raw = await asyncio.gather(
            app_files.git_bytes(view.root, *command),
            app_files.git_bytes(view.root, *app_files.STATUS_ARGS),
        )
        data = git_graph.build_log_page(raw, scope=scope, limit=limit).to_dict()
        data["branch"] = app_files.parse_branch(status_raw)
        return data

    async def op_git__diff(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """某个文件的变更，或（带 commit 时）一次提交的完整内容。"""
        del client
        view = await self._ensure_view(args)
        if commit := _text(args, "commit"):
            if not all(char in "0123456789abcdef" for char in commit):
                raise HubError("提交号不合法")
            data = await app_files.git_bytes(view.root, *app_files.SHOW_ARGS, commit)
        else:
            command = (
                (*app_files.DIFF_ARGS, "--cached") if args.get("staged") else app_files.DIFF_ARGS
            )
            name = relative_label(self._path(view, args), view.root)
            data = await app_files.git_bytes(view.root, *command, "--", name)
        limit = app_files.PREVIEW_LIMIT
        text = data[:limit].decode("utf-8", "replace")
        return {"text": text or "没有变更", "truncated": len(data) > limit}

    # ---- 设置 ----------------------------------------------------------------------

    async def op_settings__get(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        del client
        view = self.views.get(_text(args, "session"))
        current = self.settings
        root = view.root if view is not None and workspace_for(view.root) is None else None
        experts = [feat.ExpertConfig.from_spec(spec) for spec in feat.load_experts().values()]
        return {
            "model": current.model,
            "baseUrl": current.base_url,
            "proxy": current.proxy or "",
            "judgeModel": current.judge_model or "",
            "auxModels": {
                "title": current.aux_models.title or "",
                "suggest": current.aux_models.suggest or "",
                "compaction": current.aux_models.compaction or "",
                "judge": current.aux_models.judge or current.judge_model or "",
                "instructions_clean": (
                    current.aux_models.instructions_clean or current.instructions_clean_model or ""
                ),
            },
            "additionalDirs": "\n".join(str(p) for p in current.additional_dirs),
            "reasoningOffValue": current.reasoning_off_value or "",
            # 模型来源：默认来源（上面的地址）之外可以再加，密钥只回传“有没有”与打码预览
            "api": current.api,
            "apiKinds": provider_service.api_kinds(),
            "providers": provider_service.provider_rows(current),
            "reasoningEffort": current.reasoning_effort or "auto",
            "efforts": list(
                dict.fromkeys(
                    [
                        "auto",
                        *model_catalog.model_reasoning_efforts(current, current.model),
                        *([current.reasoning_effort] if current.reasoning_effort else []),
                    ]
                )
            ),
            "suggestNext": current.suggest_next,
            "suggestCount": current.suggest_count,
            "subagentModel": current.subagent_model or "",
            "subagentReasoningEffort": current.subagent_reasoning_effort or "inherit",
            "subagentTimeoutSeconds": current.subagent_timeout_seconds,
            "maxSubagentDepth": current.max_subagent_depth,
            "maxActiveSubagents": current.max_active_subagents,
            "subagentInheritMcp": current.subagent_inherit_mcp,
            "subagentEfforts": list(
                dict.fromkeys(
                    [
                        "inherit",
                        *model_catalog.model_reasoning_efforts(
                            current, current.subagent_model or current.model
                        ),
                        *(
                            [current.subagent_reasoning_effort]
                            if current.subagent_reasoning_effort
                            else []
                        ),
                    ]
                )
            ),
            "userName": current.user_name,
            "agentName": current.agent_name,
            "soul": persona.read_text(persona.soul_path()),
            "userProfile": persona.read_text(persona.user_profile_path()),
            "override": view.session.model if view is not None else None,
            "models": model_catalog.model_choices(current),
            "keys": load_keymap(),
            "defaultKeys": DEFAULT_KEYS,
            "experts": [item.model_dump() for item in experts],
            "hooks": [item.model_dump() for item in feat.load_hooks()],
            "hookEvents": feat.HOOK_EVENT_LABELS,
            "skills": [
                {
                    "name": skill.name,
                    "description": skill.description,
                    "source": skill.source,
                    "enabled": skill.enabled,
                }
                for skill in feat.discover_skills(root)
            ],
            "skillChoices": [
                {
                    "name": skill.name,
                    "description": skill.description[:200],
                    "source": feat.SKILL_SOURCE_LABELS[skill.source],
                }
                for skill in feat.skill_choices(root)
            ],
            "skillDirs": [
                f"{source}: {path}/<名字>/SKILL.md" for source, path in feat.skill_dirs(root)
            ],
        }

    async def op_settings__models(self, client: Client, args: dict[str, Any]) -> list[str]:
        """用设置页上正在编辑的地址与代理刷新模型列表。"""
        del client
        base_url = _text(args, "baseUrl").strip()
        if not base_url.startswith(("http://", "https://")):
            raise HubError("请先填写有效的 API Base URL")
        trial = self.settings
        if key := _text(args, "apiKey").strip():
            trial = trial.model_copy(update={"api_key": SecretStr(key)})
        await model_catalog.fetch_models(
            trial, base_url=base_url, proxy=_text(args, "proxy").strip()
        )
        return model_catalog.model_choices(self.settings, base_url)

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
            return provider
        return provider_service.parse_provider(form, self.settings.providers)

    async def op_providers__models(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """“获取模型”：用表单里当前的值向这个来源要模型列表。"""
        del client
        provider = self._provider_form(args)
        return {"models": await provider_service.fetch_models(self.settings, provider)}

    async def op_providers__test(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """“测试”：列模型，再用这个来源的接口形式真正说一句话；每一步的结果都带回去。"""
        del client
        provider = self._provider_form(args)
        model = _text(args, "model").strip() or None
        return (await provider_service.test_provider(self.settings, provider, model)).payload()

    async def op_settings__save(self, client: Client, args: dict[str, Any]) -> dict[str, str]:
        """委托统一原子设置服务：先完整校验再落盘，任意一处不合法都零写入。"""
        del client
        request_kwargs: dict[str, Any] = {
            "base": self.base,
            "current": self.settings,
            "model": _text(args, "model"),
            "base_url": _text(args, "baseUrl"),
            "api_key": _text(args, "apiKey"),
            "api_key_name": _text(args, "apiKeyName"),
            "proxy": _text(args, "proxy"),
            "judge_model": _text(args, "judgeModel"),
            "user_name": _text(args, "userName"),
            "agent_name": _text(args, "agentName"),
            "suggest_next": bool(args.get("suggestNext")),
            "suggest_count": args.get("suggestCount", self.settings.suggest_count),
            "experts": args.get("experts", []),
            "hooks": args.get("hooks", []),
            "keys": args.get("keys"),
            "disabled_skills": args.get("disabledSkills", []),
            "soul": _text(args, "soul"),
            "user_profile": _text(args, "userProfile"),
        }
        if "api" in args:
            request_kwargs["api"] = args["api"]
        if "reasoningEffort" in args:
            request_kwargs["reasoning_effort"] = args["reasoningEffort"]
        if "reasoningOffValue" in args:
            request_kwargs["reasoning_off_value"] = args["reasoningOffValue"]
        if "auxModels" in args and isinstance(args["auxModels"], dict):
            request_kwargs["aux_models"] = args["auxModels"]
        if "additionalDirs" in args:
            request_kwargs["additional_dirs"] = args["additionalDirs"]
        if "providers" in args:
            request_kwargs["providers"] = args["providers"]
            request_kwargs["provider_existing"] = self.settings.providers
        if "subagentModel" in args:
            request_kwargs["subagent_model"] = _text(args, "subagentModel")
        if "subagentReasoningEffort" in args:
            request_kwargs["subagent_reasoning_effort"] = _text(args, "subagentReasoningEffort")
        if "subagentTimeoutSeconds" in args:
            request_kwargs["subagent_timeout_seconds"] = args["subagentTimeoutSeconds"]
        if "maxSubagentDepth" in args:
            request_kwargs["max_subagent_depth"] = args["maxSubagentDepth"]
        if "maxActiveSubagents" in args:
            request_kwargs["max_active_subagents"] = args["maxActiveSubagents"]
        if "subagentInheritMcp" in args:
            request_kwargs["subagent_inherit_mcp"] = bool(args["subagentInheritMcp"])
        if not isinstance(request_kwargs["keys"], dict):
            raise HubError("快捷键设置不合法")
        try:
            result = save_all_settings(SettingsSaveRequest(**request_kwargs))
        except ValueError as exc:
            raise HubError(str(exc)) from exc
        self.base = result.base
        self.settings = result.settings
        view = self.views.get(_text(args, "session"))
        if result.names_changed and view is not None:  # 与 TUI 一致：当前会话跟着改名
            view.session.set_names(
                user_name=self.settings.user_name,
                agent_name=self.settings.agent_name,
            )
            view.renderer.set_names(
                user_name=self.settings.user_name,
                agent_name=self.settings.agent_name,
            )
            self._synced(view.session)
        if result.refresh_models:
            self._spawn(model_catalog.refresh_in_background(self.settings), "models")
        for item in self.views.values():
            if not self._suggest_enabled(item):
                self._cancel_suggestions(item)
            self._publish(item, {"type": "meta", "meta": self._meta(item)})
        self.broadcast({"type": "keys", "keys": result.keys})
        return result.keys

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

    async def op_remote__connect(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """连接远端。带 session 时重新打开该远端会话；没指定目录时先返回目录列表供选择。"""
        async with self._remote_lock:
            self._remote_conflict()
            session: Session | None = None
            if session_id := _text(args, "session"):
                session = self._loaded(session_id)
                if session.remote is None:
                    raise HubError("这不是远程会话")
                target = RemoteTarget.at(session.remote, session.cwd)
            else:
                target = RemoteTarget.from_form(
                    **{name: _text(args, name) for name in ("host", "user", "port", "path")}
                )
            password = _text(args, "password") or os.environ.get(PASSWORD_ENV)
            current = remote_active.active()
            loop = asyncio.get_running_loop()

            def progress(text: str) -> None:
                loop.call_soon_threadsafe(client.send, {"type": "progress", "text": text})

            if (
                session is not None
                and current is not None
                and current.target.origin == (session.remote)
            ):
                workspace = current.moved(session.cwd)  # 同一台机器：沿用已有凭据
            else:
                workspace = RemoteWorkspace(target, password=password, notice=progress)
            await self._start_workspace(workspace, password=bool(password))
            if session is not None and str(workspace.root) != session.cwd:
                close_in_background(workspace)
                raise HubError(f"会话目录 {session.cwd} 现在指向 {workspace.root}，未打开")
            if session is None and target.path == "~":
                self._drop_pending()
                self._pending_remote = workspace
                return {"pick": await self._browse(workspace, str(workspace.root))}
            return await self._enter_remote(client, workspace, session, args)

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
        folder, names = await workspace.browse(path)
        return {
            "path": folder,
            "parent": os.path.dirname(folder) or "/",
            "folders": [name for name in names if not name.startswith(".")],
            "sep": "/",  # 远端 SSH 工作区按 POSIX 路径展示
        }

    async def op_remote__browse(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        del client
        workspace = self._pending_remote or remote_active.active()
        if workspace is None:
            raise HubError("远程连接已断开，请重新连接")
        return await self._browse(workspace, _text(args, "path") or str(workspace.root))

    async def op_remote__choose(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """选定远端工作区目录（新连接，或 /remote cd 更换目录）。"""
        async with self._remote_lock:
            self._remote_conflict()
            pending, self._pending_remote = self._pending_remote, None
            workspace = pending or remote_active.active()
            if workspace is None:
                raise HubError("远程连接已断开，请重新连接")
            path = _text(args, "path")
            if path != str(workspace.root):
                moved = workspace.moved(path)
                try:
                    await self._start_workspace(moved)
                finally:
                    if pending is not None:
                        close_in_background(pending)
                workspace = moved
            return await self._enter_remote(client, workspace, None, args)

    async def op_remote__cancel(self, client: Client, args: dict[str, Any]) -> None:
        del client, args
        self._drop_pending()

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
            f"已连接：{workspace.describe()}\n工作区：{workspace.root}；"
            "/remote cd 更换目录，/remote off 断开。"
        )
        return self._show(client, view, args, list_changed=session is None)

    async def op_remote__off(self, client: Client, args: dict[str, Any]) -> dict[str, Any]:
        """断开远端；正在看远端会话的浏览器回到本机会话。"""
        async with self._remote_lock:
            self._remote_conflict()
            workspace = remote_active.active()
            current = self.views.get(_text(args, "session"))
            remote_active.set_active(None)
            if workspace is not None:
                close_in_background(workspace)
            self._drop_stale_views(client, _text(args, "session"))
            if current is not None and current.session.remote is None:
                return self._show(client, current, args)
            return await self.op_session__open(
                client, {**args, "session": "", "leave": _text(args, "session")}
            )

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

    async def op_ssh__hosts(self, client: Client, args: dict[str, Any]) -> list[str]:
        del client, args
        return await asyncio.to_thread(ssh_config_hosts)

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

    async def op_schedules__list(
        self, client: Client, args: dict[str, Any]
    ) -> list[dict[str, object]]:
        del client, args
        self._sync_schedules_from_disk(force_broadcast=True)
        return self._schedule_rows()

    async def op_schedules__save(
        self, client: Client, args: dict[str, Any]
    ) -> list[dict[str, object]]:
        del client
        raw = args.get("task")
        if not isinstance(raw, dict):
            raise HubError("参数 task 不合法")
        task_id = str(raw.get("id", "")).strip()

        def _mutate(tasks: list[sched.ScheduleTask]) -> tuple[list[sched.ScheduleTask], None]:
            existing_index: int | None = None
            existing: sched.ScheduleTask | None = None
            if task_id:
                for idx, item in enumerate(tasks):
                    if item.id == task_id:
                        existing_index = idx
                        existing = item
                        break
            if existing is None and len(tasks) >= sched.MAX_SCHEDULES:
                raise ValueError(f"定时任务数量已达上限 {sched.MAX_SCHEDULES}")
            task = sched.normalize_task(raw, existing=existing)
            if existing_index is not None:
                tasks[existing_index] = task
            else:
                tasks.append(task)
            return tasks, None

        try:
            self.schedules, _, self._schedules_sig = sched.update_schedules_with_signature(_mutate)
        except ValueError as exc:
            raise HubError(str(exc)) from exc
        self._broadcast_schedules()
        return self._schedule_rows()

    async def op_schedules__toggle(
        self, client: Client, args: dict[str, Any]
    ) -> list[dict[str, object]]:
        del client
        task_id = _text(args, "id")
        has_enabled = "enabled" in args

        def _mutate(tasks: list[sched.ScheduleTask]) -> tuple[list[sched.ScheduleTask], None]:
            idx = sched.find_schedule_index(tasks, task_id)
            if idx is None:
                raise ValueError(f"未找到定时任务：{task_id}")
            task = tasks[idx]
            enabled = bool(args["enabled"]) if has_enabled else not task.enabled
            updated = task.model_copy(update={"enabled": enabled})
            updated.next_run_at = sched.compute_next_run(updated) if enabled else None
            if enabled and updated.kind == "once" and updated.next_run_at is None:
                raise ValueError("单次定时时间已过期，请先修改执行时间再启用")
            tasks[idx] = updated
            return tasks, None

        try:
            self.schedules, _, self._schedules_sig = sched.update_schedules_with_signature(_mutate)
        except ValueError as exc:
            raise HubError(str(exc)) from exc
        self._broadcast_schedules()
        return self._schedule_rows()

    async def op_schedules__delete(
        self, client: Client, args: dict[str, Any]
    ) -> list[dict[str, object]]:
        del client
        task_id = _text(args, "id")

        def _mutate(tasks: list[sched.ScheduleTask]) -> tuple[list[sched.ScheduleTask], None]:
            idx = sched.find_schedule_index(tasks, task_id)
            if idx is None:
                raise ValueError(f"未找到定时任务：{task_id}")
            del tasks[idx]
            return tasks, None

        try:
            self.schedules, _, self._schedules_sig = sched.update_schedules_with_signature(_mutate)
        except ValueError as exc:
            raise HubError(str(exc)) from exc
        self._broadcast_schedules()
        return self._schedule_rows()

    async def op_schedules__run(self, client: Client, args: dict[str, Any]) -> dict[str, object]:
        del client
        self._sync_schedules_from_disk(force_broadcast=True)
        task_id = _text(args, "id")
        self._find_schedule(task_id)
        if task_id in self._running_schedules:
            raise HubError("该定时任务正在运行")
        self._spawn(self._run_schedule(task_id, manual=True), f"schedule-{task_id}")
        return {"ok": True}

    async def _watch_schedules(self) -> None:
        while True:
            try:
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
        if task_id in self._running_schedules:
            return
        self._running_schedules.add(task_id)
        now = time.time()

        def _mark_running(
            tasks: list[sched.ScheduleTask],
        ) -> tuple[list[sched.ScheduleTask], sched.ScheduleTask]:
            idx = sched.find_schedule_index(tasks, task_id)
            if idx is None:
                raise ValueError(f"未找到定时任务：{task_id}")
            item = tasks[idx]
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
            self._running_schedules.discard(task_id)
            return
        self._broadcast_schedules()

        final_status: sched.ScheduleStatus = "failed"
        final_error: str | None = None
        target_session_id: str | None = None
        try:
            if task.session_id:
                view = await self._open(task.session_id)
                if view.session.archived:
                    raise HubError("目标会话已归档")
            else:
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
            target_session_id = view.session.id
            if view.running:
                final_status = "skipped"
                final_error = "目标会话正在运行，本次跳过"
            else:
                self._start_input(view, task.prompt)
                running_task = view.task
                if running_task is not None:
                    await asyncio.shield(running_task)
                if view.state == "done":
                    final_status = "ok"
                elif view.state == "cancelled":
                    final_status = "skipped"
                    final_error = "任务已取消"
                else:
                    final_status = "failed"
                    final_error = "会话执行失败"
        except asyncio.CancelledError:
            final_status = "skipped"
            final_error = "服务停止"
            raise
        except Exception as exc:
            final_status = "failed"
            final_error = str(exc)
            _log.exception("定时任务执行失败 task=%s", task_id)
        finally:
            self._running_schedules.discard(task_id)

            def _mark_done(
                tasks: list[sched.ScheduleTask],
            ) -> tuple[list[sched.ScheduleTask], None]:
                cur_idx = sched.find_schedule_index(tasks, task_id)
                if cur_idx is None:
                    raise ValueError(f"未找到定时任务：{task_id}")
                cur_task = tasks[cur_idx]
                tasks[cur_idx] = cur_task.model_copy(
                    update={
                        "last_status": final_status,
                        "last_error": final_error,
                        "last_session_id": target_session_id or cur_task.last_session_id,
                    }
                )
                return tasks, None

            try:
                self.schedules, _, self._schedules_sig = sched.update_schedules_with_signature(
                    _mark_done
                )
                self._broadcast_schedules()
            except ValueError:
                pass
            if final_status == "ok":
                self._toast(f"定时任务「{task.name}」已完成")
            elif final_status == "failed":
                self._toast(f"定时任务「{task.name}」失败：{final_error or '未知错误'}", "error")
