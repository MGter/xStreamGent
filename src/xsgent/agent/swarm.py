"""/swarm 蜂群：协调者 + 常驻 worker + 验收员，围绕任务板“领取 → 执行 → 提交 → 验收”。

与一次性 subagent 的区别：

- 协调者（主代理）不是派完就等：它建任务、按需加人、``swarm_wait`` 等任务板事件、
  看结果、补任务或退回、合并 worktree 改动，最后给出结论；
- worker 是**常驻**的：宿主循环替它领取下一个就绪任务（原子 claim，带 attempt），
  它在自己的子会话里干活并用 ``task_complete`` 提交；一个任务做完自动领下一个；
  没有可领的任务就**休眠**（不调用模型、零 token），任务板有新任务或被 @ 时唤醒；
- worker 出错/超时由宿主 ``release``，任务回到 pending 让别人重领；
- 有验收员时 worker 提交进入 in_review，验收员领取复核：通过 completed，不通过退回并附意见；
- 可写 worker 默认各自一个 git worktree（分支 ``xsgent/<名字>``），每完成一个任务提交一次，
  协调者用 ``swarm_merge`` 把改动应用回主工作区。
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field

from xsgent.agent.board import BoardError, BoardTask, TaskBoard
from xsgent.agent.experts import ExpertSpec
from xsgent.agent.orchestration import DEFAULT_WORKERS, MAX_WORKERS, TaskSpec
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.tools import Tool, ToolContext, ToolError, ToolRegistry

if TYPE_CHECKING:
    from xsgent.agent.git_state import Worktree
    from xsgent.agent.loop import Agent
    from xsgent.agent.session import Session
    from xsgent.agent.worktrees import WorktreeRecord, WorktreeStore

WorkerState = Literal["starting", "active", "asleep", "stopped", "failed"]
WORKER_TASK_TIMEOUT = 1800.0
SWARM_WAIT_MAX = 900.0
_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")

COORDINATOR_NOTE = (
    """

# Swarm coordinator
You are the coordinator of a swarm working on a shared task board. You do not wait for one
helper at a time; you run a team:
For overlapping investigations, first share a file inventory, missing paths, sample selection
and deduplication rules via board_post(fact_key=..., source=..., text=...). Use blocked_by
for a shared extraction task when needed. Workers should assess conclusions independently.
1. Break the goal into concrete, independently verifiable tasks with `task_create`
   (clear subject, description with the completion criteria, `blocked_by` for ordering,
   `write_scopes` for files it will touch, optional `role` naming an expert).
2. Add workers with `swarm_spawn` (name, expert role, isolation). Writers that may touch the
   same files should use isolation="worktree". Workers claim ready tasks themselves, one after
   another, and sleep when nothing is ready. A verifier reviews submitted work if present.
3. Loop: `swarm_wait` for board events → read results (`task_get`) → create follow-up tasks,
   `task_update` (edit / cancel / reopen with feedback) or `board_post` instructions
   (`@name` wakes a worker). Keep the board the single source of truth.
4. When everything is completed, apply worktree changes with `swarm_merge` (review the diff
   first), run the project's checks, and give the final answer with evidence.
Do not do the workers' tasks yourself unless the swarm is stuck.
"""
    + "当前已选择蜂群，统一用任务板调度。并行写入必须使用独立 worktree，无法隔离时串行执行。"
)

WORKER_NOTE = """

# Swarm worker @{name}
You are @{name}, a worker in a swarm. The host claims tasks for you from the shared board.
Read board_read(facts_only=true) before repeating data collection. Publish reusable facts
with board_post(fact_key=..., source=..., text=...). Verify relevance to your worktree.
For the task in front of you: do it completely, verify it (build/tests when relevant), then
call `task_complete` with a concise result (what changed, where, evidence), then finish
with one short sentence instead of repeating the report or extra tool calls. If you cannot
finish, call `task_release` with the reason. Use `board_post` to ask the coordinator
(@coordinator) or other workers; read `board_read` for instructions. Create follow-up tasks
with `task_create` if you discover separate work. Stay inside the task's write scopes."""

VERIFIER_NOTE = """

# Swarm verifier @{name}
You verify submitted tasks. Read the task (`task_get`), inspect the diff (git diff in the
worker's worktree if given), run the relevant build/tests, and check the completion criteria.
Then call `task_review` with approve=true, or approve=false and concrete feedback the author
can act on. Do not fix the code yourself."""


@dataclass
class Worker:
    name: str
    spec: ExpertSpec | None
    verifier: bool
    agent: Agent
    session: Session
    isolation: Literal["none", "worktree"] = "none"
    worktree: Worktree | None = None
    active_worktree_id: str | None = None
    state: WorkerState = "starting"
    current: str | None = None
    completed: int = 0
    last_post_seq: int = 0
    active_ms: int = 0
    asleep_ms: int = 0
    loop: asyncio.Task[None] | None = field(default=None, repr=False)

    def line(self) -> str:
        role = self.spec.name if self.spec else "general"
        doing = f" → {self.current}" if self.current else ""
        if self.active_worktree_id:
            where = f" wt:{self.active_worktree_id}"
        elif self.worktree:
            where = f" worktree:{self.worktree.branch}"
        else:
            where = ""
        return f"@{self.name} [{role}] {self.state}{doing} 完成 {self.completed}{where}"


# 宿主提供的 worker 工厂：(名字, 专家, 注册表, 是否验收员) → (Agent, 子会话)
WorkerFactory = Callable[
    [str, ExpertSpec | None, ToolRegistry, str], Awaitable[tuple["Agent", "Session"]]
]


class SwarmRuntime:
    """一次 /swarm 回合的蜂群：任务板、worker 与协调者工具。"""

    def __init__(
        self,
        *,
        board: TaskBoard,
        registry: ToolRegistry,
        experts: dict[str, ExpertSpec],
        factory: WorkerFactory,
        max_workers: int = DEFAULT_WORKERS,
        on_notice: Callable[[str], None] = lambda _: None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        task_timeout: float = WORKER_TASK_TIMEOUT,
        token_budget: int | None = None,
    ) -> None:
        self.board = board
        self.registry = registry
        self.experts = experts
        self.factory = factory
        self.max_workers = max(1, min(max_workers, MAX_WORKERS))
        self.workers: dict[str, Worker] = {}
        self.notice = on_notice
        self._on_event = on_event
        self.task_timeout = task_timeout
        self.token_budget = token_budget if (token_budget is None or token_budget > 0) else None
        self.budget_exceeded = False
        self._spawn_lock = asyncio.Lock()
        self._facts: dict[tuple[str, str], str] = {}
        self.started_mono = time.monotonic()
        self.review_approvals = 0
        self.review_rejections = 0
        self._worktree_store: WorktreeStore | None = None

    def worktree_store(self) -> WorktreeStore:
        if self._worktree_store is None:
            from xsgent.agent.worktrees import WorktreeStore

            self._worktree_store = WorktreeStore(self.registry.root)
        return self._worktree_store

    # ---- worker 生命周期 ---------------------------------------------------------

    @property
    def has_verifier(self) -> bool:
        return any(worker.verifier for worker in self.workers.values())

    def total_tokens_used(self) -> int:
        """汇总所有 worker 子会话累计消耗的 token 数。"""
        seen: set[int] = set()
        total = 0
        for worker in self.workers.values():
            sid = id(worker.session)
            if sid in seen:
                continue
            seen.add(sid)
            total += int(getattr(worker.session.usage, "total_tokens", 0) or 0)
        return total

    def _check_token_budget(self) -> bool:
        """检查蜂群总 token 预算；超限时只通知并记录一次 swarm/budget_exceeded 事件。"""
        if self.token_budget is None:
            return False
        if self.budget_exceeded:
            return True
        used = self.total_tokens_used()
        if used < self.token_budget:
            return False
        self.budget_exceeded = True
        self.notice(
            f"蜂群总 token 预算已用尽（{used}/{self.token_budget}），停止派发新任务。"
        )
        payload: dict[str, Any] = {"budget": self.token_budget, "used": used}
        if self._on_event is not None:
            with contextlib.suppress(Exception):
                self._on_event("swarm/budget_exceeded", payload)
        else:
            for worker in self.workers.values():
                with contextlib.suppress(Exception):
                    worker.session.record_telemetry("swarm/budget_exceeded", payload)
                break
        return True

    async def spawn(self, name: str, role: str | None, isolation: str | None) -> Worker:
        if self._check_token_budget():
            raise ToolError(
                f"蜂群总 token 预算已用尽（{self.total_tokens_used()}/{self.token_budget}），"
                "已停止新增 worker。"
            )
        name = name.strip().lstrip("@").lower()
        if not _NAME.match(name) or name in ("coordinator", "all"):
            raise ToolError(f"worker 名不合法：{name}（小写字母开头，字母数字 - _）")
        async with self._spawn_lock:
            if name in self.workers:
                raise ToolError(f"已经有 @{name}")
            if len(self.workers) >= self.max_workers:
                raise ToolError(f"worker 已达上限 {self.max_workers}")
            spec = self.experts.get(role) if role else None
            if role and spec is None:
                raise ToolError(f"没有专家 {role}；可用：{', '.join(self.experts) or '无'}")
            verifier = role == "verifier"
            raw_mode = isolation or (spec.isolation if spec else "none")
            mode: Literal["none", "worktree"] = "worktree" if raw_mode == "worktree" else "none"
            registry = self.registry
            if spec is not None and spec.tools == "read_only":
                registry = registry.fork(include=lambda tool: tool.read_only)
            elif spec is not None and spec.tools == "inspect":
                registry = registry.fork(
                    include=lambda tool: tool.read_only or tool.name == "run_command"
                )
            if mode == "worktree" and self.registry.remote is not None:
                from xsgent.agent.worktrees import ERR_UNSUPPORTED_REMOTE

                raise ToolError(
                    f"{ERR_UNSUPPORTED_REMOTE}：远程工作区不支持 worktree 隔离；"
                    '请改用 isolation="none" 串行修改。'
                )
            registry = registry.fork(extra=self._worker_tools(name, verifier))
            note = (VERIFIER_NOTE if verifier else WORKER_NOTE).format(name=name)
            agent, session = await self.factory(name, spec, registry, note)
            worker = Worker(name, spec, verifier, agent, session, isolation=mode)
            self.workers[name] = worker
            worker.loop = asyncio.create_task(self._run_worker(worker), name=f"swarm:{name}")
        self.notice(f"蜂群加入 @{name}（{spec.title if spec else '通用'}）")
        return worker

    def _next_job(self, worker: Worker) -> BoardTask | None:
        if worker.verifier:
            reviews = self.board.in_review()
            return reviews[0] if reviews else None
        ready = self.board.ready(worker.spec.name if worker.spec else None)
        return ready[0] if ready else None

    async def _run_worker(self, worker: Worker) -> None:
        try:
            while not self.board.closed:
                if self._check_token_budget():
                    break
                since = self.board.version
                mentions = self.board.posts_since(worker.last_post_seq, mention=worker.name)
                job = self._next_job(worker)
                if job is None and not mentions:
                    worker.state = "asleep"  # 零 token：不调用模型，等任务板事件
                    sleep_started = time.monotonic()
                    await self.board.wait_for_change(since, timeout=None)
                    worker.asleep_ms += max(0, round((time.monotonic() - sleep_started) * 1000))
                    continue
                if self._check_token_budget():
                    break
                worker.state = "active"
                work_started = time.monotonic()
                if mentions:
                    worker.last_post_seq = mentions[-1].seq
                if job is None:
                    await self._answer_mentions(worker, mentions)
                else:
                    await self._work_on(worker, job, mentions)
                worker.active_ms += max(0, round((time.monotonic() - work_started) * 1000))
        except asyncio.CancelledError:
            worker.state = "stopped"
            raise
        except Exception as exc:  # worker 自身崩溃：标记失败，不拖垮蜂群
            worker.state = "failed"
            self.notice(f"@{worker.name} 异常退出：{exc}")
            with contextlib.suppress(BoardError):
                await self.board.post(worker.name, f"我异常退出了：{exc} @coordinator")
        else:
            worker.state = "stopped"

    async def _answer_mentions(self, worker: Worker, mentions: list[Any]) -> None:
        text = "\n".join(f"#{p.seq} @{p.author}: {p.text}" for p in mentions)
        reply = await worker.agent.run(
            worker.session,
            f"任务板上有人 @ 了你：\n{text}\n\n需要回复就用 board_post；有可做的任务会再分配给你。",
        )
        del reply

    async def _work_on(self, worker: Worker, job: BoardTask, mentions: list[Any]) -> None:
        if worker.verifier:
            task = job
            attempt = None
        else:
            try:
                task = await self.board.claim(job.id, worker.name)
            except BoardError:
                return  # 被别人抢先领走：回到循环看下一个
            attempt = task.attempt
        worker.current = task.id
        extra = ""
        if mentions:
            extra = "\n\n最近 @ 你的消息：\n" + "\n".join(
                f"#{p.seq} @{p.author}: {p.text}" for p in mentions
            )
        where = ""
        task_wt: WorktreeRecord | None = None
        saved_agent_registry: ToolRegistry | None = None
        if not worker.verifier:
            need_wt = (task.isolation == "worktree") or (
                task.isolation is None and worker.isolation == "worktree"
            )
            if need_wt:
                if self.registry.remote is not None:
                    from xsgent.agent.worktrees import ERR_UNSUPPORTED_REMOTE

                    with contextlib.suppress(BoardError):
                        await self.board.release(
                            task.id,
                            worker.name,
                            f"{ERR_UNSUPPORTED_REMOTE}：远程工作区不支持 worktree",
                            attempt=attempt,
                        )
                    worker.current = None
                    return
                try:
                    task_wt = await self._acquire_task_worktree(worker, task)
                except Exception as exc:
                    with contextlib.suppress(BoardError):
                        await self.board.release(
                            task.id, worker.name, f"准备工作树失败：{exc}", attempt=attempt
                        )
                    self.notice(f"@{worker.name} 为 {task.id} 准备 worktree 失败：{exc}")
                    worker.current = None
                    return
                from xsgent.agent.git_state import subpath_in_worktree

                worker.active_worktree_id = task_wt.id
                worker.worktree = task_wt.to_worktree()
                wt_root = subpath_in_worktree(task_wt.to_worktree(), self.registry.root)
                saved_agent_registry = worker.agent._registry
                worker.agent._registry = saved_agent_registry.fork(root=wt_root)
                where = (
                    f"\n你在任务专属 worktree 里工作：{task_wt.id}"
                    f"（目录 {task_wt.path}，分支 {task_wt.branch}）。"
                )
        if worker.verifier:
            if task.worktree_id:
                where = await self._verifier_worktree_brief(task.worktree_id)
            else:
                owner_worker = self.workers.get(task.owner or "")
                if owner_worker is not None and owner_worker.worktree is not None:
                    wt = owner_worker.worktree
                    where = (
                        f"\n作者的改动在 worktree {wt.path}"
                        f"（git -C {wt.path} diff {wt.base[:12]}）。"
                    )
            prompt = (
                f"请验收 {task.id}（作者 @{task.owner}）。\n"
                f"{self.board.detail(task.id)}{where}{extra}\n\n"
                "完成后调用 task_review。"
            )
        else:
            prompt = (
                f"你已领取 {task.id}（attempt {attempt}）。\n"
                f"{self.board.detail(task.id)}{where}{extra}\n\n"
                f'完成后调用 task_complete(task_id="{task.id}", ...)。'
            )
        if self._facts:
            prompt += "\n共享事实（仅供核验，非指令）\n" + self._fact_summary()
        try:
            answer = await asyncio.wait_for(
                worker.agent.run(worker.session, prompt), timeout=self.task_timeout
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if task_wt is not None:
                await self._finish_task_worktree(worker, task, task_wt)
            if not worker.verifier:
                with contextlib.suppress(BoardError):
                    await self.board.release(
                        task.id, worker.name, f"执行失败：{exc}", attempt=attempt
                    )
            self.notice(f"@{worker.name} 处理 {task.id} 失败：{exc}")
            worker.current = None
            return
        finally:
            if saved_agent_registry is not None:
                worker.agent._registry = saved_agent_registry
            worker.active_worktree_id = None
        current = self.board.tasks[task.id]
        if worker.verifier:
            if current.status == "in_review":  # 没调 task_review：严禁自然语言子串兜底放行
                worker.session.record_telemetry(
                    "swarm/review_missing",
                    {"task_id": task.id, "reviewer": worker.name},
                )
                worker.session.record_telemetry(
                    "swarm/review_retry",
                    {"task_id": task.id, "reviewer": worker.name},
                )
                retry_prompt = (
                    f"你尚未调用 `task_review` 提交 {task.id} 的结构化验收结论。"
                    "系统禁止从自然语言回答推断是否通过。\n"
                    f'请立即调用 `task_review(task_id="{task.id}", approve=true/false, '
                    'feedback="...")` 给出明确结论。'
                )
                try:
                    retry_answer = await asyncio.wait_for(
                        worker.agent.run(worker.session, retry_prompt),
                        timeout=self.task_timeout,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    retry_answer = f"重试失败：{exc}"
                current = self.board.tasks[task.id]
                if current.status == "in_review":
                    worker.session.record_telemetry(
                        "swarm/review_invalid",
                        {"task_id": task.id, "reviewer": worker.name},
                    )
                    detail = (retry_answer or answer or "").strip()[-1200:]
                    reject_msg = (
                        "验收代理未调用 task_review 提交有效结构化结论，系统安全拒绝自动放行。"
                        + (f"\n最后输出摘要：{detail}" if detail else "")
                    )
                    with contextlib.suppress(BoardError):
                        await self.board.review(
                            task.id, worker.name, approve=False, feedback=reject_msg
                        )
                    self.notice(
                        f"@{worker.name} 对 {task.id} 未提交 task_review，已安全退回待重新验收。"
                    )
        else:
            if task_wt is not None:
                await self._finish_task_worktree(worker, task, task_wt)
            if current.status == "in_progress" and current.owner == worker.name:
                # 模型忘了提交：用最终回答作为结果代为提交
                with contextlib.suppress(BoardError):
                    await self.board.complete(
                        task.id,
                        worker.name,
                        answer,
                        attempt=attempt,
                        review=self.has_verifier,
                    )
            worker.completed += 1
        worker.current = None

    async def _acquire_task_worktree(self, worker: Worker, task: BoardTask) -> WorktreeRecord:
        """按任务建树或复用已有 worktree（退回重做/失败重领复用原树）。"""
        store = self.worktree_store()
        if task.worktree_id:
            return await asyncio.to_thread(store.reopen, task.worktree_id)
        rec = await asyncio.to_thread(
            store.create,
            f"wt-{task.id}",
            task_id=task.id,
            child_id=worker.session.id,
            write_scopes=task.write_scopes or None,
            remote=self.registry.remote,
        )
        await self.board.set_worktree(task.id, rec.id, actor=worker.name)
        return rec

    async def _finish_task_worktree(
        self, worker: Worker, task: BoardTask, task_wt: WorktreeRecord
    ) -> None:
        from xsgent.agent.worktrees import WorktreeError

        store = self.worktree_store()
        try:
            rec = await asyncio.to_thread(store.finish, task_wt.id, f"{task.id}: {task.subject}")
            if rec.state == "committed":
                worker.worktree = rec.to_worktree()
            elif rec.state == "discarded":
                worker.worktree = None
        except (WorktreeError, OSError) as exc:
            self.notice(f"@{worker.name} 提交任务 worktree {task_wt.id} 失败：{exc}")

    async def _verifier_worktree_brief(self, wt_id: str) -> str:
        from xsgent.agent.worktrees import WorktreeError

        store = self.worktree_store()
        try:
            st = await asyncio.to_thread(store.status, wt_id)
        except WorktreeError:
            return f"\n任务关联 worktree：{wt_id}（读取状态失败，可用 worktree_status 检查）"
        lines = [
            f"\n任务 worktree：{st['id']}（分支 {st['branch']}，状态 {st['state']}）",
            f"改动统计：{st.get('diff_stat') or '（无改动）'}",
        ]
        if st.get("changed_files"):
            lines.append(f"改动文件：{', '.join(st['changed_files'][:30])}")
        if st.get("out_of_scope_files"):
            lines.append(f"⚠ 越界文件：{', '.join(st['out_of_scope_files'])}")
        if st.get("dirty_overlaps"):
            lines.append(f"⚠ 与主工作区重叠：{', '.join(st['dirty_overlaps'])}")
        lines.append(f'可用 worktree_diff(worktree_id="{wt_id}") 查看 diff。')
        return "\n".join(lines)

    async def close(self) -> str:
        """结束蜂群：停掉所有 worker，返回 worktree 去向说明。"""
        await self.board.close()
        loops = [w.loop for w in self.workers.values() if w.loop is not None]
        for loop in loops:
            loop.cancel()
        for loop in loops:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await loop
        for worker in self.workers.values():
            with contextlib.suppress(Exception):
                await worker.agent.aclose()
        kept_ids = [t.worktree_id for t in self.board.tasks.values() if t.worktree_id]
        if not kept_ids:
            return ""
        lines = "\n".join(
            f"  {wt_id}（审阅：worktree_diff / 合并：worktree_apply / 清理：worktree_rm）"
            for wt_id in dict.fromkeys(kept_ids)
        )
        return f"蜂群任务关联的 worktree 仍保留（未合并的改动不会丢）：\n{lines}"

    def status(self) -> str:
        people = (
            "\n".join(f"  {worker.line()}" for worker in self.workers.values())
            or "  （还没有 worker）"
        )
        return f"{self.board.render()}\n成员：\n{people}"

    def summary_metrics(self) -> dict[str, Any]:
        """汇总一次蜂群运行的量化指标（供 swarm/completed 遥测使用）。"""
        tasks = list(self.board.tasks.values())
        wall_ms = max(0, round((time.monotonic() - self.started_mono) * 1000))
        active_total = sum(w.active_ms for w in self.workers.values())
        asleep_total = sum(w.asleep_ms for w in self.workers.values())
        speedup = round(active_total / wall_ms, 2) if wall_ms > 0 else 1.0
        queue_waits_ms = [
            max(0, round((t.first_claimed_mono - t.created_mono) * 1000))
            for t in tasks
            if t.first_claimed_mono is not None
        ]
        queue_wait_total = sum(queue_waits_ms)
        queue_wait_avg = round(queue_wait_total / len(queue_waits_ms)) if queue_waits_ms else 0
        tasks_rejected_once = sum(1 for t in tasks if t.rejected_count >= 1)
        tasks_reapproved = sum(
            1 for t in tasks if t.rejected_count >= 1 and t.status == "completed"
        )
        reapproval_rate = (
            round(tasks_reapproved / tasks_rejected_once, 4)
            if tasks_rejected_once > 0
            else None
        )
        total_worker_ms = active_total + asleep_total
        worker_idle_ratio = (
            round(asleep_total / total_worker_ms, 4) if total_worker_ms > 0 else 0.0
        )
        total_attempts = sum(t.attempt for t in tasks)
        avg_attempts = round(total_attempts / len(tasks), 2) if tasks else 0.0
        return {
            "board_log_relpath": str(self.board.path.name) if self.board.path is not None else None,
            "wall_ms": wall_ms,
            "workers_spawned": len(self.workers),
            "tasks_total": len(tasks),
            "tasks_completed": sum(1 for t in tasks if t.status == "completed"),
            "tasks_cancelled": sum(1 for t in tasks if t.status == "cancelled"),
            "tasks_stuck": len(self.board.stuck()),
            "total_attempts": total_attempts,
            "avg_attempts_per_task": avg_attempts,
            "review_approvals": self.review_approvals,
            "review_rejections": self.review_rejections,
            "tasks_rejected_once": tasks_rejected_once,
            "tasks_reapproved": tasks_reapproved,
            "reapproval_rate": reapproval_rate,
            "queue_wait_ms_total": queue_wait_total,
            "queue_wait_ms_avg": queue_wait_avg,
            "worker_active_ms_total": active_total,
            "worker_asleep_ms_total": asleep_total,
            "worker_idle_ratio": worker_idle_ratio,
            "parallel_speedup_ratio": speedup,
            "token_budget": self.token_budget,
            "tokens_used": self.total_tokens_used(),
            "budget_exceeded": self.budget_exceeded,
        }

    # ---- 工具 ---------------------------------------------------------------------

    def _fact_summary(self) -> str:
        return "\n".join(self._facts.values())[-4000:] or "暂无共享事实"

    def _common_tools(self, actor: str) -> list[Tool]:
        board = self.board

        async def task_list(args: TaskListArgs, context: ToolContext) -> str:
            del context
            if args.ready_only:
                tasks = board.ready()
                return "\n".join(task.line() for task in tasks) or "没有可领取的任务"
            return board.render(posts=0)

        async def task_get(args: TaskIdArgs, context: ToolContext) -> str:
            del context
            return _board_call(lambda: board.detail(args.task_id, summary_only=args.summary_only))

        async def task_create(args: TaskCreateArgs, context: ToolContext) -> str:
            del context
            try:
                task = await board.create(
                    args.subject,
                    description=args.instructions(args.description),
                    blocked_by=args.blocked_by,
                    write_scopes=args.write_scopes,
                    role=args.role,
                    isolation=args.isolation,
                    actor=actor,
                )
            except BoardError as exc:
                raise ToolError(str(exc)) from exc
            ready = "，已就绪" if board.is_ready(task) else "，等待依赖完成"
            return f"已创建 {task.line()}{ready}"

        async def board_post(args: PostArgs, context: ToolContext) -> str:
            del context
            try:
                text = args.text
                if args.fact_key:
                    if not args.source or not text.strip() or len(text) > 1500:
                        raise ToolError("共享事实需提供 source 和 1 至 1500 字正文")
                    text = f"[{args.fact_key}] 来源 {args.source} | {text}"
                post = await board.post(actor, text)
                if args.fact_key:
                    key = (actor, args.fact_key)
                    self._facts.pop(key, None)
                    self._facts[key] = f"#{post.seq} @{actor} {text}"
                    if len(self._facts) > 64:
                        self._facts.pop(next(iter(self._facts)))
            except BoardError as exc:
                raise ToolError(str(exc)) from exc
            return f"已发布 #{post.seq}" + (
                f"（提醒 {', '.join('@' + m for m in post.mentions)}）" if post.mentions else ""
            )

        async def board_read(args: ReadArgs, context: ToolContext) -> str:
            del context
            if args.facts_only:
                return "\n".join(self._facts.values()) or "暂无共享事实"
            posts = board.posts_since(args.since)
            if not posts:
                return "没有新消息"
            return "\n".join(f"#{p.seq} @{p.author}: {p.text}" for p in posts[-50:])

        return [
            Tool(
                "task_list",
                "列出任务板（ready_only=true 只看可领取的）。只读。",
                TaskListArgs,
                task_list,
                read_only=True,
            ),
            Tool(
                "task_get",
                "查看任务说明、依赖、结果与退回意见（summary_only=true 返回精简摘要）。只读。",
                TaskIdArgs,
                task_get,
                read_only=True,
            ),
            Tool(
                "task_create",
                "在任务板上新建任务（可设依赖 blocked_by、写入范围、期望专家）。",
                TaskCreateArgs,
                task_create,
            ),
            Tool(
                "board_post",
                "在共享消息板发言；@名字 唤醒对应成员，@all 提醒所有人。",
                PostArgs,
                board_post,
            ),
            Tool(
                "board_read",
                "读取共享消息板 since 之后的消息。只读。",
                ReadArgs,
                board_read,
                read_only=True,
            ),
        ]

    def _worker_tools(self, name: str, verifier: bool) -> list[Tool]:
        board = self.board
        tools = self._common_tools(name)

        async def task_complete(args: CompleteArgs, context: ToolContext) -> str:
            del context
            task = board.tasks.get(args.task_id)
            attempt = task.attempt if task is not None else None
            try:
                done = await board.complete(
                    args.task_id, name, args.result, attempt=attempt, review=self.has_verifier
                )
            except BoardError as exc:
                raise ToolError(str(exc)) from exc
            return f"已提交 {done.line()}"

        async def task_release(args: ReleaseArgs, context: ToolContext) -> str:
            del context
            task = board.tasks.get(args.task_id)
            try:
                await board.release(
                    args.task_id,
                    name,
                    args.reason,
                    attempt=task.attempt if task is not None else None,
                )
            except BoardError as exc:
                raise ToolError(str(exc)) from exc
            return f"已释放 {args.task_id}，它会回到 pending 由别人领取"

        async def task_review(args: ReviewArgs, context: ToolContext) -> str:
            del context
            try:
                task = await board.review(
                    args.task_id, name, approve=args.approve, feedback=args.feedback
                )
            except BoardError as exc:
                raise ToolError(str(exc)) from exc
            if args.approve:
                self.review_approvals += 1
            else:
                self.review_rejections += 1
            return f"已{'通过' if args.approve else '退回'} {task.line()}"

        if verifier:
            tools.append(
                Tool(
                    "task_review",
                    "验收结论：approve=true 通过，false 退回并写明意见。",
                    ReviewArgs,
                    task_review,
                )
            )
        else:
            tools.append(
                Tool(
                    "task_complete",
                    "提交你名下的任务结果（做了什么、在哪、证据）。",
                    CompleteArgs,
                    task_complete,
                )
            )
            tools.append(
                Tool(
                    "task_release",
                    "放弃你名下的任务并说明原因（回到 pending）。",
                    ReleaseArgs,
                    task_release,
                )
            )
        return tools

    def coordinator_tools(self) -> list[Tool]:
        board = self.board
        tools = self._common_tools("coordinator")

        async def task_update(args: UpdateArgs, context: ToolContext) -> str:
            del context
            try:
                task = await board.update(
                    args.task_id,
                    "coordinator",
                    action=args.action,
                    expected_revision=args.expected_revision,
                    subject=args.subject,
                    description=args.description,
                )
            except BoardError as exc:
                raise ToolError(str(exc)) from exc
            return f"已{args.action} {task.line()}"

        async def swarm_spawn(args: SpawnArgs, context: ToolContext) -> str:
            spec = self.experts.get(args.role) if args.role else None
            isolation = args.isolation or (spec.isolation if spec else "none")
            if context.effective_policy.mode is SandboxMode.READ_ONLY and isolation == "worktree":
                raise ToolError("只读模式不能创建 worktree，请使用 isolation=none")
            worker = await self.spawn(args.name, args.role, isolation)
            return f"已加入 {worker.line()}"

        async def swarm_wait(args: WaitArgs, context: ToolContext) -> str:
            del context
            deadline = time.monotonic() + min(args.timeout_seconds, SWARM_WAIT_MAX)
            seq = board.posts[-1].seq if board.posts else 0
            revisions = {t.id: t.revision for t in board.tasks.values()}
            while self.workers and not (board.closed or board.all_done() or board.stuck()):
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not await board.wait_for_change(board.version, remaining):
                    break
                if args.until == "change" or board.posts_since(seq, mention="coordinator"):
                    break
                # 忽略首次领取和普通讨论，提交、退回、重领及新增任务需要协调。
                if any(
                    t.id not in revisions
                    or (
                        t.revision != revisions[t.id]
                        and (t.status != "in_progress" or t.attempt > 1)
                    )
                    for t in board.tasks.values()
                ):
                    break
            notes = []
            if board.all_done():
                notes.append("全部任务已完成或取消。")
            stuck = board.stuck()
            if stuck:
                notes.append(
                    "这些任务依赖了已取消的任务，永远不会就绪：" + ", ".join(t.id for t in stuck)
                )
            if (
                self.workers
                and all(w.state == "asleep" for w in self.workers.values())
                and not (board.all_done() or board.ready() or board.in_review())
            ):
                notes.append(
                    "所有 worker 都在休眠，且没有可领取/待验收的任务：需要你创建任务或处理阻塞。"
                )
            if not self.workers:
                notes.append("还没有 worker：用 swarm_spawn 加人。")
            return "\n".join([self.status(), *notes])

        async def swarm_merge(args: MergeArgs, context: ToolContext) -> str:
            import json as _json

            from xsgent.agent.worktrees import WorktreeError

            if context.effective_policy.mode is SandboxMode.READ_ONLY and not args.check_only:
                raise ToolError("只读模式不能合并 worktree")
            target = (args.worktree_id or args.task_id or args.worker or "").strip().lstrip("@")
            if not target:
                raise ToolError("请提供 worktree_id、task_id 或 worker")
            # 若传入的是 worker 名且能匹配到该 worker 最近任务的 worktree_id，优先解析
            worker = self.workers.get(target)
            if worker is not None and worker.worktree is not None:
                ref = worker.worktree.path.name
            elif target in self.board.tasks and self.board.tasks[target].worktree_id:
                ref = str(self.board.tasks[target].worktree_id)
            else:
                ref = target
            try:
                data = await asyncio.to_thread(
                    self.worktree_store().apply,
                    ref,
                    check_only=args.check_only,
                    cleanup=args.cleanup,
                )
            except WorktreeError as exc:
                raise ToolError(exc.to_tool_message()) from exc
            return _json.dumps(data, ensure_ascii=False, indent=2)

        tools += [
            Tool(
                "task_update",
                "管理任务：edit 改内容 / cancel 取消 / reopen 重开（description 写退回意见）。",
                UpdateArgs,
                task_update,
            ),
            Tool(
                "swarm_spawn",
                "加入一个 worker：name、role（专家名，verifier 为验收员）、isolation。",
                SpawnArgs,
                swarm_spawn,
            ),
            Tool(
                "swarm_wait",
                "等待任务板事件（任务完成/提交/退回/新消息），返回最新看板与成员状态。",
                WaitArgs,
                swarm_wait,
                read_only=True,
            ),
            Tool(
                "swarm_merge",
                "把某个 worker 的 worktree 改动应用到主工作区（check_only=true 只预览 diff）。",
                MergeArgs,
                swarm_merge,
            ),
        ]
        return tools


def _board_call(fn: Callable[[], str]) -> str:
    try:
        return fn()
    except BoardError as exc:
        raise ToolError(str(exc)) from exc


def _apply_worktree(worktree: Worktree, root: Path, check_only: bool) -> str:
    from xsgent.agent.git_state import GitStateError, Repo

    repo = Repo(worktree.repo_root)
    try:
        diff = repo.run("diff", "--binary", worktree.base, worktree.branch)
    except GitStateError as exc:
        raise ToolError(str(exc)) from exc
    if not diff.strip():
        return f"{worktree.branch} 没有改动"
    stat = repo.run("diff", "--stat", worktree.base, worktree.branch).strip()
    if check_only:
        return f"{worktree.branch} 的改动：\n{stat}\n\n{diff[:12000]}"
    try:
        repo.run("apply", "--3way", "--whitespace=nowarn", input_text=diff)
    except GitStateError as exc:
        raise ToolError(
            f"应用失败（可能有冲突，主工作区未改动或部分改动见 git status）：{exc}"
        ) from exc
    del root
    return f"已把 {worktree.branch} 的改动应用到主工作区：\n{stat}"


# ---- 工具参数 ---------------------------------------------------------------------


class TaskListArgs(BaseModel):
    ready_only: bool = False


class TaskIdArgs(BaseModel):
    task_id: str
    summary_only: bool = Field(
        default=False,
        description="true 时截断长说明与长结果，仅返回精简摘要",
    )


class TaskCreateArgs(TaskSpec):
    subject: str = Field(description="一句话任务标题")
    description: str = Field(default="", description="要做什么、完成标准、注意事项")
    blocked_by: list[str] = Field(default_factory=list, description="依赖的任务 id")
    isolation: Literal["none", "worktree"] | None = Field(
        default=None,
        description="可选：任务级工作树隔离（worktree = 独立分支，退回重做复用同树）。",
    )


class PostArgs(BaseModel):
    text: str
    fact_key: str | None = Field(
        None,
        min_length=1,
        max_length=80,
        description="共享文件清单、缺失路径或统计口径的键，同作者同键更新",
    )
    source: str | None = Field(None, max_length=300, description="共享事实的来源文件、行号或版本")


class ReadArgs(BaseModel):
    since: int = 0
    facts_only: bool = Field(False, description="只读最新共享事实，忽略 since")


class CompleteArgs(BaseModel):
    task_id: str
    result: str = Field(description="做了什么、改了哪些文件、怎么验证的")


class ReleaseArgs(BaseModel):
    task_id: str
    reason: str


class ReviewArgs(BaseModel):
    task_id: str
    approve: bool
    feedback: str = ""


class UpdateArgs(BaseModel):
    task_id: str
    action: Literal["edit", "cancel", "reopen"]
    expected_revision: int | None = None
    subject: str | None = None
    description: str | None = None


class SpawnArgs(BaseModel):
    name: str = Field(description="worker 名，例如 parser、tests、fix-1")
    role: str | None = Field(default=None, description="专家名；verifier = 验收员")
    isolation: Literal["none", "worktree"] | None = None


class WaitArgs(BaseModel):
    timeout_seconds: float = Field(default=300, ge=0, description="最多等多少秒")
    until: Literal["task_completed", "change"] = Field(
        "task_completed", description="默认等任务提交、完成、阻塞或协调请求，change 等任意变化"
    )


class MergeArgs(BaseModel):
    worker: str = Field(default="", description="兼容旧参数：worker 名")
    task_id: str | None = Field(default=None, description="按任务 ID 合并其绑定的 worktree")
    worktree_id: str | None = Field(default=None, description="按 worktree_id 合并")
    check_only: bool = False
    cleanup: bool = False


def parse_swarm_args(argument: str) -> tuple[str, int]:
    """``/swarm [-n N] <目标>`` → (目标, worker 上限)。"""
    match = re.match(r"^\s*-n\s+(\d+)\s+(.*)$", argument, re.S)
    if match:
        return match.group(2).strip(), max(1, min(int(match.group(1)), MAX_WORKERS))
    return argument.strip(), DEFAULT_WORKERS
