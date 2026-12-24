"""蜂群任务板（/swarm）：任务 + 共享消息板，带 revision/attempt 的领取语义。

参考 DSH Team 任务板（revision CAS、blockedBy DAG、writeScopes 只提示不加锁）与
Antigravity /swarm（共享 append-only 消息板、@mention 唤醒、verifier 验收），并按调研
文档（docs/research/subagents-and-task-board.md）的改进点实现：

- ``claim`` 只对 pending 且依赖全部完成的任务成功；每次领取 ``attempt`` 自增，
  ``complete`` / ``release`` 必须带当前 attempt（防止旧 worker 覆盖新结果）；
- worker 失败/超时由宿主 ``release``（不靠模型自觉），任务回到 pending 由别人重领；
- 完成后进入 ``in_review``（有验收员时），验收通过才 ``completed``，不通过退回 pending 并附反馈；
- 所有变化追加到 JSONL（会话目录下），并通知等待者（``wait_for_change``）。

单进程内用 asyncio.Lock 保证原子性；任务板生命周期跟随一次 /swarm 回合。
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

TaskStatus = Literal["pending", "in_progress", "in_review", "completed", "cancelled"]
MAX_TASKS = 200
MAX_POSTS = 2000
_MENTION = re.compile(r"@([A-Za-z0-9_.-]+)")


class BoardError(Exception):
    """任务板操作被拒绝；消息以稳定错误码开头，模型可据此重试。"""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


@dataclass
class BoardTask:
    id: str
    subject: str
    description: str = ""
    status: TaskStatus = "pending"
    owner: str | None = None
    attempt: int = 0
    revision: int = 1
    blocked_by: list[str] = field(default_factory=list)
    write_scopes: list[str] = field(default_factory=list)
    role: str | None = None  # 期望由哪类专家领取（提示，不强制）
    isolation: Literal["none", "worktree"] | None = None  # 任务级工作树隔离偏好
    worktree_id: str | None = None  # 绑定的唯一 worktree ID（退回重做时复用）
    result: str = ""
    feedback: str = ""  # 验收退回意见
    created_by: str = "coordinator"
    updated_at: str = field(default_factory=_now)
    created_mono: float = field(default_factory=time.monotonic)
    first_claimed_mono: float | None = None
    rejected_count: int = 0

    def line(self) -> str:
        owner = f" @{self.owner}" if self.owner else ""
        blocked = f" ⟂{','.join(self.blocked_by)}" if self.blocked_by else ""
        role = f" [{self.role}]" if self.role else ""
        wt = f" wt:{self.worktree_id}" if self.worktree_id else ""
        return f"{self.id} {self.status}{owner}{role}{blocked}{wt} r{self.revision}: {self.subject}"


@dataclass
class Post:
    seq: int
    author: str
    text: str
    mentions: list[str]
    at: str = field(default_factory=_now)


class TaskBoard:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.tasks: dict[str, BoardTask] = {}
        self.posts: list[Post] = []
        self._seq = 0
        self._lock = asyncio.Lock()
        self._changed = asyncio.Condition()
        self.version = 0  # 任意变化 +1，等待者据此判断有无新事件
        self.closed = False

    # ---- 持久化与通知 --------------------------------------------------------------

    def _append(self, event: dict[str, Any]) -> None:
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"at": _now(), **event}, ensure_ascii=False) + "\n")
        except OSError:
            pass  # 留底失败不影响运行

    async def _notify(self) -> None:
        self.version += 1
        async with self._changed:
            self._changed.notify_all()

    async def wait_for_change(self, since: int, timeout: float | None) -> bool:
        """等到 version 超过 since（或关闭）；超时返回 False。"""
        async with self._changed:
            try:
                await asyncio.wait_for(
                    self._changed.wait_for(lambda: self.version > since or self.closed),
                    timeout,
                )
            except TimeoutError:
                return False
        return True

    async def close(self) -> None:
        self.closed = True
        await self._notify()

    def _save(self, task: BoardTask, action: str, actor: str) -> None:
        task.updated_at = _now()
        self._append({"type": "task", "action": action, "actor": actor, "task": asdict(task)})

    def _get(self, task_id: str) -> BoardTask:
        task = self.tasks.get(task_id)
        if task is None:
            raise BoardError(f"TASK_NOT_FOUND：没有任务 {task_id}")
        return task

    # ---- 查询 ---------------------------------------------------------------------

    def is_ready(self, task: BoardTask) -> bool:
        return task.status == "pending" and all(
            self.tasks.get(dep) is not None and self.tasks[dep].status == "completed"
            for dep in task.blocked_by
        )

    def ready(self, role: str | None = None) -> list[BoardTask]:
        """可领取的任务：指定了角色的优先给同角色，未指定角色的谁都可以领。"""
        tasks = [task for task in self.tasks.values() if self.is_ready(task)]
        if role is None:
            return tasks
        own = [task for task in tasks if task.role == role]
        return own + [task for task in tasks if task.role is None]

    def in_review(self) -> list[BoardTask]:
        return [task for task in self.tasks.values() if task.status == "in_review"]

    def all_done(self) -> bool:
        return bool(self.tasks) and all(
            task.status in ("completed", "cancelled") for task in self.tasks.values()
        )

    def stuck(self) -> list[BoardTask]:
        """pending 但依赖里有取消的任务：永远不会就绪，需要协调者处理。"""
        return [
            task
            for task in self.tasks.values()
            if task.status == "pending"
            and any(self.tasks.get(dep, task).status == "cancelled" for dep in task.blocked_by)
        ]

    def render(self, *, posts: int = 8) -> str:
        counts: dict[str, int] = {}
        for task in self.tasks.values():
            counts[task.status] = counts.get(task.status, 0) + 1
        head = " · ".join(f"{status} {n}" for status, n in counts.items()) or "空"
        lines = [f"任务板（{head}）："]
        lines.extend(f"  {task.line()}" for task in self.tasks.values())
        if self.posts and posts:
            lines.append("最近消息：")
            lines.extend(f"  #{p.seq} @{p.author}: {p.text[:200]}" for p in self.posts[-posts:])
        return "\n".join(lines)

    def detail(self, task_id: str, *, summary_only: bool = False) -> str:
        task = self._get(task_id)
        parts = [task.line()]
        if task.description:
            desc = task.description
            if summary_only and len(desc) > 400:
                desc = desc[:399].rstrip() + "…（传 summary_only=false 查看全文）"
            parts.append(f"说明：{desc}")
        if task.write_scopes:
            parts.append(f"写入范围（提示，不是锁）：{', '.join(task.write_scopes)}")
            overlap = self.scope_overlaps(task)
            if overlap:
                parts.append(f"⚠ 与进行中的任务写入范围重叠：{', '.join(overlap)}")
        if task.worktree_id:
            parts.append(f"worktree_id：{task.worktree_id}")
        elif task.isolation:
            parts.append(f"隔离偏好：{task.isolation}")
        parts.append(f"attempt：{task.attempt}")
        if task.feedback:
            parts.append(f"验收退回意见：{task.feedback}")
        if task.result:
            result = task.result
            if summary_only and len(result) > 600:
                result = result[:599].rstrip() + "…（传 summary_only=false 查看全文）"
            parts.append(f"结果：{result}")
        return "\n".join(parts)

    def scope_overlaps(self, task: BoardTask) -> list[str]:
        result = []
        for other in self.tasks.values():
            if other.id == task.id or other.status != "in_progress":
                continue
            if any(
                a.startswith(b) or b.startswith(a)
                for a in task.write_scopes
                for b in other.write_scopes
            ):
                result.append(other.id)
        return result

    # ---- 变更 ---------------------------------------------------------------------

    async def create(
        self,
        subject: str,
        *,
        description: str = "",
        blocked_by: list[str] | None = None,
        write_scopes: list[str] | None = None,
        role: str | None = None,
        isolation: Literal["none", "worktree"] | None = None,
        actor: str = "coordinator",
    ) -> BoardTask:
        subject = subject.strip()
        if not subject:
            raise BoardError("TASK_INVALID：subject 不能为空")
        async with self._lock:
            if len(self.tasks) >= MAX_TASKS:
                raise BoardError(f"TASK_LIMIT：任务数已达上限 {MAX_TASKS}")
            deps = list(dict.fromkeys(blocked_by or []))
            for dep in deps:
                if dep not in self.tasks:
                    raise BoardError(f"TASK_INVALID：依赖的任务 {dep} 不存在")
            task = BoardTask(
                id=f"task-{len(self.tasks) + 1}",
                subject=subject,
                description=description.strip(),
                blocked_by=deps,
                write_scopes=[scope.strip().lstrip("./") for scope in write_scopes or []],
                role=role or None,
                isolation=isolation,
                created_by=actor,
            )
            self.tasks[task.id] = task  # 新任务只能依赖已有任务，天然无环
            self._save(task, "create", actor)
        await self._notify()
        return task

    async def set_worktree(self, task_id: str, worktree_id: str, actor: str = "host") -> BoardTask:
        """把工作树 ID 绑定到任务（退回重做或失败重领时复用）。"""
        async with self._lock:
            task = self._get(task_id)
            task.worktree_id = worktree_id
            task.revision += 1
            self._save(task, "bind_worktree", actor)
        await self._notify()
        return task

    async def claim(
        self, task_id: str, owner: str, expected_revision: int | None = None
    ) -> BoardTask:
        async with self._lock:
            task = self._get(task_id)
            if expected_revision is not None and expected_revision != task.revision:
                raise BoardError(
                    f"TASK_STALE_REVISION：{task_id} 当前 revision 是 {task.revision}，请先重新查看"
                )
            if task.status != "pending":
                raise BoardError(f"TASK_NOT_CLAIMABLE：{task_id} 状态是 {task.status}")
            if not self.is_ready(task):
                raise BoardError(f"TASK_BLOCKED：{task_id} 的依赖尚未全部完成")
            task.status = "in_progress"
            task.owner = owner
            task.attempt += 1
            if task.first_claimed_mono is None:
                task.first_claimed_mono = time.monotonic()
            task.revision += 1
            self._save(task, "claim", owner)
        await self._notify()
        return task

    def _check_owner(self, task: BoardTask, owner: str, attempt: int | None) -> None:
        if task.status != "in_progress" or task.owner != owner:
            raise BoardError(f"TASK_NOT_OWNER：{task.id} 不在 @{owner} 名下（{task.status}）")
        if attempt is not None and attempt != task.attempt:
            raise BoardError(
                f"TASK_STALE_ATTEMPT：{task.id} 已被重新领取（attempt {task.attempt}），"
                "你的结果作废"
            )

    async def complete(
        self, task_id: str, owner: str, result: str, *, attempt: int | None, review: bool
    ) -> BoardTask:
        async with self._lock:
            task = self._get(task_id)
            self._check_owner(task, owner, attempt)
            task.result = result.strip()[:8000]
            task.status = "in_review" if review else "completed"
            task.revision += 1
            self._save(task, "complete", owner)
        await self._notify()
        return task

    async def release(
        self, task_id: str, owner: str, reason: str, *, attempt: int | None
    ) -> BoardTask:
        async with self._lock:
            task = self._get(task_id)
            self._check_owner(task, owner, attempt)
            task.status = "pending"
            task.owner = None
            task.feedback = f"@{owner} 释放：{reason}"[:2000]
            task.revision += 1
            self._save(task, "release", owner)
        await self._notify()
        return task

    async def review(
        self, task_id: str, reviewer: str, *, approve: bool, feedback: str
    ) -> BoardTask:
        async with self._lock:
            task = self._get(task_id)
            if task.status != "in_review":
                raise BoardError(f"TASK_NOT_IN_REVIEW：{task_id} 状态是 {task.status}")
            if approve:
                task.status = "completed"
                task.feedback = ""
            else:
                task.status = "pending"
                task.owner = None
                task.rejected_count += 1
                task.feedback = f"@{reviewer} 退回：{feedback}"[:2000]
            task.revision += 1
            self._save(task, "approve" if approve else "reject", reviewer)
        await self._notify()
        return task

    async def update(
        self,
        task_id: str,
        actor: str,
        *,
        action: Literal["edit", "cancel", "reopen"],
        expected_revision: int | None = None,
        subject: str | None = None,
        description: str | None = None,
    ) -> BoardTask:
        """协调者的管理动作：改内容、取消、重开（completed/cancelled → pending）。"""
        async with self._lock:
            task = self._get(task_id)
            if expected_revision is not None and expected_revision != task.revision:
                raise BoardError(f"TASK_STALE_REVISION：{task_id} 当前 revision 是 {task.revision}")
            if action == "edit":
                if subject:
                    task.subject = subject.strip()
                if description is not None:
                    task.description = description.strip()
            elif action == "cancel":
                task.status = "cancelled"
                task.owner = None
            elif action == "reopen":
                task.status = "pending"
                task.owner = None
                if description:
                    task.feedback = description.strip()[:2000]
            task.revision += 1
            self._save(task, action, actor)
        await self._notify()
        return task

    async def post(self, author: str, text: str) -> Post:
        text = text.strip()
        if not text:
            raise BoardError("POST_INVALID：消息不能为空")
        async with self._lock:
            self._seq += 1
            post = Post(self._seq, author, text[:4000], _MENTION.findall(text))
            self.posts.append(post)
            del self.posts[:-MAX_POSTS]
            self._append({"type": "post", **asdict(post)})
        await self._notify()
        return post

    def posts_since(self, seq: int, *, mention: str | None = None) -> list[Post]:
        return [
            post
            for post in self.posts
            if post.seq > seq
            and (mention is None or mention in post.mentions or "all" in post.mentions)
        ]
