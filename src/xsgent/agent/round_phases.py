"""单回合循环体（`Agent._run_round_body`）的阶段执行器（0038 38-R3）。

将 560+ 行的 `_run_round_body` 按 6 个职责单一的阶段拆出：
1. `maybe_auto_compact_round` — 自动上下文压缩判定、执行、提示词重建与停滞守卫
2. `assemble_round_request` — 上下文裁剪、视觉降级/缓存淘汰与前缀缓存变化检测
3. `record_round_usage_and_budget` — Token 用量/耗时记录、模型回复落盘与费用预算熔断
4. `handle_no_tool_turn` — 文本截断续写、在飞异步网页等待、结构化输出校验与终态结算
5. `handle_truncated_tool_calls` — 工具调用截断保护与成对占位补齐
6. `execute_round_tool_batch` — MCP 发现改写、工具批次执行、并行/待办轻推与重复熔断

所有函数保持与原内联实现严格一致的事件顺序、会话持久化与 `CancelledError` 语义。
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

from xsgent.agent.branch import BRANCH_SPAWN_TOOL
from xsgent.agent.compaction import (
    CompactionError,
    compact_session,
    effective_keep_tokens,
    needs_auto_compaction,
)
from xsgent.agent.context import estimate_messages_tokens
from xsgent.agent.kernel.context_pipeline import ContextPipeline
from xsgent.agent.kernel.round_state import REPEAT_STOP_AT, RoundTransaction
from xsgent.agent.kernel.stream_reducer import CollectedModelTurn
from xsgent.agent.kernel.workspace_state import WorkspaceState
from xsgent.agent.mcp_discovery import resolve_mcp_call_with_meta
from xsgent.agent.session import Session
from xsgent.agent.structured import parse_structured_text, repair_message
from xsgent.agent.telemetry import ReasonCode, TurnStatus, ms_since
from xsgent.agent.tools import bind_user_prompt, bind_web_async, bind_web_digest
from xsgent.agent.web_async import WebAsyncContext, WebAsyncManager
from xsgent.agent.web_digest import WebDigestRuntime
from xsgent.context_policy import ResolvedContextBudget, resolve_proportional_context_budget
from xsgent.llm import ACTIVE_SPEND_BUDGET, AssistantTurn, TokenUsage, ToolCall
from xsgent.status import StatusActivity, StatusPhase

if TYPE_CHECKING:
    from xsgent.agent.loop import Agent


@dataclass(frozen=True)
class AssembledRoundRequest:
    """单步模型请求装配产物。"""

    request_messages: list[ChatCompletionMessageParam]
    was_trimmed: bool
    sent_msg_count: int
    trimmed_info: dict[str, Any]


def _select_context_scope(
    agent: Agent,
    session: Session,
    system_prompt: str,
    tools: list[ChatCompletionToolParam],
    rtx: RoundTransaction,
) -> None:
    prefix = hashlib.sha256(system_prompt.encode("utf-8")).hexdigest() + agent._tools_meta(tools)[1]
    if rtx.context_prefix != prefix:
        rtx.clear_prompt_usage()
        rtx.context_prefix = prefix
    agent._context_pipeline.select_scope(
        session.id,
        str(getattr(agent._llm, "model_name", "") or agent._model or session.model or ""),
        str(getattr(agent._llm, "provider_id", "") or ""),
        str(getattr(agent._llm, "api_kind", "") or ""),
        prefix,
    )


def _round_context_budget(
    agent: Agent, system_prompt: str, tools: list[ChatCompletionToolParam]
) -> ResolvedContextBudget:
    """Resolve one request's policy without double-counting schema or output reserve."""
    raw_window = getattr(agent._llm, "context_window", None)
    provider_window = raw_window if type(raw_window) is int and raw_window > 0 else None
    if (
        agent._configured_context_tokens is not None
        and agent._max_context_tokens < agent._configured_context_tokens
    ):
        provider_window = (
            min(provider_window, agent._max_context_tokens)
            if provider_window is not None
            else agent._max_context_tokens
        )
    raw_reserve = getattr(agent._llm, "output_token_reserve", 1024)
    reserve = raw_reserve if type(raw_reserve) is int and raw_reserve >= 0 else 1024
    # Legacy direct Agent construction with unknown capacity retained its old soft budget.
    if agent._configured_context_tokens is None and provider_window is None:
        reserve = 0
    system_message = cast(
        "ChatCompletionMessageParam", {"role": "system", "content": system_prompt}
    )
    fixed = agent._context_pipeline.calibrated_estimate(
        estimate_messages_tokens([system_message]) + agent._tools_meta(tools)[2]
    )
    return resolve_proportional_context_budget(
        configured_window=agent._configured_context_tokens or agent._max_context_tokens,
        provider_window=provider_window,
        output_reserve=reserve,
        fixed_prefix_tokens=fixed,
        ratio_profile=agent._context_ratio_profile,
    )


async def maybe_auto_compact_round(
    agent: Agent,
    session: Session,
    *,
    workspace: WorkspaceState,
    system_prompt: str,
    tools: list[ChatCompletionToolParam],
    can_delegate: bool,
    expert_note: str | None,
    rtx: RoundTransaction,
) -> tuple[str, list[ChatCompletionToolParam]]:
    """历史接近预算时执行自动压缩，并在压缩后重建系统提示词与工具列表。"""
    from xsgent.agent.loop import MAX_SUBAGENT_STALL_COMPACTIONS, AgentError

    _select_context_scope(agent, session, system_prompt, tools, rtx)
    budget = _round_context_budget(agent, system_prompt, tools)
    delta_tokens = (
        estimate_messages_tokens(session.messages[rtx.last_prompt_msg_count :])
        if rtx.last_prompt_tokens is not None
        else 0
    )
    raw_total = (
        estimate_messages_tokens(
            [
                cast("ChatCompletionMessageParam", {"role": "system", "content": system_prompt}),
                *session.messages,
            ]
        )
        + agent._tools_meta(tools)[2]
    )
    # Observed actual use already contains the fixed schema; only append delta.
    est_total = (
        rtx.last_prompt_tokens + agent._context_pipeline.calibrated_estimate(delta_tokens)
        if rtx.last_prompt_tokens is not None and rtx.last_prompt_tokens > 0
        else agent._context_pipeline.display_estimate(raw_total)
    )
    if agent._configured_context_tokens is None and budget.provider_window is None:
        # Keep low-window direct Agent/legacy tests on prior semantics; production
        # contexts always have an explicit configured-window snapshot.
        est_total = (
            rtx.last_prompt_tokens + max(0, delta_tokens)
            if rtx.last_prompt_tokens is not None and rtx.last_prompt_tokens > 0
            else raw_total - agent._tools_meta(tools)[2]
        )
    auto_threshold = budget.auto_compact_tokens
    if not budget.feasible and agent._configured_context_tokens is not None:
        if not rtx.notified_infeasible_context:
            agent._on_notice(
                "固定上下文前缀已接近预算，无法通过历史摘要达到压缩目标；请调整工具或上下文额度。"
            )
            session.record_telemetry("context/policy_infeasible", budget.to_dict())
            rtx.notified_infeasible_context = True
        return system_prompt, tools
    if not (
        agent._auto_compact
        and not rtx.auto_compact_disabled
        and needs_auto_compaction(
            session,
            system_prompt,
            budget.effective_window,
            estimated_total=est_total,
            trigger_tokens=auto_threshold,
            proportional_early=(budget.phase_early_tokens, budget.ordinary_early_tokens)
            if agent._context_ratio_profile is not None
            else None,
            soft_limit=agent._context_soft_limit,
        )
    ):
        return system_prompt, tools

    early_compact = est_total < auto_threshold
    if early_compact and rtx.early_compact_failed:
        session.record_telemetry(
            "compaction/decided",
            {
                "outcome": "skipped",
                "reason": "early_compact_previously_failed",
                "tokens_before": est_total,
                "tokens_after": None,
                "summary_chars": None,
            },
        )
        return system_prompt, tools

    agent._emit_status(StatusPhase.COMPACTING, "")
    agent._emit_activity(StatusActivity.COMPACTING, "")
    compact_started = time.monotonic()
    try:
        compacted = await compact_session(
            agent._compact_llm,
            session,
            max_context_tokens=budget.effective_window,
            keep_tokens=(
                agent._compact_keep_tokens
                if agent._compact_keep_tokens is not None
                else budget.keep_recent_tokens
                if agent._context_ratio_profile is not None
                else None
            ),
            calibration_ratio=agent._context_pipeline.calibration_ratio,
            trigger="auto",
            skip_low_yield=early_compact,
        )
    except CompactionError as exc:
        if early_compact:
            rtx.early_compact_failed = True
        else:
            rtx.auto_compact_disabled = True
        session.record_telemetry(
            "compaction/decided",
            {
                "outcome": "failed",
                "reason": str(exc)[:200],
                "tokens_before": est_total,
                "tokens_after": None,
                "summary_chars": None,
            },
        )
        agent._on_notice(f"自动压缩上下文失败，继续使用请求裁剪：{exc}")
    else:
        if compacted is None:
            if not early_compact:
                rtx.auto_compact_disabled = True
            else:
                rtx.early_compact_failed = True
            session.record_telemetry(
                "compaction/decided",
                {
                    "outcome": "skipped",
                    "reason": "low_yield" if early_compact else "nothing_to_compact",
                    "tokens_before": est_total,
                    "tokens_after": None,
                    "summary_chars": None,
                },
            )
        else:
            if agent._active_turn is not None:
                agent._active_turn.compactions += 1
            workspace.context_rebuilt(session.id)
            rtx.record_compaction_success()
            # 压缩已重置冻结快照：立即重新采集并重拼系统提示词，补发快照
            system_prompt = await agent._build_round_system_prompt(
                session,
                can_delegate=can_delegate,
                expert_note=expert_note,
                include_tail=True,
            )
            tools = agent._turn_tools(session)
            agent._emit_context_snapshot(session, system_prompt, tools)
            tokens_after = estimate_messages_tokens(
                [
                    cast(
                        "ChatCompletionMessageParam",
                        {"role": "system", "content": system_prompt},
                    ),
                    *session.messages,
                ]
            )
            post_estimate = agent._context_pipeline.display_estimate(
                tokens_after + agent._tools_meta(tools)[2]
            )
            if agent._configured_context_tokens is not None:
                if post_estimate >= est_total - 1024 and post_estimate >= auto_threshold:
                    rtx.auto_compact_disabled = True
                elif post_estimate >= est_total - 1024:
                    rtx.early_compact_failed = True
            session.record_telemetry(
                "compaction/decided",
                {
                    "outcome": "done",
                    "reason": "early_boundary" if early_compact else "auto_threshold",
                    "tokens_before": est_total,
                    "tokens_after": post_estimate,
                    "context_budget": budget.to_dict(),
                    "summary_chars": compacted.summary_chars,
                },
            )
            agent._on_notice(
                "上下文接近预算：已将较早的 "
                f"{compacted.summarized_messages} 条消息压缩为交接摘要"
                f"（{compacted.summary_chars} 字符），"
                f"保留最近 {compacted.kept_messages} 条消息原文。"
            )
            if (
                session.depth > 0
                and rtx.can_write_files
                and not rtx.did_write
                and rtx.auto_compact_count >= MAX_SUBAGENT_STALL_COMPACTIONS
            ):
                raise AgentError(
                    f"SUBAGENT_COMPACTION_STALL：子代理连续自动压缩 "
                    f"{rtx.auto_compact_count} 次仍未产生任何文件改动，"
                    "疑似任务范围过大或上下文不足，已提前停止；请把任务拆小后重试。",
                    status=TurnStatus.COMPACTION_STALL,
                    error_code="SUBAGENT_COMPACTION_STALL",
                )
    finally:
        if agent._active_turn is not None:
            agent._active_turn.add_harness("compaction", ms_since(compact_started))

    return system_prompt, tools


def assemble_round_request(
    agent: Agent,
    session: Session,
    *,
    workspace: WorkspaceState,
    system_prompt: str,
    tools: list[ChatCompletionToolParam],
    rtx: RoundTransaction,
) -> AssembledRoundRequest:
    """按上下文预算装配本次模型请求视图，同步缓存淘汰与前缀缓存变化统计。"""
    from xsgent.agent.loop import AgentError

    ctx_started = time.monotonic()
    agent._sync_file_state_hint(session)
    _select_context_scope(agent, session, system_prompt, tools, rtx)
    budget = _round_context_budget(agent, system_prompt, tools)
    trimmed = agent._context_pipeline.assemble(
        system_prompt,
        session.messages,
        max_tokens=budget.effective_window,
        reserve_tokens=budget.output_reserve,
        tool_schema_tokens=agent._tools_meta(tools)[2],
        supports_vision=agent._supports_vision,
        model_name=agent._model or session.model or "",
    )
    if agent._configured_context_tokens is not None:
        session.record_telemetry(
            "context/budget_resolved",
            {
                **budget.to_dict(),
                "estimated_with_reserve": trimmed.estimated_tokens,
                "ratio_profile_explicit": agent._context_ratio_profile is not None,
                "effective_keep_recent_tokens": effective_keep_tokens(
                    budget.effective_window,
                    agent._compact_keep_tokens
                    if agent._compact_keep_tokens is not None
                    else budget.keep_recent_tokens
                    if agent._context_ratio_profile is not None
                    else None,
                    calibration_ratio=agent._context_pipeline.calibration_ratio,
                ),
                "window_source": agent._context_window_source,
            },
        )
        if not rtx.notified_context_warning and (
            trimmed.estimated_tokens - budget.output_reserve >= budget.warning_tokens
        ):
            agent._on_notice(f"上下文接近配置额度：已达到提醒阈值 {budget.warning_tokens} Token。")
            rtx.notified_context_warning = True
    request_messages = trimmed.messages
    if trimmed.budget_exceeded:
        if (budget.provider_limit_known or agent._configured_context_tokens is not None) and (
            trimmed.estimated_tokens > budget.effective_window
        ):
            raise AgentError(
                f"上下文估算 {trimmed.estimated_tokens} Token（含工具及输出预留）"
                f"超过生效窗口 {budget.effective_window}；不可裁剪内容已保留，"
                "请缩小输入或更换模型。",
                error_code="CONTEXT_BUDGET_EXCEEDED",
            )
        if not rtx.notified_trim:
            agent._on_notice("不可裁剪的上下文超过配置目标，保留原文；当前预算非硬窗口。")
    if trimmed.dropped_images and not rtx.notified_vision_drop:
        target = agent._model or session.model or "当前模型"
        agent._on_notice(
            f"模型 {target} 不支持识图，本次请求已将 {trimmed.dropped_images} 张图片"
            "降级为文字占位（可用 /model 切换到支持识图的模型）。"
        )
        rtx.notified_vision_drop = True
    if agent._active_turn is not None:
        agent._active_turn.add_harness("context_assembly", ms_since(ctx_started))
    hard_trimmed = trimmed.hard_trimmed
    was_trimmed = trimmed.was_trimmed
    workspace.apply_context_trim(
        session.id, trimmed, enforce_hints=agent._policy.mode("file_hint_mode") == "enforce"
    )
    if hard_trimmed and not rtx.notified_trim:
        agent._on_notice(
            "上下文接近预算：省略了 "
            f"{trimmed.dropped_turns} 个较早轮次，缩短了 "
            f"{trimmed.shortened_tool_messages} 条工具输出，丢弃了 "
            f"{trimmed.dropped_messages} 条较早消息。"
        )
        rtx.notified_trim = True

    return AssembledRoundRequest(
        request_messages=request_messages,
        was_trimmed=was_trimmed,
        sent_msg_count=len(session.messages),
        trimmed_info={
            "dropped_turns": trimmed.dropped_turns,
            "shortened_tools": trimmed.shortened_tool_messages,
            "rolling_compacted_tools": trimmed.rolling_compacted_tools,
            "hard_shortened_tools": max(
                0, trimmed.shortened_tool_messages - trimmed.rolling_compacted_tools
            ),
            "rolling_tool_call_ids": list(trimmed.compacted_tool_call_ids),
            "newly_folded_tool_call_ids": list(trimmed.newly_folded_tool_call_ids),
            "newly_folded_tools": len(trimmed.newly_folded_tool_call_ids),
            "dropped_messages": trimmed.dropped_messages,
        },
    )


def record_round_usage_and_budget(
    session: Session,
    *,
    collected: CollectedModelTurn,
    on_usage: Callable[[TokenUsage, TokenUsage], None],
    on_notice: Callable[[str], None],
    context_pipeline: ContextPipeline,
    was_trimmed: bool,
    sent_msg_count: int,
    rtx: RoundTransaction,
) -> None:
    """记录本步 Token 用量与耗时、将模型回复落盘，并检查费用预算熔断。"""
    from xsgent.agent.loop import AgentError, assistant_message

    turn, usage = collected.turn, collected.usage
    if usage is not None:
        session.record_usage(
            usage,
            duration_ms=collected.duration_ms,
            ttft_ms=collected.ttft_ms,
            generation_ms=collected.stream_gen_ms,
            model=collected.model,
            purpose="subagent" if session.depth > 0 else "main",
        )  # 累加到会话并写入带耗时/速率的 usage 事件
        on_usage(usage, session.usage)  # 打印本轮/累计用量
        # 裁剪后的消息也有准确的实际请求估算，可用于校准；
        # 只是不能用裁剪后的用量推断未裁剪完整历史。
        est_up = collected.estimated_prompt_tokens
        if est_up and est_up > 0 and usage.prompt_tokens > 0:
            context_pipeline.observe_usage(est_up, usage.prompt_tokens)
        rtx.observe_prompt_usage(
            was_trimmed=was_trimmed,
            prompt_tokens=usage.prompt_tokens,
            sent_msg_count=sent_msg_count,
        )
    else:
        rtx.clear_prompt_usage()
        if not rtx.notified_usage_missing:
            on_notice("服务端没有返回 Token 用量。")
            rtx.notified_usage_missing = True

    # 把模型回复记入会话历史（同时落盘）
    session.append_message(assistant_message(turn))
    budget = ACTIVE_SPEND_BUDGET.get()
    if budget is not None and (
        budget.unknown
        or budget.spent > budget.limit
        or (turn.tool_calls and budget.spent >= budget.limit)
    ):
        for call in turn.tool_calls:
            session.append_message(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": "未执行：本次运行费用预算已耗尽。",
                }
            )
        raise AgentError(
            budget.message(), status=TurnStatus.MAX_TURNS, error_code="BUDGET_EXCEEDED"
        )


async def handle_no_tool_turn(
    session: Session,
    *,
    step: int,
    output_schema: dict[str, Any] | None,
    structured_max_attempts: int,
    web_async: WebAsyncManager | None,
    on_notice: Callable[[str], None],
    on_status: Callable[[StatusPhase, str], None],
    turn: AssistantTurn,
    finish_reason: str | None,
    rtx: RoundTransaction,
) -> tuple[str, int] | None:
    """处理无工具调用的模型回复：截断续写、在飞网页等待、结构化校验或终态结算。

    返回 ``(content, tool_call_count)`` 表示回合已正常完成；返回 ``None`` 表示继续下一拍。
    """
    from xsgent.agent.loop import AgentError

    if finish_reason == "length":
        kind = "structured" if output_schema is not None else "text"
        session.record_telemetry(
            "llm/truncation_detected",
            {
                "step": step,
                "kind": kind,
                "attempt": rtx.truncation_retries + 1,
            },
        )
        if output_schema is None:
            if rtx.record_truncation_retry():
                on_notice(
                    f"模型输出因长度上限截断，正在尝试续写"
                    f"（{rtx.truncation_retries}/{rtx.max_truncation_retries}）。"
                )
                session.append_message(
                    {
                        "role": "user",
                        "content": (
                            "上一条回答因输出长度上限被截断。"
                            "请直接从中断处继续完成，不要重复已输出内容，"
                            "也不要重复执行已有副作用的操作。"
                        ),
                    }
                )
                return None
            raise AgentError(
                f"模型输出在 {rtx.max_truncation_retries} 次续写后仍被长度上限截断，回答不完整。"
            )
    else:
        rtx.reset_truncation_retries()

    # 回合收尾守卫：若仍有在飞异步网页任务，等待其结算并继续下一拍注入结果
    if web_async is not None and web_async.has_inflight():
        on_notice("尚有后台网页任务未完成，等待结果回注后继续收尾。")
        on_status(StatusPhase.THINKING, "等待后台网页结果")
        await web_async.wait_all()
        return None

    if output_schema is None:
        settled = rtx.settle_completed(turn.content)
        return settled.content, settled.tool_call_count

    rtx.structured_attempts += 1
    _, errors = parse_structured_text(turn.content, output_schema)
    if not errors:
        settled = rtx.settle_completed(turn.content)
        return settled.content, settled.tool_call_count
    if rtx.structured_attempts >= structured_max_attempts:
        raise AgentError(
            f"结构化输出在 {rtx.structured_attempts} 次尝试后仍不合法：{errors[0]}",
            status=TurnStatus.STRUCTURED_FAILED,
            error_code="STRUCTURED_FAILED",
        )
    on_notice(f"结构化输出校验失败（第 {rtx.structured_attempts} 次）：{errors[0]}，让模型修正。")
    session.append_message({"role": "user", "content": repair_message(errors)})
    return None


def handle_truncated_tool_calls(
    session: Session,
    *,
    step: int,
    on_notice: Callable[[str], None],
    turn: AssistantTurn,
    finish_reason: str | None,
    rtx: RoundTransaction,
) -> bool:
    """处理工具调用输出截断；返回 ``True`` 表示已补齐占位消息并应跳回下一拍。"""
    from xsgent.agent.loop import AgentError

    if finish_reason == "length":
        within_retry = rtx.record_truncation_retry()
        session.record_telemetry(
            "llm/truncation_detected",
            {
                "step": step,
                "kind": "tool_call",
                "attempt": rtx.truncation_retries,
                "tool_count": len(turn.tool_calls),
            },
        )
        if within_retry:
            on_notice(
                f"工具调用因输出长度上限被截断，已跳过执行并要求重新生成"
                f"（{rtx.truncation_retries}/{rtx.max_truncation_retries}）。"
            )
            # 为被截断的 tool_call 补齐合法 tool 消息，保持消息序列成对
            for call in turn.tool_calls:
                session.append_message(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": (
                            "未执行：本轮模型输出因长度上限截断，"
                            "工具参数可能不完整。请精简回复后重新发起该调用。"
                        ),
                    }
                )
            return True
        raise AgentError("工具调用因输出长度上限连续被截断，已中止以避免执行不完整调用。")
    rtx.reset_truncation_retries()
    return False


async def execute_round_tool_batch(
    agent: Agent,
    session: Session,
    *,
    calls: Sequence[ToolCall],
    visible_read_ids: frozenset[str],
    question: str,
    is_user_turn: bool,
    user_prompt: str | None,
    effective_request_id: str,
    can_delegate: bool,
    rtx: RoundTransaction,
) -> None:
    """解析 MCP 发现调用、绑定运行时上下文、执行工具批次并写入结果与轻推。"""
    from xsgent.agent.loop import AgentError

    resolved_batch: list[ToolCall] = []
    discovery: list[dict[str, Any] | None] = []
    for call in calls:
        resolved, disc = (
            resolve_mcp_call_with_meta(
                agent._registry, call, visible_registry=agent._visible_registry
            )
            if agent._visible_registry is not agent._registry
            else (call, None)
        )
        if disc is None and agent._visible_registry is not agent._registry:
            direct = agent._registry.get(call.name)
            if direct is not None and agent._visible_registry.get(call.name) is None:
                disc = {
                    "action": "direct_bypass",
                    "target_tool": call.name,
                    "target_source": direct.source,
                    "is_deferred_builtin": not direct.source.startswith("mcp:"),
                }
        resolved_batch.append(resolved)
        discovery.append(disc)
    rtx.record_tool_calls(len(resolved_batch))

    bound_prompt = (
        (user_prompt if user_prompt is not None else question)
        if session.depth == 0 and is_user_turn
        else None
    )

    def _on_web_digest_usage(usage: TokenUsage, model_name: str | None, latency_ms: int) -> None:
        session.record_usage(
            usage,
            duration_ms=latency_ms,
            model=(model_name or agent._web_digest_model or agent._model or session.model),
            purpose="web_digest",
        )
        agent._on_usage(usage, session.usage)

    digest_runtime = WebDigestRuntime(
        llm=agent._web_digest_llm,
        model=agent._web_digest_model or agent._model or session.model,
        on_usage=_on_web_digest_usage,
    )
    async_ctx = WebAsyncContext(
        manager=agent._get_web_async(),
        request_id=effective_request_id,
        owner_branch_id=agent._branch_id,
    )
    with (
        bind_user_prompt(bound_prompt),
        bind_web_digest(digest_runtime),
        bind_web_async(async_ctx),
    ):
        results = await agent._run_tool_batch(
            resolved_batch,
            session,
            rtx.repeats,
            discovery=discovery,
            visible_read_ids=visible_read_ids,
        )

    if any(call.name == BRANCH_SPAWN_TOOL for call in resolved_batch):
        rtx.delegated_in_turn = True
    if can_delegate and not rtx.delegated_in_turn and not rtx.parallel_nudge_sent:
        for call, result in zip(resolved_batch, results, strict=True):
            if call.name == "ssh_exec" and result.ok:
                try:
                    parsed_args = json.loads(call.arguments or "{}")
                    host = str(parsed_args.get("host") or "")
                except ValueError:
                    host = ""
                rtx.record_ssh_call(host)

    pending_todos = sum(1 for item in session.todos if item.status == "pending")
    nudge = rtx.compute_parallel_nudge(
        can_delegate=can_delegate,
        has_todo_write=any(call.name == "todo_write" for call in resolved_batch),
        pending_todos=pending_todos,
        call_count=len(resolved_batch),
    )
    todo_only_nudge = rtx.compute_todo_only_nudge(
        has_parallel_nudge=bool(nudge),
        call_count=len(resolved_batch),
        first_tool_name=resolved_batch[0].name if resolved_batch else "",
        first_tool_ok=bool(results and results[0].ok),
    )
    for idx, (call, result) in enumerate(zip(resolved_batch, results, strict=True)):
        if result.changed_paths:
            rtx.mark_write_succeeded()
        content = result.output
        if nudge and idx == len(results) - 1:
            content += nudge
            rtx.parallel_nudge_sent = True
        elif todo_only_nudge and idx == len(results) - 1:
            content += todo_only_nudge
        # 工具结果作为 role=tool 的消息追加，tool_call_id 用来和上面的调用对应
        session.append_message({"role": "tool", "tool_call_id": call.id, "content": content})
        agent._record_branch_receipt(call, content)

    stuck = next(
        (
            call
            for call, result in zip(resolved_batch, results, strict=True)
            if result.reason_code is ReasonCode.REPEAT_STOP
        ),
        None,
    )
    if stuck is not None:
        raise AgentError(
            f"模型用相同参数连续 {REPEAT_STOP_AT} 次调用 {stuck.name}，"
            "疑似卡在循环里，已停止本回合。可以补充信息后继续。",
            status=TurnStatus.REPEAT_STOP,
            error_code="REPEAT_STOP",
        )

    def known_readonly(call: ToolCall) -> bool:
        if call.name == "run_command":
            return agent._is_parallel_safe_command(call.arguments)
        tool = agent._registry.get(call.name) or agent._visible_registry.get(call.name)
        return tool is not None and tool.read_only

    readonly_batch = bool(resolved_batch) and all(known_readonly(call) for call in resolved_batch)
    material = False
    for call, result in zip(resolved_batch, results, strict=True):
        if result.changed_paths or result.verification_verdict == "passed":
            material = True
        elif readonly_batch and result.ok and result.reason_code is ReasonCode.OK:
            material |= rtx.progress.observe_evidence(call.name, result.output)
    notice = rtx.progress.record_step(
        is_readonly=readonly_batch,
        made_material_progress=material,
        elapsed_seconds=rtx.progress.elapsed_seconds(),
    )
    if notice is not None:
        session.record_telemetry("turn/progress_notice", notice.to_dict())
        agent._on_notice(notice.message)
    # 工具批次结束，下一轮模型请求前回到“思考中”
    agent._emit_status(StatusPhase.THINKING, "")
    agent._emit_activity(StatusActivity.THINKING, "")
