"""子 Agent 控制面与句柄化运行时（设计 0012 Phase 2）。

把原本“阻塞跑完只回最终文本”的一次性子代理升级为可寻址、可异步、可追问、可取消、
可离线查看快照与增量日志的轻量运行时：

- 状态快照：``<session_dir>/agents/<child_id>.json``（原子写）
- 槽位分离：只有 ``starting / running / awaiting_approval`` 占用 ``SubagentManager.max_active``；
  ``idle`` 句柄零 token 驻留，受独立上限 ``max_idle_agents``（默认 12）与 LRU 回收约束。
- 投递/唤醒分离：``send(ref, text, wake=False)`` 只写 inbox 不触发模型调用；
  ``wake=True`` 时 ``idle`` 句柄立即占槽位跑新一轮，``running`` 句柄写入 inbox 待轮末/边界消费。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from xsgent.agent.session import SessionStore, default_sessions_dir
from xsgent.agent.worktrees import atomic_write_json

AgentState = Literal[
    "starting",
    "running",
    "awaiting_approval",
    "idle",
    "completed",
    "failed",
    "timeout",
    "cancelled",
    "closed",
]
WaitUntil = Literal["done", "idle", "any"]

TERMINAL_STATES: frozenset[str] = frozenset(
    {"completed", "failed", "timeout", "cancelled", "closed"}
)
STEADY_STATES: frozenset[str] = TERMINAL_STATES | frozenset({"idle"})
ACTIVE_STATES: frozenset[str] = frozenset({"starting", "running", "awaiting_approval"})
DEFAULT_MAX_IDLE_AGENTS = 12

# 稳定错误码
ERR_AGENT_NOT_FOUND = "AGENT_NOT_FOUND"
ERR_AGENT_AMBIGUOUS = "AGENT_AMBIGUOUS"
ERR_AGENT_LIMIT_REACHED = "AGENT_LIMIT_REACHED"
ERR_AGENT_NOT_RESUMABLE = "AGENT_NOT_RESUMABLE"
ERR_HOST_NOT_RUNNING = "HOST_NOT_RUNNING"


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class AgentControlError(Exception):
    """带稳定错误码、原因和建议动作的子代理控制面异常。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        next_action: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}：{message}")
        self.code = code
        self.message = message
        self.next_action = next_action
        self.data = data or {}

    def to_envelope(self) -> dict[str, Any]:
        return {
            "ok": False,
            "data": self.data,
            "error": {"code": self.code, "message": self.message},
            "next_action": self.next_action,
        }

    def to_tool_message(self) -> str:
        msg = f"错误：{self.code}：{self.message}"
        if self.next_action:
            msg += f" 建议：{self.next_action}"
        return msg


@dataclass
class AgentSnapshot:
    agent_id: str  # 短标签（如 parser-1 / subagent-2）
    child_id: str  # 完整子会话 ID
    parent_session_id: str
    role: str | None = None
    description: str = ""
    model: str | None = None
    reasoning_effort: str | None = None
    state: AgentState = "starting"
    phase: str = "starting"
    detail: str = ""
    keep_alive: bool = False
    worktree_id: str | None = None
    worktree_state: str | None = None
    task_id: str | None = None
    pending_inbox: int = 0
    turns: int = 0
    usage: dict[str, int] = field(
        default_factory=lambda: {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    )
    started_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    last_error: str | None = None
    result_preview: str = ""
    child_session_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AgentSnapshot:
        return cls(
            agent_id=str(data.get("agent_id") or data.get("label") or data["child_id"]),
            child_id=str(data["child_id"]),
            parent_session_id=str(data.get("parent_session_id") or ""),
            role=data.get("role"),
            description=str(data.get("description") or ""),
            model=data.get("model"),
            reasoning_effort=data.get("reasoning_effort"),
            state=data.get("state", "completed"),
            phase=str(data.get("phase") or data.get("state") or ""),
            detail=str(data.get("detail") or ""),
            keep_alive=bool(data.get("keep_alive")),
            worktree_id=data.get("worktree_id"),
            worktree_state=data.get("worktree_state"),
            task_id=data.get("task_id"),
            pending_inbox=int(data.get("pending_inbox") or 0),
            turns=int(data.get("turns") or 0),
            usage=dict(
                data.get("usage") or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            ),
            started_at=str(data.get("started_at") or _now_iso()),
            updated_at=str(data.get("updated_at") or _now_iso()),
            last_error=data.get("last_error"),
            result_preview=str(data.get("result_preview") or ""),
            child_session_path=data.get("child_session_path"),
        )


@dataclass
class AgentEvent:
    seq: int
    at: str
    kind: str
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# 一轮执行的回调签名：(prompt) -> (status, answer, error, usage_dict)
TurnRunner = Callable[[str], Awaitable[tuple[AgentState, str, str | None, dict[str, int]]]]
CleanupCallback = Callable[[], Awaitable[None]]


@dataclass
class SubagentHandle:
    snapshot: AgentSnapshot
    run_turn: TurnRunner
    on_close: CleanupCallback | None = None
    acquire_slot: Callable[[], bool] | None = None
    release_slot: Callable[[], None] | None = None
    snapshot_path: Path | None = None
    inbox: deque[str] = field(default_factory=deque)
    events: list[AgentEvent] = field(default_factory=list)
    current_task: asyncio.Task[None] | None = None
    started_mono: float = field(default_factory=time.monotonic)
    last_active_mono: float = field(default_factory=time.monotonic)
    _seq: int = 0
    _slot_held: bool = False
    _event_cond: asyncio.Condition = field(default_factory=asyncio.Condition, repr=False)

    def add_event(
        self, kind: str, summary: str, detail: dict[str, Any] | None = None
    ) -> AgentEvent:
        self._seq += 1
        evt = AgentEvent(
            seq=self._seq, at=_now_iso(), kind=kind, summary=summary[:500], detail=detail or {}
        )
        self.events.append(evt)
        if len(self.events) > 500:
            del self.events[:-500]
        return evt

    def persist(self) -> None:
        self.snapshot.pending_inbox = len(self.inbox)
        self.snapshot.updated_at = _now_iso()
        if self.snapshot_path is not None:
            with contextlib.suppress(OSError):
                atomic_write_json(self.snapshot_path, self.snapshot.to_dict())

    def compact_row(self) -> dict[str, Any]:
        elapsed = (
            round(max(0.0, time.monotonic() - self.started_mono), 1)
            if self.snapshot.state in ACTIVE_STATES
            else None
        )
        return {
            "agent_id": self.snapshot.agent_id,
            "child_id": self.snapshot.child_id,
            "role": self.snapshot.role,
            "state": self.snapshot.state,
            "phase": self.snapshot.phase,
            "detail": self.snapshot.detail,
            "worktree_id": self.snapshot.worktree_id,
            "worktree_state": self.snapshot.worktree_state,
            "task_id": self.snapshot.task_id,
            "keep_alive": self.snapshot.keep_alive,
            "pending_inbox": len(self.inbox),
            "turns": self.snapshot.turns,
            "elapsed": elapsed,
            "usage": self.snapshot.usage,
            "result_preview": self.snapshot.result_preview[:240],
            "last_error": self.snapshot.last_error,
        }


class SubagentRuntime:
    """单会话（或委派树）内的子 Agent 句柄注册表与调度控制器。"""

    def __init__(
        self,
        *,
        max_idle_agents: int = DEFAULT_MAX_IDLE_AGENTS,
        snapshot_dir: Path | None = None,
    ) -> None:
        self.max_idle_agents = max(1, max_idle_agents)
        self.snapshot_dir = snapshot_dir
        self._handles: dict[str, SubagentHandle] = {}  # key = child_id
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._changed = asyncio.Condition()

    @property
    def handles(self) -> dict[str, SubagentHandle]:
        return self._handles

    def _spawn_bg(self, coro: Awaitable[Any]) -> None:
        with contextlib.suppress(RuntimeError):
            task = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

    def _notify(self) -> None:
        async def _pulse() -> None:
            async with self._changed:
                self._changed.notify_all()

        self._spawn_bg(_pulse())

    async def _notify_async(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    def register(
        self,
        snapshot: AgentSnapshot,
        run_turn: TurnRunner,
        *,
        on_close: CleanupCallback | None = None,
        acquire_slot: Callable[[], bool] | None = None,
        release_slot: Callable[[], None] | None = None,
        slot_held: bool = False,
        snapshot_dir: Path | None = None,
    ) -> SubagentHandle:
        target_dir = snapshot_dir or self.snapshot_dir
        snap_path = target_dir / f"{snapshot.child_id}.json" if target_dir is not None else None
        handle = SubagentHandle(
            snapshot=snapshot,
            run_turn=run_turn,
            on_close=on_close,
            acquire_slot=acquire_slot,
            release_slot=release_slot,
            snapshot_path=snap_path,
            _slot_held=slot_held,
        )
        self._handles[snapshot.child_id] = handle
        handle.add_event("created", f"子代理 {snapshot.agent_id} 创建：{snapshot.description}")
        handle.persist()
        return handle

    def resolve(self, ref: str) -> SubagentHandle:
        needle = ref.strip().lstrip("@")
        if not needle:
            raise AgentControlError(
                ERR_AGENT_NOT_FOUND,
                "未提供 agent_id",
                next_action="用 agent_list 查看可用句柄",
            )
        if needle in self._handles:
            return self._handles[needle]
        matches = [
            h
            for h in self._handles.values()
            if needle in (h.snapshot.agent_id, h.snapshot.child_id, h.snapshot.task_id)
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            candidates = [
                {
                    "agent_id": h.snapshot.agent_id,
                    "child_id": h.snapshot.child_id,
                    "state": h.snapshot.state,
                }
                for h in matches
            ]
            raise AgentControlError(
                ERR_AGENT_AMBIGUOUS,
                f"标识符 {needle} 匹配到 {len(matches)} 个子代理",
                next_action="请改用完整的 child_id 或唯一的 agent_id",
                data={"candidates": candidates},
            )
        raise AgentControlError(
            ERR_AGENT_NOT_FOUND,
            f"找不到子代理：{needle}",
            next_action="用 agent_list 查询可用句柄",
        )

    def active_handles(self) -> list[dict[str, Any]]:
        return [
            h.compact_row() for h in self._handles.values() if h.snapshot.state in ACTIVE_STATES
        ]

    def _evict_idle_if_needed(self) -> None:
        idles = [h for h in self._handles.values() if h.snapshot.state == "idle"]
        if len(idles) <= self.max_idle_agents:
            return
        idles.sort(key=lambda h: h.last_active_mono)
        overflow = len(idles) - self.max_idle_agents
        for h in idles[:overflow]:
            h.snapshot.state = "closed"
            h.snapshot.phase = "closed"
            h.snapshot.detail = "LRU 自动回收"
            h.add_event("closed", "idle 数量超限，按 LRU 自动关闭（有改动 worktree 已保留）")
            h.persist()
            if h.on_close is not None:
                self._spawn_bg(h.on_close())

    def _release_slot(self, handle: SubagentHandle) -> None:
        if handle._slot_held:
            handle._slot_held = False
            if handle.release_slot is not None:
                with contextlib.suppress(RuntimeError):
                    handle.release_slot()

    def start_turn(self, handle: SubagentHandle, prompt: str) -> asyncio.Task[None]:
        """在后台 task 中运行一轮；若调用方未占槽位则先尝试占槽。"""
        if not handle._slot_held and handle.acquire_slot is not None:
            if not handle.acquire_slot():
                raise AgentControlError(
                    ERR_AGENT_LIMIT_REACHED,
                    "活跃子代理执行槽位已满（不排队）",
                    next_action="先调用 agent_wait 等待活跃句柄结束，或自行处理",
                    data={"active": self.active_handles()},
                )
            handle._slot_held = True
        # 同步切到 running/starting，避免 send(wake=True) 后紧接 wait() 误判为旧稳态
        handle.snapshot.state = "starting"
        handle.snapshot.phase = "starting"
        handle.last_active_mono = time.monotonic()

        async def _runner() -> None:
            pending_prompt: str | None = prompt
            while pending_prompt is not None:
                handle.snapshot.state = "running"
                handle.snapshot.phase = "running"
                handle.snapshot.turns += 1
                handle.last_active_mono = time.monotonic()
                handle.add_event("turn_started", f"第 {handle.snapshot.turns} 轮开始")
                handle.persist()
                await self._notify_async()
                try:
                    status, answer, error, usage = await handle.run_turn(pending_prompt)
                except asyncio.CancelledError:
                    handle.snapshot.state = "cancelled"
                    handle.snapshot.phase = "cancelled"
                    handle.snapshot.last_error = "调用被取消"
                    handle.add_event("cancelled", "调用被取消")
                    self._release_slot(handle)
                    handle.persist()
                    await self._notify_async()
                    raise
                except Exception as exc:
                    status = "failed"
                    answer = ""
                    error = f"{type(exc).__name__}：{exc}"
                    usage = dict(handle.snapshot.usage)

                handle.snapshot.usage = dict(usage)
                handle.snapshot.last_error = error
                if answer.strip():
                    handle.snapshot.result_preview = answer.strip()[:800]
                handle.last_active_mono = time.monotonic()
                if status == "completed" and handle.snapshot.keep_alive:
                    # 只有本轮完成后仍有已唤醒的 inbox 才继续；此处默认消费完所有已排队消息
                    if handle.inbox:
                        merged = "\n\n".join(handle.inbox)
                        handle.inbox.clear()
                        pending_prompt = f"[补充消息]\n{merged}"
                        handle.add_event("inbox_consumed", "轮末自动消费待处理 inbox 消息")
                        continue
                    handle.snapshot.state = "idle"
                    handle.snapshot.phase = "idle"
                    handle.snapshot.detail = ""
                    handle.add_event("idle", f"第 {handle.snapshot.turns} 轮完成，进入 idle 驻留")
                    self._release_slot(handle)
                    handle.persist()
                    self._evict_idle_if_needed()
                    await self._notify_async()
                    return
                if status == "completed":
                    handle.snapshot.state = "completed"
                    handle.snapshot.phase = "completed"
                    handle.add_event("completed", f"完成：{handle.snapshot.result_preview[:160]}")
                else:
                    handle.snapshot.state = status
                    handle.snapshot.phase = status
                    handle.add_event(status, error or status)
                self._release_slot(handle)
                handle.persist()
                await self._notify_async()
                return

        task = asyncio.create_task(_runner(), name=f"agent:{handle.snapshot.agent_id}")
        handle.current_task = task
        return task

    def list(self, *, state: str | None = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for h in self._handles.values():
            if state and h.snapshot.state != state:
                continue
            rows.append(h.compact_row())
        return rows[::-1]

    def status(self, ref: str) -> dict[str, Any]:
        h = self.resolve(ref)
        return {
            **h.compact_row(),
            "parent_session_id": h.snapshot.parent_session_id,
            "description": h.snapshot.description,
            "model": h.snapshot.model,
            "reasoning_effort": h.snapshot.reasoning_effort,
            "started_at": h.snapshot.started_at,
            "updated_at": h.snapshot.updated_at,
            "event_count": len(h.events),
        }

    def logs(self, ref: str, *, since: int = 0, tail: int = 15) -> dict[str, Any]:
        h = self.resolve(ref)
        items = [e for e in h.events if e.seq > since]
        if tail > 0 and len(items) > tail:
            items = items[-tail:]
        next_since = h.events[-1].seq if h.events else since
        return {
            "agent_id": h.snapshot.agent_id,
            "child_id": h.snapshot.child_id,
            "state": h.snapshot.state,
            "events": [e.to_dict() for e in items],
            "next_since": next_since,
        }

    def send(self, ref: str, text: str, *, wake: bool = True) -> dict[str, Any]:
        h = self.resolve(ref)
        body = text.strip()
        if not body:
            raise AgentControlError(
                ERR_AGENT_NOT_FOUND,
                "发送内容不能为空",
            )
        if h.snapshot.state in TERMINAL_STATES:
            wt_hint = (
                f"（可复用其 worktree_id={h.snapshot.worktree_id}）"
                if h.snapshot.worktree_id
                else ""
            )
            raise AgentControlError(
                ERR_AGENT_NOT_RESUMABLE,
                f"子代理 {h.snapshot.agent_id} 已处于终态 {h.snapshot.state}"
                f"，不能继续追问{wt_hint}",
                next_action="新建 subagent 继续任务" + wt_hint,
                data={
                    "agent_id": h.snapshot.agent_id,
                    "state": h.snapshot.state,
                    "worktree_id": h.snapshot.worktree_id,
                },
            )
        woken = False
        if h.snapshot.state == "idle" and wake:
            self.start_turn(h, body)
            woken = True
            h.add_event("send_wake", f"唤醒并投递：{body[:160]}")
        else:
            h.inbox.append(body)
            h.add_event("send_queued", f"写入 inbox（wake={wake}）：{body[:160]}")
            h.persist()
        return {
            "agent_id": h.snapshot.agent_id,
            "child_id": h.snapshot.child_id,
            "state": h.snapshot.state,
            "queued": not woken,
            "woken": woken,
            "pending_inbox": len(h.inbox),
        }

    async def wait(
        self,
        refs: list[str],
        *,
        until: WaitUntil = "done",
        timeout_seconds: float = 300.0,
    ) -> dict[str, Any]:
        targets = [self.resolve(r) for r in refs]
        if not targets:
            return {"reached": [], "pending": [], "timed_out": False}

        def _is_done(h: SubagentHandle) -> bool:
            if until == "idle":
                return h.snapshot.state in ("idle", *TERMINAL_STATES)
            return h.snapshot.state in STEADY_STATES

        def _satisfied() -> bool:
            if until == "any":
                return any(_is_done(h) for h in targets)
            return all(_is_done(h) for h in targets)

        timed_out = False
        if not _satisfied():
            async with self._changed:
                try:
                    await asyncio.wait_for(
                        self._changed.wait_for(_satisfied),
                        timeout=max(0.0, timeout_seconds),
                    )
                except TimeoutError:
                    timed_out = True
        reached = [h.compact_row() for h in targets if _is_done(h)]
        pending = [h.compact_row() for h in targets if not _is_done(h)]
        return {
            "reached": reached,
            "pending": pending,
            "timed_out": timed_out,
        }

    async def stop(self, ref: str, *, close: bool = False) -> dict[str, Any]:
        h = self.resolve(ref)
        task = h.current_task
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._release_slot(h)
        if close:
            h.snapshot.state = "closed"
            h.snapshot.phase = "closed"
            h.snapshot.keep_alive = False
            h.add_event("closed", "已关闭句柄（保留有改动的 worktree）")
            if h.on_close is not None:
                with contextlib.suppress(Exception):
                    await h.on_close()
        elif h.snapshot.state in ACTIVE_STATES:
            h.snapshot.state = "cancelled"
            h.snapshot.phase = "cancelled"
            h.add_event("cancelled", "已停止当前执行")
        h.persist()
        await self._notify_async()
        return {
            "agent_id": h.snapshot.agent_id,
            "child_id": h.snapshot.child_id,
            "state": h.snapshot.state,
            "worktree_id": h.snapshot.worktree_id,
            "worktree_state": h.snapshot.worktree_state,
        }

    async def aclose(self) -> None:
        tasks = [
            h.current_task
            for h in self._handles.values()
            if h.current_task and not h.current_task.done()
        ]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        for h in self._handles.values():
            self._release_slot(h)
            if h.on_close is not None:
                with contextlib.suppress(Exception):
                    await h.on_close()


# ---- 离线快照与日志读取（供 CLI `xsgent agent list/status/logs` 使用） ----------------


def _iter_agent_snapshot_files(
    *, session_id: str | None = None, sessions_dir: Path | None = None
) -> list[Path]:
    root = sessions_dir or default_sessions_dir()
    if not root.is_dir():
        return []
    if session_id:
        folder = root / session_id / "agents"
        return sorted(folder.glob("*.json")) if folder.is_dir() else []
    return sorted(root.glob("*/agents/*.json"))


def load_agent_snapshots(
    *,
    session_id: str | None = None,
    state: str | None = None,
    sessions_dir: Path | None = None,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in _iter_agent_snapshot_files(session_id=session_id, sessions_dir=sessions_dir):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or "child_id" not in data:
            continue
        snap = AgentSnapshot.from_dict(data)
        if state and snap.state != state:
            continue
        rows.append(snap.to_dict())
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return rows


def find_agent_snapshot(
    ref: str, *, session_id: str | None = None, sessions_dir: Path | None = None
) -> dict[str, Any]:
    needle = ref.strip().lstrip("@")
    rows = load_agent_snapshots(session_id=session_id, sessions_dir=sessions_dir)
    matches = [
        r for r in rows if needle in (r.get("agent_id"), r.get("child_id"), r.get("task_id"))
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise AgentControlError(
            ERR_AGENT_AMBIGUOUS,
            f"标识符 {needle} 匹配到 {len(matches)} 个子代理快照",
            next_action="指定 --session 或使用完整 child_id",
            data={
                "candidates": [
                    {
                        "agent_id": m["agent_id"],
                        "child_id": m["child_id"],
                        "parent_session_id": m["parent_session_id"],
                    }
                    for m in matches[:10]
                ]
            },
        )
    raise AgentControlError(
        ERR_AGENT_NOT_FOUND,
        f"找不到子代理快照：{needle}",
        next_action="用 xsgent agent list 查看可用句柄",
    )


def read_agent_logs_offline(
    ref: str,
    *,
    since: int = 0,
    tail: int = 15,
    session_id: str | None = None,
    sessions_dir: Path | None = None,
) -> dict[str, Any]:
    snap = find_agent_snapshot(ref, session_id=session_id, sessions_dir=sessions_dir)
    store = SessionStore(sessions_dir) if sessions_dir is not None else SessionStore()
    child_path_str = snap.get("child_session_path")
    jsonl_path = Path(child_path_str) if child_path_str else store.path_for(str(snap["child_id"]))
    events: list[dict[str, Any]] = []
    if jsonl_path.is_file():
        seq = 0
        with jsonl_path.open("r", encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    entry = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(entry, dict):
                    continue
                seq += 1
                if seq <= since:
                    continue
                etype = str(entry.get("type") or "")
                summary = ""
                if etype == "message":
                    msg = entry.get("message") or {}
                    role = msg.get("role", "")
                    content = str(msg.get("content") or "")
                    tool_calls = msg.get("tool_calls") or []
                    if tool_calls:
                        names = [
                            str((tc.get("function") or {}).get("name") or "") for tc in tool_calls
                        ]
                        summary = f"[{role}] 调用工具: {', '.join(names)}"
                    elif role == "tool":
                        summary = f"[tool] {content[:200]}"
                    else:
                        summary = f"[{role}] {content[:240]}"
                elif etype in ("tool/executed", "subagent/started", "subagent/completed", "error"):
                    summary = json.dumps(entry, ensure_ascii=False)[:260]
                else:
                    continue
                events.append(
                    {"seq": seq, "at": entry.get("at") or "", "kind": etype, "summary": summary}
                )
        next_since = seq
    else:
        next_since = since
    if tail > 0 and len(events) > tail:
        events = events[-tail:]
    return {
        "agent_id": snap["agent_id"],
        "child_id": snap["child_id"],
        "state": snap["state"],
        "events": events,
        "next_since": next_since,
    }
