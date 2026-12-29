"""测试专用强类型运行时工厂：统一通过 ``Agent.from_runtime`` / ``BranchEngine.from_runtime`` 构造。

用于替换测试套件中散落的 87 参 ``Agent(...)`` 与 23 参 ``BranchEngine(...)`` 旧构造调用，
让核心类得以彻底删除历史双构造器并收口为单一强类型初始化入口。
仅用于已有测试迁移，非生产 API；新测试直接使用 typed objects，逐步删除此过渡工厂。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from xsgent.agent.branch import (
    DEFAULT_MAX_ACTIVE_ROUTERS,
    DEFAULT_MAX_IDLE_BRANCHES,
    DEFAULT_ROUTER_DEBOUNCE_MS,
    DEFAULT_ROUTER_EFFORT,
    BranchEngine,
    BranchHandle,
    BranchRunner,
    ContextMode,
    InboxEnvelope,
    PrunePolicy,
    RoleKind,
)
from xsgent.agent.branch.engine import DEFAULT_MAX_REVIEW_ROUNDS, RouterHook
from xsgent.agent.goal import DEFAULT_GOAL_MAX_ROUNDS
from xsgent.agent.loop import (
    Agent,
    ModelPool,
    OnActivity,
    OnNotice,
    OnReasoning,
    OnStatus,
    OnStepStart,
    OnStepUpdate,
    OnStepUsage,
    OnText,
    OnToolCall,
    OnToolResult,
    OnUsage,
)
from xsgent.agent.runtime_config import (
    AgentCallbacks,
    AgentDependencies,
    AgentOptions,
    BranchContext,
    BranchEngineLimits,
    BranchOptions,
    BranchReviewPolicy,
    BranchRuntimeBindings,
    ContextOptions,
    TurnLimits,
)
from xsgent.config import (
    DEFAULT_BRANCH_DEFAULT_CONTEXT,
    DEFAULT_BRANCH_PRUNE_POLICY,
    DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS,
    DEFAULT_BRANCH_ROUTER_ENABLED,
    DEFAULT_BRANCH_VERIFIER_MAX_TURNS,
    DEFAULT_BRANCH_VERIFIER_TIMEOUT_SECONDS,
    DEFAULT_MAX_ACTIVE_BRANCHES,
    DEFAULT_MAX_ACTIVE_SUBAGENTS,
    DEFAULT_MAX_BRANCH_DEPTH,
    DEFAULT_MAX_CONTEXT_TOKENS,
    DEFAULT_MAX_PARALLEL_TOOLS,
    DEFAULT_MAX_SUBAGENT_DEPTH,
    DEFAULT_MAX_TURNS,
    DEFAULT_STRUCTURED_MAX_ATTEMPTS,
    DEFAULT_SUBAGENT_INHERIT_MCP,
    DEFAULT_SUBAGENT_TIMEOUT_SECONDS,
    PermissionRuleConfig,
    RuntimePolicy,
)

if TYPE_CHECKING:
    from xsgent.agent.approval import ApprovalService
    from xsgent.agent.ask import AskService
    from xsgent.agent.auto_review import AutoReviewRuntime
    from xsgent.agent.experts import AgentFeatures
    from xsgent.agent.instruction_cleaning import InstructionCleaning
    from xsgent.agent.session import Session
    from xsgent.agent.tools import ToolRegistry
    from xsgent.agent.worktrees import WorktreeStore
    from xsgent.llm import LLM


def make_agent(
    *,
    llm: LLM,
    registry: ToolRegistry,
    approval_service: ApprovalService,
    auto_review: AutoReviewRuntime | None = None,
    ask_service: AskService | None = None,
    max_turns: int = DEFAULT_MAX_TURNS,
    max_budget_usd: float | None = None,
    model_price: Any | None = None,
    subagent_max_turns: int | None = None,
    max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,
    compact_keep_tokens: int | None = None,
    auto_compact: bool = True,
    compact_llm: LLM | None = None,
    context_budget_for: Callable[[str | None], int] | None = None,
    judge_llm: LLM | None = None,
    goal_max_rounds: int = DEFAULT_GOAL_MAX_ROUNDS,
    max_branch_depth: int | None = None,
    max_active_branches: int | None = None,
    max_idle_branches: int = DEFAULT_MAX_IDLE_BRANCHES,
    branch_max_turns: int | None = None,
    branch_timeout_seconds: float | None = None,
    branch_model: str | None = None,
    branch_reasoning_effort: str | None = None,
    branch_default_context: ContextMode = DEFAULT_BRANCH_DEFAULT_CONTEXT,
    branch_inherit_mcp: bool | None = None,
    branch_router_enabled: bool = DEFAULT_BRANCH_ROUTER_ENABLED,
    branch_router_model: str | None = None,
    branch_router_effort: str | None = DEFAULT_ROUTER_EFFORT,
    branch_max_active_routers: int = DEFAULT_MAX_ACTIVE_ROUTERS,
    branch_router_debounce_ms: int = DEFAULT_ROUTER_DEBOUNCE_MS,
    branch_prune_policy: PrunePolicy = DEFAULT_BRANCH_PRUNE_POLICY,
    branch_verifier_timeout_seconds: float | None = None,
    branch_verifier_max_turns: int | None = None,
    branch_verifier_token_limit: int | None = None,
    branch_require_review_items: bool = DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS,
    policy: RuntimePolicy | None = None,
    worktree_post_apply_cmd: str | None = None,
    branch_engine: BranchEngine | None = None,
    branch_id: str = "trunk",
    context_soft_limit: int | None = None,
    branch_role_kind: RoleKind = "trunk",
    max_subagent_depth: int | None = None,
    max_active_subagents: int | None = None,
    subagent_timeout_seconds: float | None = None,
    subagent_model: str | None = None,
    subagent_reasoning_effort: str | None = None,
    subagent_inherit_mcp: bool | None = None,
    max_parallel_tools: int = DEFAULT_MAX_PARALLEL_TOOLS,
    defer_builtin_tools: bool = False,
    defer_tool_groups: tuple[str, ...] = (),
    permission_rules: Sequence[PermissionRuleConfig] = (),
    output_schema: dict[str, Any] | None = None,
    structured_max_attempts: int = DEFAULT_STRUCTURED_MAX_ATTEMPTS,
    agent_label: str = "main",
    model: str | None = None,
    reasoning_effort: str | None = None,
    llm_factory: Callable[[str], LLM] | None = None,
    llm_effort_factory: Callable[[str, str | None], LLM] | None = None,
    effort_resolver: Callable[[str | None, str | None], tuple[str | None, str | None]]
    | None = None,
    live_effort_getter: Callable[[Session], tuple[str | None, str | None]] | None = None,
    on_effort_changed: Callable[[str | None], None] | None = None,
    model_pool: ModelPool | None = None,
    extra_prompt_notes: Sequence[str] = (),
    mcp_prompt_notes: Mapping[str, str] | None = None,
    take_interjections: Callable[[], Sequence[str | InboxEnvelope]] | None = None,
    hard_steer_event: asyncio.Event | None = None,
    on_envelope_injected: Callable[[InboxEnvelope, int], None] | None = None,
    on_step_action: Callable[[int, str, str, str], None] | None = None,
    checkpoints: bool = False,
    features: AgentFeatures | None = None,
    instruction_cleaning: InstructionCleaning | None = None,
    cleaning_llm: LLM | None = None,
    web_digest_llm: LLM | None = None,
    web_digest_model: str | None = None,
    supports_vision: bool | None = None,
    on_text: OnText | None = None,
    on_reasoning: OnReasoning | None = None,
    on_tool_call: OnToolCall | None = None,
    on_tool_result: OnToolResult | None = None,
    on_usage: OnUsage | None = None,
    on_notice: OnNotice | None = None,
    on_status: OnStatus | None = None,
    on_activity: OnActivity | None = None,
    on_step_start: OnStepStart | None = None,
    on_step_update: OnStepUpdate | None = None,
    on_step_usage: OnStepUsage | None = None,
    on_schedules_changed: Callable[[], None] | None = None,
) -> Agent:
    """测试工厂：把扁平关键字规整为强类型运行时对象并走 ``Agent.from_runtime``。"""
    resolved_branch_depth = (
        max_branch_depth
        if max_branch_depth is not None
        else (
            max_subagent_depth
            if max_subagent_depth is not None
            else max(DEFAULT_MAX_BRANCH_DEPTH, DEFAULT_MAX_SUBAGENT_DEPTH)
        )
    )
    resolved_active_branches = (
        max_active_branches
        if max_active_branches is not None
        else (
            max_active_subagents
            if max_active_subagents is not None
            else max(DEFAULT_MAX_ACTIVE_BRANCHES, DEFAULT_MAX_ACTIVE_SUBAGENTS)
        )
    )
    resolved_timeout = float(
        branch_timeout_seconds
        if branch_timeout_seconds is not None
        else (
            subagent_timeout_seconds
            if subagent_timeout_seconds is not None
            else DEFAULT_SUBAGENT_TIMEOUT_SECONDS
        )
    )
    resolved_inherit_mcp = (
        branch_inherit_mcp
        if branch_inherit_mcp is not None
        else (
            subagent_inherit_mcp
            if subagent_inherit_mcp is not None
            else DEFAULT_SUBAGENT_INHERIT_MCP
        )
    )
    resolved_verifier_timeout = float(
        branch_verifier_timeout_seconds
        if branch_verifier_timeout_seconds is not None
        else DEFAULT_BRANCH_VERIFIER_TIMEOUT_SECONDS
    )
    resolved_verifier_turns = (
        branch_verifier_max_turns
        if branch_verifier_max_turns is not None
        else DEFAULT_BRANCH_VERIFIER_MAX_TURNS
    )
    return Agent.from_runtime(
        deps=AgentDependencies(
            llm=llm,
            registry=registry,
            approval_service=approval_service,
            ask_service=ask_service,
            auto_review=auto_review,
            compact_llm=compact_llm,
            judge_llm=judge_llm,
            cleaning_llm=cleaning_llm,
            web_digest_llm=web_digest_llm,
            web_digest_model=web_digest_model,
            instruction_cleaning=instruction_cleaning,
            features=features,
            model_pool=model_pool,
            llm_factory=llm_factory,
            llm_effort_factory=llm_effort_factory,
            effort_resolver=effort_resolver,
            live_effort_getter=live_effort_getter,
            context_budget_for=context_budget_for,
        ),
        options=AgentOptions(
            model=model,
            reasoning_effort=reasoning_effort,
            agent_label=agent_label,
            limits=TurnLimits(
                max_turns=max_turns,
                goal_max_rounds=goal_max_rounds,
                max_budget_usd=max_budget_usd,
                model_price=model_price,
                max_parallel_tools=max_parallel_tools,
                structured_max_attempts=structured_max_attempts,
                output_schema=output_schema,
            ),
            context=ContextOptions(
                max_context_tokens=max_context_tokens,
                compact_keep_tokens=compact_keep_tokens,
                auto_compact=auto_compact,
                supports_vision=supports_vision,
                context_soft_limit=context_soft_limit,
                extra_prompt_notes=extra_prompt_notes,
                mcp_prompt_notes=mcp_prompt_notes or {},
            ),
            branch=BranchOptions(
                max_branch_depth=resolved_branch_depth,
                max_active_branches=resolved_active_branches,
                max_idle_branches=max_idle_branches,
                branch_max_turns=(
                    branch_max_turns if branch_max_turns is not None else subagent_max_turns
                ),
                branch_timeout_seconds=resolved_timeout,
                branch_model=branch_model if branch_model is not None else subagent_model,
                branch_reasoning_effort=(
                    branch_reasoning_effort
                    if branch_reasoning_effort is not None
                    else subagent_reasoning_effort
                ),
                branch_default_context=branch_default_context,
                branch_inherit_mcp=resolved_inherit_mcp,
                branch_router_enabled=branch_router_enabled,
                branch_router_model=branch_router_model,
                branch_router_effort=branch_router_effort,
                branch_max_active_routers=branch_max_active_routers,
                branch_router_debounce_ms=branch_router_debounce_ms,
                branch_prune_policy=branch_prune_policy,
                branch_verifier_timeout_seconds=resolved_verifier_timeout,
                branch_verifier_max_turns=resolved_verifier_turns,
                branch_verifier_token_limit=branch_verifier_token_limit,
                branch_require_review_items=branch_require_review_items,
            ),
            policy=policy,
            worktree_post_apply_cmd=worktree_post_apply_cmd,
            defer_builtin_tools=defer_builtin_tools,
            defer_tool_groups=defer_tool_groups,
            permission_rules=permission_rules,
            checkpoints=checkpoints,
        ),
        callbacks=AgentCallbacks(
            on_text=on_text,
            on_reasoning=on_reasoning,
            on_tool_call=on_tool_call,
            on_tool_result=on_tool_result,
            on_usage=on_usage,
            on_notice=on_notice,
            on_status=on_status,
            on_activity=on_activity,
            on_step_start=on_step_start,
            on_step_update=on_step_update,
            on_step_usage=on_step_usage,
            on_effort_changed=on_effort_changed,
            on_schedules_changed=on_schedules_changed,
            take_interjections=take_interjections,
            on_envelope_injected=on_envelope_injected,
            on_step_action=on_step_action,
        ),
        branch_context=BranchContext(
            branch_engine=branch_engine,
            branch_id=branch_id,
            branch_role_kind=branch_role_kind,
            hard_steer_event=hard_steer_event,
        ),
    )


def make_branch_engine(
    *,
    parent_session_id: str = "trunk",
    trunk_goal: str = "",
    trunk_messages_provider: Callable[[], Sequence[dict[str, Any] | Any]] | None = None,
    snapshot_dir: Path | None = None,
    graph_path: Path | None = None,
    max_active_branches: int = 4,
    max_branch_depth: int = 2,
    max_idle_branches: int = DEFAULT_MAX_IDLE_BRANCHES,
    max_review_rounds: int = DEFAULT_MAX_REVIEW_ROUNDS,
    branch_default_context: ContextMode = "summary",
    mode_default_context: ContextMode | None = None,
    max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,
    token_budget: int | None = None,
    prune_policy: PrunePolicy = "mark_stale",
    require_review_items: bool = True,
    root: Path | None = None,
    worktree_store: WorktreeStore | None = None,
    runner: BranchRunner | None = None,
    router_hook: RouterHook | None = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    on_notice: Callable[[str], None] | None = None,
    parent_turn_provider: Callable[[], str | None] | None = None,
    budget_resolver: Callable[[BranchHandle], tuple[int | None, int | None]] | None = None,
) -> BranchEngine:
    """测试工厂：把扁平关键字规整为强类型运行时对象并走 ``BranchEngine.from_runtime``。"""
    return BranchEngine.from_runtime(
        limits=BranchEngineLimits(
            max_active_branches=max_active_branches,
            max_branch_depth=max_branch_depth,
            max_idle_branches=max_idle_branches,
            max_review_rounds=max_review_rounds,
            max_context_tokens=max_context_tokens,
            token_budget=token_budget,
        ),
        review_policy=BranchReviewPolicy(
            branch_default_context=branch_default_context,
            mode_default_context=mode_default_context,
            prune_policy=prune_policy,
            require_review_items=require_review_items,
        ),
        bindings=BranchRuntimeBindings(
            parent_session_id=parent_session_id,
            trunk_goal=trunk_goal,
            trunk_messages_provider=trunk_messages_provider,
            snapshot_dir=snapshot_dir,
            graph_path=graph_path,
            root=root,
            worktree_store=worktree_store,
            runner=runner,
            router_hook=router_hook,
            on_event=on_event,
            on_notice=on_notice,
            parent_turn_provider=parent_turn_provider,
            budget_resolver=budget_resolver,
        ),
    )
