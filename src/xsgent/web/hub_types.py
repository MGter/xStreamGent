"""Web 层的公开共享类型与纯工具函数（供 hub.py 与 ops/*.py 共用，禁止被私有导入）。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from xsgent.agent.approval import ApprovalOutcome, ApprovalRequest
from xsgent.agent.ask import AskRequest, AskResponse
from xsgent.agent.session import Session, SessionError
from xsgent.app.session_tree import SessionTree
from xsgent.app.view.branch_names import branch_names
from xsgent.app.view.display import subagent_state
from xsgent.attachments import Attachment, extract_message_parts
from xsgent.status import StatusActivity, StatusPhase, activity_for_tool
from xsgent.web.transcript import Item, WebRenderer

MAX_CLIENT_QUEUE = 5000  # 浏览器跟不上时断开它，重连后拿完整快照
MAX_REQUEST_ID_LEN = 128  # 幂等请求号长度上限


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

    def __init__(self, *, client_ip: str = "") -> None:
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.client_ip: str = client_ip
        self.sessions: set[str] = set()
        self._dropped = False

    def send(self, event: dict[str, Any]) -> None:
        if self._dropped:
            return
        if self.queue.qsize() > MAX_CLIENT_QUEUE:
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
    suggestion_items: list[dict[str, Any]] = field(default_factory=list)
    suggestions_shown_at: float | None = None
    suggest_task: asyncio.Task[None] | None = None
    suggest_gen: int = 0
    subagents: list[dict[str, Any]] = field(default_factory=list)
    session_tree: SessionTree = field(default_factory=SessionTree)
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
        store = self.session.store
        if store is not None:
            try:
                return store.logical_size(self.session.id)
            except (SessionError, OSError):
                return 0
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
        """零磁盘 IO 收集当前会话所有运行中子代理摘要，顺序与 ``subagent_rows`` 一致。"""
        now_mono = time.monotonic()
        items: list[dict[str, Any]] = []
        names = branch_names(self.session.subagents)
        for child_id, row in reversed(list(self.session.subagents.items())):
            if not isinstance(row, dict) or str(row.get("status", "")) != "running":
                continue
            child_session = self.session.subagent_sessions.get(child_id)
            parent_id, depth = subagent_parent_and_depth(self.session, child_id, row)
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
                    "displayName": names[child_id],
                    "description": str(row.get("description") or ""),
                    "model": str(row.get("response_model") or row.get("model") or ""),
                    "role": str(row.get("role") or ""),
                    "status": "running",
                    "state": subagent_state(row)[0],
                    "phaseKind": infer_subagent_phase_kind(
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


def infer_subagent_phase_kind(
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


def subagent_parent_and_depth(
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


def list_drives() -> list[str]:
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


def text_arg(args: dict[str, Any], name: str, default: str = "") -> str:
    value = args.get(name, default)
    if not isinstance(value, str):
        raise HubError(f"参数 {name} 不合法")
    return value


def message_index(session: Session, item: Item) -> int | None:
    """找到会话消息里对应某个对话条目的下标（兼容实时对象引用与重放后的文本匹配）。"""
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
