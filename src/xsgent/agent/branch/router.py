"""异步决策分叉 SignalRouter（设计 0017 §4.3）。

职责：
- 接收 `signal_emit(route="auto")` 的 `hop=0` 信号，后台异步调用无工具单轮
  Structured Output（`ROUTE_PLAN_SCHEMA`），绝不阻塞 Trunk 或探索分支。
- 五条硬护栏（全部由 Harness 确定性强制）：
  1. 独立路由槽位池（`max_active_routers`，与 `max_active_branches` 完全分离）；
  2. Debounce 批合并（普通信号 `debounce_ms`，`falsified`/`blocker` 0ms 直通）；
  3. 单跳无工具（仅收 `hop=0`，投递强制 `hop=1`，物理杜绝递归路由）；
  4. 两档上下文（`Clean Micro-Fork` / `Snapshot Fork`）+ 零活跃目标短路优化；
  5. 同源 `fact_key` 冷却去重 + 投递前二次校验与防自环 + 剪枝权限护栏。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from xsgent.agent.branch.engine import BranchEngine, sanitize_fork_messages
from xsgent.agent.branch.models import (
    BRANCH_LIMIT_REACHED,
    BRANCH_NOT_RESUMABLE,
    MAX_LEDGER_SUMMARY_CHARS,
    ROUTE_PLAN_SCHEMA,
    TERMINAL_STATES,
    BranchControlError,
    InboxEnvelope,
    RoutePlan,
    Signal,
)
from xsgent.agent.branch.schemas import ROUTER_PROMPT
from xsgent.agent.decision_trace import trace_decision
from xsgent.agent.structured import StructuredOutputError, generate_structured
from xsgent.agent.telemetry import usage_to_dict
from xsgent.config import DEFAULT_MAX_CONTEXT_TOKENS
from xsgent.llm import LLM, TokenUsage

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

DEFAULT_MAX_ACTIVE_ROUTERS = 2
DEFAULT_ROUTER_DEBOUNCE_MS = 800
DEFAULT_ROUTER_EFFORT = "low"
DEFAULT_ROUTER_TIMEOUT_SECONDS = 30.0
DEFAULT_ROUTER_COOLDOWN_SECONDS = 5.0
DEFAULT_ROUTER_MAX_ATTEMPTS = 2
MAX_TRUNK_GOAL_CHARS = 500

HIGH_PRIORITY_SIGNAL_KINDS: frozenset[str] = frozenset({"falsified", "blocker"})
HIGH_VALUE_TRUNK_KINDS: frozenset[str] = frozenset({"falsified", "blocker", "pivot"})

RouterLLMFactory = Callable[[str | None, str | None], LLM]
RouterUsageCallback = Callable[[TokenUsage, str | None, int], None]


def _normalize_summary(text: str) -> str:
    return " ".join(text.split()).lower()


def _format_signal_payload(sig: Signal) -> dict[str, Any]:
    return {
        "id": sig.id,
        "source_branch": sig.source_branch,
        "kind": sig.kind,
        "confidence": sig.confidence,
        "source": sig.source,
        "fact_key": sig.fact_key,
        "target_hint": list(sig.target_hint),
        "summary": sig.summary,
    }


def _format_delivered_text(sig: Signal, adapted_hint: str) -> str:
    return (
        f"类型：{sig.kind} | 置信度：{sig.confidence} | 来源：{sig.source}\n"
        f"发现：{sig.summary}\n"
        f"针对你的建议：{adapted_hint}"
    )


def _pick_signal_for_target(batch: list[Signal], target_branch_id: str) -> Signal:
    candidates = [s for s in batch if s.source_branch != target_branch_id]
    if not candidates:
        return batch[-1]
    hinted = [s for s in candidates if target_branch_id in s.target_hint]
    if hinted:
        return hinted[-1]
    high = [s for s in candidates if s.kind in HIGH_PRIORITY_SIGNAL_KINDS]
    if high:
        return high[-1]
    return candidates[-1]


class SignalRouter:
    """无状态单轮异步决策分叉路由器：独立槽位、Debounce 合并、防风暴与透明记账。"""

    def __init__(
        self,
        *,
        engine: BranchEngine | None = None,
        llm: LLM | None = None,
        llm_factory: RouterLLMFactory | None = None,
        router_model: str | None = None,
        router_effort: str | None = DEFAULT_ROUTER_EFFORT,
        max_active_routers: int = DEFAULT_MAX_ACTIVE_ROUTERS,
        debounce_ms: int = DEFAULT_ROUTER_DEBOUNCE_MS,
        cooldown_seconds: float = DEFAULT_ROUTER_COOLDOWN_SECONDS,
        timeout_seconds: float = DEFAULT_ROUTER_TIMEOUT_SECONDS,
        max_attempts: int = DEFAULT_ROUTER_MAX_ATTEMPTS,
        max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,
        trunk_system_prompt_provider: Callable[[], str] | None = None,
        on_usage: RouterUsageCallback | None = None,
    ) -> None:
        if max_active_routers < 1:
            raise ValueError("max_active_routers 必须是正整数")
        if debounce_ms < 0:
            raise ValueError("debounce_ms 不能为负数")
        if cooldown_seconds < 0:
            raise ValueError("cooldown_seconds 不能为负数")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必须是正数")
        if max_attempts < 1:
            raise ValueError("max_attempts 必须是正整数")

        self._engine: BranchEngine | None = None
        self._llm = llm
        self._llm_factory = llm_factory
        self._owned_llm: LLM | None = None
        self.router_model = router_model
        self.router_effort = router_effort
        self.max_active_routers = max_active_routers
        self.debounce_ms = debounce_ms
        self.cooldown_seconds = cooldown_seconds
        self.timeout_seconds = timeout_seconds
        self.max_attempts = max_attempts
        self.max_context_tokens = max_context_tokens
        self._trunk_system_prompt_provider = trunk_system_prompt_provider
        self._on_usage = on_usage

        self._buffer: list[Signal] = []
        self._active_routers = 0
        self._router_seq = 0
        self._debounce_task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._cooldown_cache: dict[tuple[str, str], tuple[float, str]] = {}
        self._closed = False
        self._idle_event: asyncio.Event | None = None

        if engine is not None:
            self.attach(engine)

    # ---- 属性与挂载 ---------------------------------------------------------------

    @property
    def active_routers(self) -> int:
        return self._active_routers

    @property
    def buffered_count(self) -> int:
        return len(self._buffer)

    def attach(self, engine: BranchEngine) -> None:
        """挂载到 BranchEngine，接管 route='auto' 的后台路由。"""
        self._engine = engine
        engine.attach_router(self)

    def _get_idle_event(self) -> asyncio.Event:
        if self._idle_event is None:
            self._idle_event = asyncio.Event()
            if self._is_idle():
                self._idle_event.set()
        return self._idle_event

    def _is_idle(self) -> bool:
        return (
            self._active_routers == 0
            and not self._buffer
            and self._debounce_task is None
            and not self._tasks
        )

    def _update_idle_state(self) -> None:
        if self._idle_event is None:
            return
        if self._is_idle():
            self._idle_event.set()
        else:
            self._idle_event.clear()

    def _resolve_llm(self) -> tuple[LLM, str | None]:
        if self._llm_factory is not None:
            if self._owned_llm is None:
                self._owned_llm = self._llm_factory(self.router_model, self.router_effort)
            model_name = getattr(self._owned_llm, "model_name", None) or self.router_model
            return self._owned_llm, model_name
        if self._llm is None:
            raise RuntimeError("SignalRouter 未配置 llm 或 llm_factory")
        model_name = getattr(self._llm, "model_name", None) or self.router_model
        return self._llm, model_name

    # ---- 入队、冷却去重、Debounce 与独立槽位调度 -----------------------------------

    def _is_cooled_down(self, signal: Signal) -> bool:
        if not signal.fact_key or self.cooldown_seconds <= 0:
            return False
        key = (signal.source_branch, signal.fact_key)
        norm = _normalize_summary(signal.summary)
        now = time.monotonic()
        prev = self._cooldown_cache.get(key)
        if prev is not None and (now - prev[0]) < self.cooldown_seconds and prev[1] == norm:
            return True
        self._cooldown_cache[key] = (now, norm)
        return False

    def enqueue(self, signal: Signal) -> None:
        """非阻塞接收一条信号（仅接受 hop=0；冷却重复自动去重；高优 0ms 直通）。"""
        if self._closed or self._engine is None:
            return
        if signal.hop != 0:
            # 单跳硬护栏：hop >= 1 物理拒绝再次进入路由
            return
        if self._is_cooled_down(signal):
            return

        self._buffer.append(signal)
        self._update_idle_state()

        if signal.kind in HIGH_PRIORITY_SIGNAL_KINDS or self.debounce_ms <= 0:
            self._cancel_debounce()
            self._flush()
            return

        if self._debounce_task is None:
            with contextlib.suppress(RuntimeError):
                self._debounce_task = asyncio.create_task(
                    self._debounce_wait(), name="signal-router-debounce"
                )
                self._update_idle_state()

    def _cancel_debounce(self) -> None:
        task, self._debounce_task = self._debounce_task, None
        if task is not None and not task.done():
            task.cancel()

    async def _debounce_wait(self) -> None:
        try:
            await asyncio.sleep(self.debounce_ms / 1000.0)
        except asyncio.CancelledError:
            return
        self._debounce_task = None
        self._flush()
        self._update_idle_state()

    def _flush(self) -> None:
        if self._closed or self._engine is None:
            self._buffer.clear()
            self._update_idle_state()
            return
        while self._buffer and self._active_routers < self.max_active_routers:
            batch = self._buffer
            self._buffer = []
            self._router_seq += 1
            router_id = f"rt-{self._router_seq}"
            self._active_routers += 1
            try:
                task = asyncio.create_task(
                    self._run_batch(router_id, batch),
                    name=f"signal-router:{router_id}",
                )
            except RuntimeError:
                self._active_routers -= 1
                self._buffer = batch + self._buffer
                break
            self._tasks.add(task)
            task.add_done_callback(self._on_task_done)
        self._update_idle_state()

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        self._update_idle_state()

    # ---- 短路优化与载荷组装 -------------------------------------------------------

    def _eligible_registry(self, engine: BranchEngine) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for item in engine.list():
            if item["state"] in TERMINAL_STATES:
                continue
            bid = str(item["branch_id"])
            try:
                detail = engine.status(bid)
            except BranchControlError:
                continue
            rows.append(
                {
                    "branch_id": bid,
                    "role": detail.get("role"),
                    "state": detail.get("state"),
                    "hypothesis": detail.get("hypothesis") or "",
                    "stale": bool(detail.get("stale", False)),
                    "recent_actions": list(detail.get("recent_actions") or []),
                    "signals_emitted": int(detail.get("signals_emitted") or 0),
                    "depends_on": list(detail.get("depends_on") or []),
                    "worktree_id": detail.get("worktree_id"),
                }
            )
        return rows

    def _try_short_circuit(
        self,
        engine: BranchEngine,
        router_id: str,
        batch: list[Signal],
        registry: list[dict[str, Any]],
    ) -> bool:
        sources = {s.source_branch for s in batch}
        # 若存在任意非终态分支且本批包含非该分支自己发出的信号，则不可短路
        has_other_target = any(
            any(s.source_branch != row["branch_id"] for s in batch) for row in registry
        )
        if has_other_target:
            return False

        signal_ids = [s.id for s in batch]
        escalated = False
        if sources == {"trunk"}:
            reason = "无活跃或可唤醒目标分支，仅记录事实账本"
        else:
            src = next(iter(sources))
            high_val = [
                s for s in batch if s.kind in HIGH_VALUE_TRUNK_KINDS or s.confidence == "high"
            ]
            if high_val:
                lines = [
                    f"- [{s.id}] ({s.kind}, {s.confidence}, 来源: {s.source}) {s.summary}"
                    for s in high_val
                ]
                urgency = (
                    "hard"
                    if any(s.kind in HIGH_PRIORITY_SIGNAL_KINDS for s in high_val)
                    else "soft"
                )
                engine.enqueue_trunk_envelope(
                    InboxEnvelope(
                        id=engine.next_envelope_id(),
                        kind="branch_escalation",
                        sender=src,
                        text="无其他活跃兄弟分支，高价值信号直转主干：\n" + "\n".join(lines),
                        urgency=urgency,
                        signal_id=high_val[-1].id,
                        hop=1,
                    )
                )
                escalated = True
                reason = f"无其他兄弟分支，已确定性将 {len(high_val)} 条高价值信号直转 Trunk"
            else:
                reason = "无其他兄弟分支且无高价值信号，仅记录事实账本"

        self._record_decision(
            engine,
            router_id=router_id,
            signal_ids=signal_ids,
            mode="short_circuit",
            delivered=[],
            stale=[],
            skipped=[],
            escalated=escalated,
            latency_ms=0,
            tokens=0,
            reason=reason,
        )
        return True

    def _build_messages(
        self,
        engine: BranchEngine,
        batch: list[Signal],
        registry: list[dict[str, Any]],
    ) -> tuple[str, list[ChatCompletionMessageParam]]:
        use_snapshot = any(s.fork_context for s in batch)
        goal = engine.trunk_goal.strip()
        if len(goal) > MAX_TRUNK_GOAL_CHARS:
            goal = goal[: MAX_TRUNK_GOAL_CHARS - 1] + "…"
        facts_summary = engine.ledger.render_summary(MAX_LEDGER_SUMMARY_CHARS)
        payload = {
            "trunk_goal": goal,
            "facts_summary": facts_summary,
            "branches": registry,
            "signals": [_format_signal_payload(s) for s in batch],
        }
        payload_text = json.dumps(payload, ensure_ascii=False, indent=2)
        if not use_snapshot:
            messages: list[ChatCompletionMessageParam] = cast(
                "list[ChatCompletionMessageParam]",
                [
                    {"role": "system", "content": ROUTER_PROMPT},
                    {"role": "user", "content": payload_text},
                ],
            )
            return "micro_fork", messages

        # Snapshot Fork：基于安全清洗后的父消息副本（含系统提示词）尾部追加，绝不污染/回写 Trunk
        prefix = sanitize_fork_messages(
            engine.trunk_messages(),
            max_context_tokens=self.max_context_tokens,
            instruction=None,
        )
        head: list[dict[str, Any]] = []
        if self._trunk_system_prompt_provider is not None:
            sys_prompt = self._trunk_system_prompt_provider()
            if sys_prompt:
                head.append({"role": "system", "content": sys_prompt})
        tail = (
            f"{ROUTER_PROMPT}\n\n"
            "以下是当前分支表与本批待路由信号，请严格只输出符合 ROUTE_PLAN_SCHEMA 的 JSON 对象：\n"
            f"{payload_text}"
        )
        messages = cast(
            "list[ChatCompletionMessageParam]",
            [*head, *prefix, {"role": "user", "content": tail}],
        )
        return "snapshot_fork", messages

    # ---- 单批执行、二次校验与异常降级 ----------------------------------------------

    async def _run_batch(self, router_id: str, batch: list[Signal]) -> None:
        engine = self._engine
        if engine is None:
            self._active_routers = max(0, self._active_routers - 1)
            self._update_idle_state()
            return
        started = time.monotonic()
        mode = "snapshot_fork" if any(s.fork_context for s in batch) else "micro_fork"
        signal_ids = [s.id for s in batch]
        model_name: str | None = self.router_model
        try:
            registry = self._eligible_registry(engine)
            if self._try_short_circuit(engine, router_id, batch, registry):
                return

            # 预算前置护栏：已超限时跳过路由 LLM 调用，防止打穿全局 token_budget
            if (
                engine.token_budget is not None
                and engine.total_tokens_used() >= engine.token_budget
            ):
                self._record_decision(
                    engine,
                    router_id=router_id,
                    signal_ids=signal_ids,
                    mode="budget_exceeded",
                    delivered=[],
                    stale=[],
                    skipped=[],
                    escalated=False,
                    latency_ms=0,
                    tokens=0,
                    reason=(
                        f"已达全局 token 预算上限（{engine.total_tokens_used()}/"
                        f"{engine.token_budget}），跳过路由 LLM 调用"
                    ),
                )
                return

            mode, messages = self._build_messages(engine, batch, registry)
            llm, model_name = self._resolve_llm()
            with trace_decision(
                engine.emit_event,
                "branch_router",
                model_name,
                router_id=router_id,
                mode=mode,
                sources=list(dict.fromkeys(s.source_branch for s in batch)),
            ) as trace:
                result = await asyncio.wait_for(
                    generate_structured(
                        llm,
                        messages,
                        ROUTE_PLAN_SCHEMA,
                        max_attempts=self.max_attempts,
                    ),
                    timeout=self.timeout_seconds,
                )
                latency_ms = max(0, round((time.monotonic() - started) * 1000))
                self._account_usage(
                    engine,
                    result.usage,
                    model_name=model_name,
                    latency_ms=latency_ms,
                    router_id=router_id,
                    mode=mode,
                    status="ok",
                    attempts=result.attempts,
                )
                trace.response_model = result.response_model
                trace.attempts = result.attempts
                plan = RoutePlan.from_dict(result.value)
                recipients = await self._apply_plan(
                    engine,
                    router_id=router_id,
                    batch=batch,
                    mode=mode,
                    plan=plan,
                    latency_ms=latency_ms,
                    tokens=result.usage.total_tokens,
                )
                trace.summary = f"{', '.join(recipients) or '未投递'} · {plan.reason}"
        except asyncio.CancelledError:
            raise
        except StructuredOutputError as exc:
            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            self._account_usage(
                engine,
                exc.usage,
                model_name=model_name,
                latency_ms=latency_ms,
                router_id=router_id,
                mode=mode,
                status="error",
                attempts=exc.attempts,
                error=str(exc)[:200],
            )
            self._record_failure(
                engine,
                router_id=router_id,
                signal_ids=signal_ids,
                mode=mode,
                latency_ms=latency_ms,
                tokens=exc.usage.total_tokens,
                error=f"StructuredOutputError: {exc}",
            )
        except TimeoutError:
            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            self._account_usage(
                engine,
                TokenUsage(),
                model_name=model_name,
                latency_ms=latency_ms,
                router_id=router_id,
                mode=mode,
                status="error",
                attempts=0,
                error=f"timeout after {self.timeout_seconds}s",
            )
            self._record_failure(
                engine,
                router_id=router_id,
                signal_ids=signal_ids,
                mode=mode,
                latency_ms=latency_ms,
                tokens=0,
                error=f"TimeoutError: 超过 {self.timeout_seconds}s",
            )
        except Exception as exc:
            latency_ms = max(0, round((time.monotonic() - started) * 1000))
            self._account_usage(
                engine,
                TokenUsage(),
                model_name=model_name,
                latency_ms=latency_ms,
                router_id=router_id,
                mode=mode,
                status="error",
                attempts=0,
                error=f"{type(exc).__name__}: {exc}"[:200],
            )
            self._record_failure(
                engine,
                router_id=router_id,
                signal_ids=signal_ids,
                mode=mode,
                latency_ms=latency_ms,
                tokens=0,
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            self._active_routers = max(0, self._active_routers - 1)
            if not self._closed and self._buffer:
                self._flush()
            self._update_idle_state()

    async def _apply_plan(
        self,
        engine: BranchEngine,
        *,
        router_id: str,
        batch: list[Signal],
        mode: str,
        plan: RoutePlan,
        latency_ms: int,
        tokens: int,
    ) -> list[str]:
        sources = {s.source_branch for s in batch}
        single_source = next(iter(sources)) if len(sources) == 1 else None
        from_falsified = any(s.kind == "falsified" for s in batch)
        falsified_sig = next((s for s in reversed(batch) if s.kind == "falsified"), batch[-1])

        delivered: list[str] = []
        stale: list[str] = []
        skipped: list[dict[str, str]] = []

        for item in plan.deliver:
            if single_source is not None and item.target == single_source:
                skipped.append({"target": item.target, "op": "deliver", "reason": "self_loop"})
                continue
            try:
                target = engine.resolve(item.target)
            except BranchControlError:
                skipped.append({"target": item.target, "op": "deliver", "reason": "not_found"})
                continue
            bid = target.snapshot.branch_id
            if single_source is not None and bid == single_source:
                skipped.append({"target": bid, "op": "deliver", "reason": "self_loop"})
                continue
            if target.snapshot.state in TERMINAL_STATES:
                skipped.append(
                    {
                        "target": bid,
                        "op": "deliver",
                        "reason": f"terminal:{target.snapshot.state}",
                    }
                )
                continue
            sig = _pick_signal_for_target(batch, bid)
            env = InboxEnvelope(
                id=engine.next_envelope_id(),
                kind="branch_signal",
                sender=sig.source_branch,
                text=_format_delivered_text(sig, item.adapted_hint),
                urgency=item.urgency,
                signal_id=sig.id,
                hop=1,
                wake=item.wake,
            )
            try:
                engine.deliver_envelope(bid, env)
            except BranchControlError as exc:
                if exc.code == BRANCH_LIMIT_REACHED and item.wake:
                    # 槽位已满无法唤醒 idle 分支：安全降级为仅入队留底，绝不丢情报
                    downgraded = InboxEnvelope(
                        id=env.id,
                        kind=env.kind,
                        sender=env.sender,
                        text=env.text,
                        urgency=env.urgency,
                        signal_id=env.signal_id,
                        hop=1,
                        wake=False,
                    )
                    with contextlib.suppress(BranchControlError):
                        engine.deliver_envelope(bid, downgraded)
                        delivered.append(bid)
                        continue
                if exc.code == BRANCH_NOT_RESUMABLE:
                    skipped.append({"target": bid, "op": "deliver", "reason": "terminal"})
                    continue
                skipped.append({"target": bid, "op": "deliver", "reason": exc.code})
                continue
            delivered.append(bid)

        for stale_item in plan.mark_stale:
            if single_source is not None and stale_item.target == single_source:
                skipped.append(
                    {"target": stale_item.target, "op": "mark_stale", "reason": "self_loop"}
                )
                continue
            try:
                target = engine.resolve(stale_item.target)
            except BranchControlError:
                skipped.append(
                    {"target": stale_item.target, "op": "mark_stale", "reason": "not_found"}
                )
                continue
            bid = target.snapshot.branch_id
            if single_source is not None and bid == single_source:
                skipped.append({"target": bid, "op": "mark_stale", "reason": "self_loop"})
                continue
            if target.snapshot.state in TERMINAL_STATES:
                skipped.append(
                    {
                        "target": bid,
                        "op": "mark_stale",
                        "reason": f"terminal:{target.snapshot.state}",
                    }
                )
                continue
            res = await engine.mark_stale(
                bid,
                stale_item.reason,
                signal_id=falsified_sig.id,
                confidence=stale_item.confidence,
                from_falsified=from_falsified,
            )
            if res.get("action") == "ignored":
                skipped.append(
                    {"target": bid, "op": "mark_stale", "reason": f"policy:{engine.prune_policy}"}
                )
            else:
                stale.append(bid)

        escalated = False
        esc = plan.escalate_to_trunk
        if esc.should_escalate:
            summary = esc.summary.strip() or "；".join(s.summary[:160] for s in batch)
            engine.enqueue_trunk_envelope(
                InboxEnvelope(
                    id=engine.next_envelope_id(),
                    kind="branch_escalation",
                    sender="router",
                    text=summary,
                    urgency=esc.urgency,
                    signal_id=batch[-1].id,
                    hop=1,
                )
            )
            escalated = True

        self._record_decision(
            engine,
            router_id=router_id,
            signal_ids=[s.id for s in batch],
            mode=mode,
            delivered=delivered,
            stale=stale,
            skipped=skipped,
            escalated=escalated,
            latency_ms=latency_ms,
            tokens=tokens,
            reason=plan.reason,
        )
        return [*delivered, "trunk"] if escalated else delivered

    def _account_usage(
        self,
        engine: BranchEngine,
        usage: TokenUsage,
        *,
        model_name: str | None,
        latency_ms: int,
        router_id: str,
        mode: str,
        status: str,
        attempts: int,
        error: str | None = None,
    ) -> None:
        if usage.total_tokens > 0:
            engine.add_external_tokens(usage.total_tokens)
            if self._on_usage is not None:
                with contextlib.suppress(Exception):
                    self._on_usage(usage, model_name, latency_ms)
        payload: dict[str, Any] = {
            "purpose": "branch_router",
            "router_id": router_id,
            "mode": mode,
            "model": model_name,
            "reasoning_effort": self.router_effort,
            "status": status,
            "duration_ms": latency_ms,
            "attempts": attempts,
            "usage": usage_to_dict(usage),
            "error": error,
        }
        engine.emit_event("llm/call", payload)

    def _record_decision(
        self,
        engine: BranchEngine,
        *,
        router_id: str,
        signal_ids: list[str],
        mode: str,
        delivered: list[str],
        stale: list[str],
        skipped: list[dict[str, str]],
        escalated: bool,
        latency_ms: int,
        tokens: int,
        reason: str,
    ) -> None:
        payload: dict[str, Any] = {
            "router_id": router_id,
            "signal_ids": signal_ids,
            "mode": mode,
            "delivered": delivered,
            "stale": stale,
            "skipped": skipped,
            "escalated": escalated,
            "latency_ms": latency_ms,
            "tokens": tokens,
            "reason": reason[:500],
        }
        engine.graph.append("router/decided", **payload)
        engine.emit_event("branch/routed", payload)

    def _record_failure(
        self,
        engine: BranchEngine,
        *,
        router_id: str,
        signal_ids: list[str],
        mode: str,
        latency_ms: int,
        tokens: int,
        error: str,
    ) -> None:
        payload: dict[str, Any] = {
            "router_id": router_id,
            "signal_ids": signal_ids,
            "mode": mode,
            "latency_ms": latency_ms,
            "tokens": tokens,
            "error": error[:400],
        }
        engine.graph.append("router/failed", **payload)
        engine.emit_event("router/failed", payload)

    # ---- 等待与关闭 ---------------------------------------------------------------

    async def drain_pending(self, *, timeout: float = 10.0) -> None:
        """等待防抖定时器、缓冲批次及全部在途路由任务完成（供测试与优雅收尾使用）。"""
        if self._debounce_task is not None and not self._debounce_task.done():
            self._cancel_debounce()
            self._flush()
        event = self._get_idle_event()
        if not self._is_idle():
            await asyncio.wait_for(event.wait(), timeout=max(0.0, timeout))

    async def aclose(self) -> None:
        """取消定时器与在途路由任务，并关闭由工厂创建的独立模型客户端。"""
        self._closed = True
        self._cancel_debounce()
        self._buffer.clear()
        tasks = [t for t in self._tasks if not t.done()]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._tasks.clear()
        self._active_routers = 0
        self._update_idle_state()
        if self._owned_llm is not None:
            client, self._owned_llm = self._owned_llm, None
            with contextlib.suppress(Exception):
                await client.aclose()
