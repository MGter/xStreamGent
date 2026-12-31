"""分支单轮执行（`Agent._run_branch_turn`）的阶段执行器（0038 38-R4）。

将 475 行的 `_run_branch_turn` 拆为 4 个职责单一的阶段：
1. `prepare_branch_turn` — 角色判定、子会话与模型解析、worktree 恢复与子 Agent 构造
2. `BranchHandoffRecorder` + `build_budget_supervisor` — 预算监督器与交接清单/进展证据持久化
3. `await_branch_execution` — 预算监控/软超时轻推协程启动与子任务超时/取消/异常调度
4. `finalize_branch_turn` + `build_branch_turn_result` — 共享读表回流、监控回收与结算收尾
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from xsgent.agent import background as _background_mod
from xsgent.agent.branch import (
    BranchEngine,
    BranchHandle,
    BranchTurnResult,
    RoleKind,
)
from xsgent.agent.branch.budget import BUDGET_THRESHOLDS, BudgetAction, BudgetSupervisor
from xsgent.agent.branch.handoff import (
    HandoffError,
    HandoffStore,
    build_manifest,
    collect_worktree_state,
)
from xsgent.agent.branch.run_trace import RunTrace
from xsgent.agent.branch.shared_reads import synthesize_timeout_handoff
from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY
from xsgent.agent.git_state import subpath_in_worktree
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.session import Session
from xsgent.agent.telemetry import ms_since, usage_to_dict
from xsgent.agent.tools import ToolRegistry
from xsgent.agent.worktrees import WorktreeError
from xsgent.llm import TokenUsage
from xsgent.status import StatusPhase

if TYPE_CHECKING:
    from xsgent.agent.loop import Agent

BranchRunStatus = Literal["completed", "failed", "timeout", "cancelled"]


@dataclass
class BranchTurnContext:
    """分支单轮执行准备阶段的上下文产物。"""

    child: Session
    child_agent: Agent
    child_registry: ToolRegistry
    handoff_root: Path
    prompt: str
    run_id: str | None
    run_trace: RunTrace | None
    timeout_seconds: float
    effective_timeout: float
    requested_timeout: float | None
    is_verifier: bool
    writer_generation: int | None = None


@dataclass
class BranchExecutionOutcome:
    """分支主任务等待结果。"""

    status: BranchRunStatus = "completed"
    answer: str = ""
    error: str | None = None
    completed_run: bool = False


async def prepare_branch_turn(
    agent: Agent,
    parent_session: Session,
    engine: BranchEngine,
    handle: BranchHandle,
    prompt: str,
    initial_messages: list[dict[str, Any]],
) -> BranchTurnContext | BranchTurnResult:
    """准备分支子会话、过滤工具注册表、恢复 worktree 并构造子 Agent。

    worktree 丢失时 fail-closed 返回失败的 ``BranchTurnResult``。
    """
    snap = handle.snapshot
    run_id = handle.current_run_id or None
    spec = handle.spawn_spec
    expert = agent._features.experts.get(snap.role) if snap.role else None
    is_verifier = handle.reviewer_of is not None or snap.role == "verifier"
    is_read_only_role = (
        expert is not None and expert.tools in ("inspect", "read_only")
    ) or is_verifier
    sandbox_cap: SandboxMode | None = SandboxMode.READ_ONLY if is_read_only_role else None

    child_role_kind: RoleKind
    if is_verifier:
        child_role_kind = "verifier"
    elif expert is not None and expert.tools == "read_only":
        child_role_kind = "explorer"
    else:
        child_role_kind = "branch"

    child = agent._resolve_or_create_branch_session(
        parent_session,
        handle,
        initial_messages,
        expert=expert,
        is_read_only_role=is_read_only_role,
        sandbox_cap=sandbox_cap,
    )

    child_model = snap.model
    child_effort = snap.reasoning_effort
    child_llm = agent._llm
    if agent._model_pool is not None and (
        child_model is not None or child_effort != agent._reasoning_effort
    ):
        child_llm = agent._model_pool.client_for(child_model, reasoning_effort=child_effort)

    resolved_model = getattr(child_llm, "model_name", None) or child_model or agent._model
    if isinstance(resolved_model, str) and resolved_model.strip() and not snap.model:
        snap.model = resolved_model.strip()
    engine.trace.model(snap, resolved_model)
    allowed_mcp = agent._allowed_mcp_servers(
        expert, list(spec.mcp_servers) if (spec and spec.mcp_servers is not None) else None
    )
    child_registry = agent._filter_child_registry(
        agent._registry, spec=expert, allowed_mcp=allowed_mcp
    )
    handoff_root: Path = agent._registry.root
    writer_generation = None
    handle.writer_generation = None
    if handle.worktree_id and agent._registry.remote is None:
        try:
            # Only inspect the checkout now. Acquire the durable run lease at
            # the last preparation step, so setup failures do not leave a writer.
            wt_rec = await asyncio.to_thread(agent._worktree_store.resolve, handle.worktree_id)
            handoff_root = wt_rec.to_worktree().path
            child_registry = child_registry.fork(
                root=subpath_in_worktree(wt_rec.to_worktree(), agent._registry.root)
            )
        except WorktreeError as exc:
            return BranchTurnResult(status="failed", answer="", error=f"worktree 不可用：{exc}")

    notes, child_mcp_notes = agent._build_branch_notes(
        parent_session,
        handle,
        expert=expert,
        is_verifier=is_verifier,
        allowed_mcp=allowed_mcp,
    )

    progress = parent_session.subagents.get(child.id)
    if progress is not None:
        progress["started_mono"] = time.monotonic()

    def on_child_status(phase: StatusPhase, detail: str) -> None:
        if not engine.record_phase(handle, run_id, phase, detail):
            return
        row = parent_session.subagents.get(child.id)
        if row is not None:
            row.update(phase=phase, detail=detail)
        if phase is StatusPhase.AWAITING_APPROVAL:
            agent._emit_status(StatusPhase.AWAITING_APPROVAL, f"[{snap.branch_id}] {detail}")

    child_max_turns, effective_timeout, requested_timeout = agent._compute_branch_limits(
        handle,
        expert=expert,
        is_verifier=is_verifier,
    )
    child_agent = agent._make_child_agent(
        child,
        label=snap.branch_id,
        llm=child_llm,
        model=child_model,
        effort=child_effort,
        registry=child_registry,
        notes=notes,
        mcp_notes=child_mcp_notes,
        max_turns=child_max_turns,
        on_status=on_child_status,
        branch_role_kind=child_role_kind,
        context_soft_limit=spec.context_soft_limit if spec is not None else None,
        take_interjections=lambda: engine.drain_run_inbox(handle, run_id),
        hard_steer_event=handle.hard_steer_event,
        on_envelope_injected=lambda env, step: engine.record_run_injected(
            handle, run_id, env, step
        ),
        on_step_action=lambda step, name, args, result: engine.record_run_action(
            handle, run_id, step, name, args, result
        ),
    )
    run_trace = engine.trace_for(run_id) if run_id else None
    child_agent._branch_run_id = run_id
    child_agent._cancel_trace = run_trace
    child_agent._shared_reads = agent._shared_reads
    agent._shared_reads.ingest_tracker(
        agent._registry.files, root=agent._registry.root, reader_branch="parent"
    )
    shared_brief = agent._shared_reads.format_brief(exclude_branch=snap.branch_id)
    effective_prompt = f"{shared_brief}\n\n{prompt}" if shared_brief else prompt

    verifier_token_limit = agent._branch_verifier_token_limit if is_verifier else None

    def _record_child_usage(total: TokenUsage) -> None:
        if not engine.record_usage(handle, usage_to_dict(total), run_id=run_id):
            return
        if verifier_token_limit is not None and int(total.total_tokens) > verifier_token_limit:
            raise RuntimeError(
                "verifier 单轮 token 超过上限"
                f"（{int(total.total_tokens)}/{verifier_token_limit}），已 fail-closed 熔断"
            )

    if handle.worktree_id and agent._registry.remote is None:
        if not run_id:
            await child_agent.aclose()
            return BranchTurnResult(status="failed", answer="", error="缺少写者 run identity")
        acquire_task = asyncio.create_task(asyncio.to_thread(
            agent._worktree_store.acquire_writer_run, handle.worktree_id,
            session_id=child.id, branch_id=snap.branch_id, run_id=run_id,
        ))
        try:
            wt_rec, lease = await asyncio.shield(acquire_task)
        except asyncio.CancelledError:
            # A cancelled asyncio await cannot stop a running Git/lease worker
            # thread. The branch must not claim trustworthy settlement.
            engine.mark_pending_settlement(handle, run_id)
            try:
                wt_rec, lease = await asyncio.shield(acquire_task)
                handle.writer_generation = lease.fencing_generation
                await engine.persist_pending_settlement(handle, run_id)
            except (asyncio.CancelledError, Exception):
                # The durable prepared/running lease (if written) prevents
                # another writer even when this cleanup is interrupted again.
                pass
            raise
        except WorktreeError as exc:
            # Busy/unknown is not a broken checkout. Never overwrite another
            # writer's durable state, and never fall back to the trunk.
            with contextlib.suppress(WorktreeError):
                current = await asyncio.to_thread(
                    agent._worktree_store.resolve, handle.worktree_id,
                )
                engine.record_worktree_state(handle, run_id, current.state, persist=True)
            with contextlib.suppress(Exception):
                await child_agent.aclose()
            return BranchTurnResult(status="failed", answer="", error=f"worktree 不可用：{exc}")
        writer_generation = lease.fencing_generation
        handle.writer_generation = writer_generation
        engine.record_worktree_state(handle, run_id, wt_rec.state)

    child.on_branch_usage = _record_child_usage
    return BranchTurnContext(
        child=child,
        child_agent=child_agent,
        child_registry=child_registry,
        handoff_root=handoff_root,
        prompt=effective_prompt,
        run_id=run_id,
        run_trace=run_trace,
        timeout_seconds=float(effective_timeout),
        effective_timeout=effective_timeout,
        requested_timeout=requested_timeout,
        is_verifier=is_verifier,
        writer_generation=writer_generation,
    )


class BranchHandoffRecorder:
    """封装分支交接清单持久化、进度证据采集与结算状态记录（设计 0030 P0-1）。"""

    def __init__(
        self,
        *,
        engine: BranchEngine,
        parent_session: Session,
        handle: BranchHandle,
        child: Session,
        handoff_root: Path,
        run_id: str | None,
        run_trace: RunTrace | None,
        policy_version: int,
    ) -> None:
        self._engine = engine
        self._parent_session = parent_session
        self._handle = handle
        self._child = child
        self._handoff_root = handoff_root
        self._run_id = run_id
        self._run_trace = run_trace
        self._policy_version = policy_version
        self._store = HandoffStore(handoff_root)
        self.pending_settlement: bool = False
        self.cleanup_ms: int = 0

    def _verification_refs(self) -> list[str]:
        return [
            str(r.get("report_id"))
            for r in getattr(self._child, "_verification_reports", [])
            if r.get("report_id")
        ][-5:]

    def _current_lease_epoch(self) -> int:
        branch_id = self._handle.snapshot.branch_id
        if not branch_id:
            return 0
        from xsgent.agent.toolchain.lease import TaskLeaseManager

        with contextlib.suppress(Exception):
            payload = TaskLeaseManager(self._handoff_root).status(branch_id)
            lease = (payload.get("leases") or {}).get(branch_id)
            if isinstance(lease, dict):
                return int(lease.get("epoch") or 0)
        return 0

    def progress_evidence(self) -> dict[str, Any]:
        state = collect_worktree_state(self._handoff_root)
        return {
            "head": state.get("head"),
            "dirty_digest": state.get("dirty_digest"),
            "verification": [
                [str(r.get("report_id") or ""), str(r.get("status") or "")]
                for r in getattr(self._child, "_verification_reports", [])[-3:]
            ],
        }

    def save(
        self,
        reason: str,
        *,
        settled: bool,
        elapsed_ms: int,
        remaining_ms: int,
    ) -> None:
        handoff_id = self._handle.handoff_id or self._store.reserve_handoff_id()
        if not self._engine.bind_run_handoff(self._handle, self._run_id, handoff_id):
            return
        revision = self._store.next_revision(handoff_id)
        pending_ids = [
            str(getattr(item, "id", ""))
            for item in self._handle.acceptance_items
            if getattr(item, "id", "")
        ]
        manifest, untracked = build_manifest(
            handoff_id=handoff_id,
            run_id=self._run_id or "",
            revision=revision,
            root=self._handoff_root,
            task_id=self._handle.snapshot.branch_id,
            worktree_id=self._handle.worktree_id,
            base_commit=(self._run_trace.base_commit if self._run_trace is not None else None),
            verification_refs=self._verification_refs(),
            pending_acceptance=pending_ids,
            inflight_effects=[],
            lease_epoch=self._current_lease_epoch(),
            elapsed_ms=elapsed_ms,
            remaining_ms=remaining_ms,
            settled=settled,
            pending_settlement=self.pending_settlement,
            policy_version=self._policy_version,
        )
        try:
            ref = self._store.save(manifest, untracked=untracked)
        except HandoffError as exc:
            self._parent_session.record_telemetry(
                "branch/handoff",
                {
                    "run_id": self._run_id,
                    "handoff_id": handoff_id,
                    "state": "save_failed",
                    "manifest_ref": None,
                    "epoch": manifest.lease_epoch,
                    "reason": f"{reason}:{exc.code}",
                    "evidence_refs": [],
                },
            )
            return
        self._parent_session.record_telemetry(
            "branch/handoff",
            {
                "run_id": self._run_id,
                "handoff_id": handoff_id,
                "state": "saved",
                "manifest_ref": ref,
                "epoch": manifest.lease_epoch,
                "reason": reason,
                "evidence_refs": [f"handoff:{manifest.handoff_id}:rev-{revision}"],
                "pending_settlement": self.pending_settlement,
                "cleanup_ms": self.cleanup_ms,
            },
        )


def build_budget_supervisor(
    agent: Agent,
    handle: BranchHandle,
    ctx: BranchTurnContext,
    *,
    policy_mode: str,
) -> BudgetSupervisor | None:
    """根据策略模式构建分支预算监督器，并绑定剩余预算查询器到子 Agent。"""
    if policy_mode == "off":
        return None
    budget_b_ms, hard_cap_ms = agent._branch_budget_ms(handle)
    budget_ms = int(budget_b_ms or round(float(ctx.effective_timeout) * 1000))
    extension_enabled = (
        policy_mode == "enforce"
        and not ctx.is_verifier
        and ctx.requested_timeout is None
        and agent._policy.branch_budget_extension_enabled
    )
    supervisor = BudgetSupervisor(
        budget_ms=budget_ms,
        hard_cap_ms=hard_cap_ms if extension_enabled else budget_ms,
        mode=policy_mode,
        extension_enabled=extension_enabled,
        extension_ms=int(agent._policy.branch_budget_extension_seconds) * 1000,
        policy_version=agent._policy.policy_version,
    )
    ctx.child_agent._remaining_budget_provider = lambda: supervisor.remaining_seconds()
    return supervisor


def start_branch_monitors(
    agent: Agent,
    parent_session: Session,
    engine: BranchEngine,
    handle: BranchHandle,
    ctx: BranchTurnContext,
    *,
    child_task: asyncio.Task[str],
    handoff: BranchHandoffRecorder,
    supervisor: BudgetSupervisor | None,
    policy_mode: str,
    expiry_event: asyncio.Event,
) -> tuple[asyncio.Task[None] | None, asyncio.Task[bool] | None, asyncio.Task[None] | None]:
    """启动预算监控、到期等待器与软超时收口轻推协程。"""
    snap = handle.snapshot

    async def _monitor_budget() -> None:
        assert supervisor is not None
        while not child_task.done():
            wake = supervisor.next_wake_seconds()
            await asyncio.sleep(min(max(wake, 0.005), 0.05))
            if child_task.done():
                return
            elapsed = supervisor.elapsed_ms()
            evidence: dict[str, Any] | None = None
            if any(
                label not in supervisor.fired and elapsed >= supervisor.budget_ms * frac
                for label, frac in BUDGET_THRESHOLDS
            ):
                with contextlib.suppress(Exception):
                    evidence = handoff.progress_evidence()
            phase_label = handle.snapshot.phase or "running"
            actions: list[BudgetAction] = supervisor.tick(phase=phase_label, evidence=evidence)
            for action in actions:
                parent_session.record_telemetry(
                    "branch/budget_checked",
                    action.event_payload(
                        ctx.run_id or "",
                        policy_version=agent._policy.policy_version,
                    ),
                )
                if action.threshold in ("50", "90") or action.decision == "wrap_up":
                    with contextlib.suppress(Exception):
                        handoff.save(
                            action.decision,
                            settled=False,
                            elapsed_ms=action.elapsed_ms,
                            remaining_ms=action.remaining_ms,
                        )
                if action.decision == "wrap_up":
                    agent._on_notice(f"[{snap.branch_id}] 预算进入收尾阶段，停止接收额外工作")
                    with contextlib.suppress(Exception):
                        engine.enqueue_run_notice(
                            handle, ctx.run_id,
                            "[预算收尾提醒] 剩余时间预算即将耗尽，请立即停止新探索，"
                            "汇总当前已验证结论、已修改文件与剩余未完成项并结束回合。",
                        )
                if action.decision == "expire":
                    if policy_mode == "enforce":
                        expiry_event.set()
                    return

    async def _soft_timeout_nudge() -> None:
        soft_delay = ctx.timeout_seconds * 0.8
        if soft_delay < 1.0:
            return
        await asyncio.sleep(soft_delay)
        if child_task.done():
            return
        with contextlib.suppress(Exception):
            engine.enqueue_run_notice(
                handle, ctx.run_id,
                "[软超时收口提醒] 已消耗 80% 时间预算，请立即停止新探索，"
                "用当前已获取的证据给出阶段性结论、已读/已改文件清单并结束回合。",
            )

    monitor_task: asyncio.Task[None] | None = None
    expiry_waiter: asyncio.Task[bool] | None = None
    soft_nudge_task: asyncio.Task[None] | None = None
    if supervisor is not None:
        monitor_task = asyncio.create_task(_monitor_budget())
        expiry_waiter = asyncio.create_task(expiry_event.wait())
    if ctx.timeout_seconds >= 5.0 and policy_mode != "enforce":
        soft_nudge_task = asyncio.create_task(_soft_timeout_nudge())
    return monitor_task, expiry_waiter, soft_nudge_task


async def await_branch_execution(
    engine: BranchEngine,
    handle: BranchHandle,
    ctx: BranchTurnContext,
    *,
    child_task: asyncio.Task[str],
    expiry_waiter: asyncio.Task[bool] | None,
    supervisor: BudgetSupervisor | None,
    policy_mode: str,
    outcome: BranchExecutionOutcome,
) -> None:
    """等待分支子任务完成，原地回填执行结果并统一处理预算到期、硬超时、父取消与异常。"""
    snap = handle.snapshot
    try:
        try:
            if policy_mode == "enforce" and expiry_waiter is not None:
                done, _ = await asyncio.wait(
                    {child_task, expiry_waiter}, return_when=asyncio.FIRST_COMPLETED
                )
                if child_task in done:
                    outcome.answer = child_task.result()
                    outcome.completed_run = True
                else:
                    outcome.status = "timeout"
                    elapsed_now = supervisor.elapsed_ms() if supervisor is not None else 0
                    outcome.error = f"执行超时（预算到期 {elapsed_now}ms）"
                    engine.mark_cancel(handle, "timeout", "timeout")
                    if ctx.run_trace is None:
                        ctx.child_agent.mark_cancel("timeout", "timeout")
                    if not child_task.done():
                        child_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await child_task
                    outcome.answer = synthesize_timeout_handoff(
                        ctx.child,
                        ctx.child_registry.files,
                        root=ctx.child_registry.root,
                        branch_id=snap.branch_id,
                        timeout_seconds=ctx.timeout_seconds,
                    )
            else:
                outcome.answer = await asyncio.wait_for(
                    asyncio.shield(child_task), timeout=ctx.timeout_seconds
                )
                outcome.completed_run = True
        except TimeoutError:
            outcome.status = "timeout"
            outcome.error = f"执行超时（超过 {ctx.timeout_seconds:g}s）"
            # 取消发起方先记录原因，再由子 Agent 写 turn/completed（首位控制事件胜出）
            engine.mark_cancel(handle, "timeout", "timeout")
            if ctx.run_trace is None:
                ctx.child_agent.mark_cancel("timeout", "timeout")
            if not child_task.done():
                child_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await child_task
            outcome.answer = synthesize_timeout_handoff(
                ctx.child,
                ctx.child_registry.files,
                root=ctx.child_registry.root,
                branch_id=snap.branch_id,
                timeout_seconds=ctx.timeout_seconds,
            )
        except asyncio.CancelledError:
            outcome.status = "cancelled"
            engine.mark_cancel(handle, "parent_cancelled", "parent")
            if ctx.run_trace is None:
                ctx.child_agent.mark_cancel("parent_cancelled", "parent")
            if not child_task.done():
                child_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await child_task
            raise
    except Exception as exc:
        outcome.status = "failed"
        outcome.error = f"{type(exc).__name__}: {exc}"


async def finalize_branch_turn(
    agent: Agent,
    parent_session: Session,
    engine: BranchEngine,
    handle: BranchHandle,
    ctx: BranchTurnContext,
    *,
    outcome: BranchExecutionOutcome,
    helper_tasks: tuple[
        asyncio.Task[None] | None,
        asyncio.Task[bool] | None,
        asyncio.Task[None] | None,
    ],
    handoff: BranchHandoffRecorder,
    supervisor: BudgetSupervisor | None,
) -> None:
    """分支退出清理：回流共享读表、取消监控任务、结算 worktree、清理后台写者与落盘最终交接清单。"""
    from xsgent.agent.loop import settle_branch_writers

    snap = handle.snapshot
    with contextlib.suppress(Exception):
        agent._shared_reads.ingest_tracker(
            ctx.child_registry.files,
            root=ctx.child_registry.root,
            reader_branch=snap.branch_id,
        )
    for helper_task in helper_tasks:
        if helper_task is not None and not helper_task.done():
            helper_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await helper_task
    # 取消会跳过正常返回；在任何可中断的清理前对账子会话累计值。
    ctx.child.on_branch_usage = None
    current_run = engine.reconcile_usage(handle, ctx.run_id, usage_to_dict(ctx.child.usage))
    # A branch may have owned jobs from an earlier turn; do not count unrelated
    # sibling or parent jobs merely because they started during this turn.
    cleanup_started = time.monotonic()
    cleanup_cancelled = False
    try:
        owner_ids = engine.writer_session_ids(handle)
        owned_job_ids = [
            jid for jid, job in _background_mod.JOBS.jobs.items()
            if job.session_id in owner_ids and job.returncode is None
        ]
        if owned_job_ids:
            handoff.pending_settlement = await settle_branch_writers(job_ids=owned_job_ids)
        if handle.worktree_id or outcome.status in ("timeout", "cancelled"):
            handoff.pending_settlement |= engine.has_unsettled_descendants(handle)
    except asyncio.CancelledError:
        cleanup_cancelled = True
        handoff.pending_settlement = True
    except Exception:
        handoff.pending_settlement = True
    async def persist_pending() -> None:
        handoff.pending_settlement = True
        if not current_run:
            return
        await engine.persist_pending_settlement(handle, ctx.run_id)
        if outcome.status == "completed":
            outcome.status = "failed"
            outcome.error = "后台写者或子分支尚未结算，禁止通过或交付"
    if handoff.pending_settlement:
        await persist_pending()
    handoff.cleanup_ms = ms_since(cleanup_started)
    try:
        if (
            current_run
            and handle.worktree_id
            and ctx.writer_generation is not None
            and agent._registry.remote is None
            and not handoff.pending_settlement
        ):
            finish_task = asyncio.create_task(asyncio.to_thread(
                agent._worktree_store.settle_writer_run,
                handle.worktree_id,
                ctx.writer_generation,
                message=f"branch {snap.branch_id}: {snap.description}",
                auto_discard_empty=(
                    outcome.completed_run and outcome.status == "completed"
                    and (snap.verify or not snap.keep_alive)
                ),
            ))
            try:
                rec = await asyncio.shield(finish_task)
                engine.record_worktree_state(handle, ctx.run_id, rec.state)
            except asyncio.CancelledError:
                cleanup_cancelled = True
                # A cancelled await does not stop the Git worker thread. Give it
                # a chance to settle before allowing the branch to finish.
                try:
                    rec = await asyncio.shield(finish_task)
                    engine.record_worktree_state(handle, ctx.run_id, rec.state)
                except (asyncio.CancelledError, Exception):
                    await persist_pending()
            except Exception:
                # Unknown partial Git effects are not a successful branch result.
                await persist_pending()
    finally:
        DEFAULT_FREEZE_REGISTRY.unlink_child(parent_session.id, ctx.child.id)
        with contextlib.suppress(Exception):
            await ctx.child_agent.aclose()
    if supervisor is not None or handoff.pending_settlement:
        # 最终清单在原写者退出、工具结算与 finish 后重采 HEAD 与脏态
        with contextlib.suppress(Exception):
            handoff.save(
                "pending_settlement" if handoff.pending_settlement else "final",
                settled=not handoff.pending_settlement,
                elapsed_ms=(
                    supervisor.elapsed_ms() if supervisor is not None else handoff.cleanup_ms
                ),
                remaining_ms=supervisor.remaining_ms() if supervisor is not None else 0,
            )

    if cleanup_cancelled:
        raise asyncio.CancelledError


def build_branch_turn_result(
    handle: BranchHandle,
    child: Session,
    outcome: BranchExecutionOutcome,
    *,
    extract_partial_fn: Callable[[Session, BranchHandle], str],
) -> BranchTurnResult:
    """汇总分支终态结果，超时/取消且无显式回答时提取并保留部分产出。"""
    answer = outcome.answer
    partial_preserved = False
    if outcome.status in ("timeout", "cancelled") and not answer.strip():
        partial = extract_partial_fn(child, handle)
        if partial:
            answer = partial
            partial_preserved = True
    return BranchTurnResult(
        status=outcome.status,
        answer=answer,
        error=outcome.error,
        usage=usage_to_dict(child.usage),
        partial_result_preserved=partial_preserved,
    )
