"""Agent 与 BranchEngine 的强类型运行时装配值对象（0035 PR1）。

将 87 个散落的关键字参数与 BranchEngine 的 23 个参数收敛为内聚、不可变的
dataclass 边界对象，由 ``Agent.from_runtime(...)`` 与 ``BranchEngine.from_runtime(...)``
作为唯一强类型生产装配入口；Agent 直接进入 typed 初始化，原 ``__init__``
单向归一化，BranchEngine 仍待 0038 A3 收敛。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from xsgent.agent.branch import (
    DEFAULT_MAX_ACTIVE_ROUTERS,
    DEFAULT_MAX_IDLE_BRANCHES,
    DEFAULT_ROUTER_DEBOUNCE_MS,
    DEFAULT_ROUTER_EFFORT,
    ContextMode,
    InboxEnvelope,
    PrunePolicy,
    RoleKind,
)
from xsgent.agent.branch.engine import DEFAULT_MAX_REVIEW_ROUNDS
from xsgent.agent.experts import AgentFeatures
from xsgent.agent.goal import DEFAULT_GOAL_MAX_ROUNDS
from xsgent.config import (
    DEFAULT_BRANCH_DEFAULT_CONTEXT,
    DEFAULT_BRANCH_PRUNE_POLICY,
    DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS,
    DEFAULT_BRANCH_ROUTER_ENABLED,
    DEFAULT_BRANCH_VERIFIER_MAX_TURNS,
    DEFAULT_BRANCH_VERIFIER_TIMEOUT_SECONDS,
    DEFAULT_BRANCH_VERIFIER_TOKEN_LIMIT,
    DEFAULT_MAX_ACTIVE_BRANCHES,
    DEFAULT_MAX_BRANCH_DEPTH,
    DEFAULT_MAX_CONTEXT_TOKENS,
    DEFAULT_MAX_PARALLEL_TOOLS,
    DEFAULT_MAX_TURNS,
    DEFAULT_STRUCTURED_MAX_ATTEMPTS,
    DEFAULT_SUBAGENT_INHERIT_MCP,
    DEFAULT_SUBAGENT_TIMEOUT_SECONDS,
    PermissionRuleConfig,
    RuntimePolicy,
)

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

    from xsgent.agent.approval import ApprovalService
    from xsgent.agent.ask import AskService
    from xsgent.agent.auto_review import AutoReviewRuntime
    from xsgent.agent.branch import BranchEngine, BranchHandle, BranchRunner
    from xsgent.agent.branch.engine import RouterHook
    from xsgent.agent.instruction_cleaning import InstructionCleaning
    from xsgent.agent.loop import (
        ModelPool,
        OnStepStart,
        OnStepUpdate,
        OnStepUsage,
        OnToolCall,
    )
    from xsgent.agent.session import Session
    from xsgent.agent.tools import ToolRegistry
    from xsgent.agent.worktrees import WorktreeStore
    from xsgent.config import ModelPrice
    from xsgent.llm import LLM, TokenUsage, ToolCall
    from xsgent.status import StatusActivity, StatusPhase


@dataclass(frozen=True)
class TurnLimits:
    """单回合与目标循环的硬上限配置。"""

    max_turns: int = DEFAULT_MAX_TURNS
    goal_max_rounds: int = DEFAULT_GOAL_MAX_ROUNDS
    max_budget_usd: float | None = None
    model_price: ModelPrice | None = None
    max_parallel_tools: int = DEFAULT_MAX_PARALLEL_TOOLS
    structured_max_attempts: int = DEFAULT_STRUCTURED_MAX_ATTEMPTS
    output_schema: dict[str, Any] | None = None


@dataclass(frozen=True)
class ContextOptions:
    """上下文窗口、压缩与多模态能力配置。"""

    max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS
    compact_keep_tokens: int | None = None
    auto_compact: bool = True
    supports_vision: bool | None = None
    context_soft_limit: int | None = None
    extra_prompt_notes: Sequence[str] = ()
    mcp_prompt_notes: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BranchOptions:
    """分支协作、路由与自动评审静态配置。"""

    max_branch_depth: int = DEFAULT_MAX_BRANCH_DEPTH
    max_active_branches: int = DEFAULT_MAX_ACTIVE_BRANCHES
    max_idle_branches: int = DEFAULT_MAX_IDLE_BRANCHES
    branch_max_turns: int | None = None
    branch_timeout_seconds: float | None = DEFAULT_SUBAGENT_TIMEOUT_SECONDS
    branch_model: str | None = None
    branch_reasoning_effort: str | None = None
    branch_default_context: ContextMode = DEFAULT_BRANCH_DEFAULT_CONTEXT
    branch_inherit_mcp: bool = DEFAULT_SUBAGENT_INHERIT_MCP
    branch_router_enabled: bool = DEFAULT_BRANCH_ROUTER_ENABLED
    branch_router_model: str | None = None
    branch_router_effort: str | None = DEFAULT_ROUTER_EFFORT
    branch_max_active_routers: int = DEFAULT_MAX_ACTIVE_ROUTERS
    branch_router_debounce_ms: int = DEFAULT_ROUTER_DEBOUNCE_MS
    branch_prune_policy: PrunePolicy = DEFAULT_BRANCH_PRUNE_POLICY
    branch_verifier_timeout_seconds: float = DEFAULT_BRANCH_VERIFIER_TIMEOUT_SECONDS
    branch_verifier_max_turns: int = DEFAULT_BRANCH_VERIFIER_MAX_TURNS
    branch_verifier_token_limit: int | None = DEFAULT_BRANCH_VERIFIER_TOKEN_LIMIT
    branch_require_review_items: bool = DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS


@dataclass(frozen=True)
class AgentOptions:
    """Agent 运行时静态选项集合（复用既有 RuntimePolicy，不承载 L0 Settings 或 UI 对象）。"""

    model: str | None = None
    reasoning_effort: str | None = None
    agent_label: str = "main"
    limits: TurnLimits = field(default_factory=TurnLimits)
    context: ContextOptions = field(default_factory=ContextOptions)
    branch: BranchOptions = field(default_factory=BranchOptions)
    policy: RuntimePolicy | None = None
    worktree_post_apply_cmd: str | None = None
    defer_builtin_tools: bool = False
    defer_tool_groups: Sequence[str] = ()
    permission_rules: Sequence[PermissionRuleConfig] = ()
    checkpoints: bool = False


@dataclass(frozen=True)
class AgentDependencies:
    """Agent 运行所需的外部服务与客户端依赖（仅声明引用，不改变所有权语义）。"""

    llm: LLM
    registry: ToolRegistry
    approval_service: ApprovalService
    ask_service: AskService | None = None
    auto_review: AutoReviewRuntime | None = None
    compact_llm: LLM | None = None
    judge_llm: LLM | None = None
    cleaning_llm: LLM | None = None
    web_digest_llm: LLM | None = None
    web_digest_model: str | None = None
    instruction_cleaning: InstructionCleaning | None = None
    features: AgentFeatures | None = None
    model_pool: ModelPool | None = None
    llm_factory: Callable[[str], LLM] | None = None
    llm_effort_factory: Callable[[str, str | None], LLM] | None = None
    effort_resolver: Callable[[str | None, str | None], tuple[str | None, str | None]] | None = None
    live_effort_getter: Callable[[Session], tuple[str | None, str | None]] | None = None
    context_budget_for: Callable[[str | None], int] | None = None

    def __post_init__(self) -> None:
        if self.llm is None:
            raise ValueError("AgentDependencies.llm 不能为空")
        if self.registry is None:
            raise ValueError("AgentDependencies.registry 不能为空")
        if self.approval_service is None:
            raise ValueError("AgentDependencies.approval_service 不能为空")


@dataclass(frozen=True)
class AgentCallbacks:
    """Agent 流式输出与生命周期回调集合（全部可选，缺省为 no-op）。"""

    on_text: Callable[[str], None] | None = None
    on_reasoning: Callable[[str], None] | None = None
    on_tool_call: OnToolCall | None = None
    on_tool_result: Callable[[ToolCall, str], None] | None = None
    on_usage: Callable[[TokenUsage, TokenUsage], None] | None = None
    on_notice: Callable[[str], None] | None = None
    on_status: Callable[[StatusPhase, str], None] | None = None
    on_activity: Callable[[StatusActivity, str], None] | None = None
    on_step_start: OnStepStart | None = None
    on_step_update: OnStepUpdate | None = None
    on_step_usage: OnStepUsage | None = None
    on_effort_changed: Callable[[str | None], None] | None = None
    on_schedules_changed: Callable[[], None] | None = None
    take_interjections: Callable[[], Sequence[str | InboxEnvelope]] | None = None
    on_envelope_injected: Callable[[InboxEnvelope, int], None] | None = None
    on_step_action: Callable[[int, str, str, str], None] | None = None


@dataclass(frozen=True)
class BranchContext:
    """子分支或共享引擎绑定上下文（借用父级共享对象，子 Agent 不得关闭父级资源）。"""

    branch_engine: BranchEngine | None = None
    branch_id: str = "trunk"
    branch_role_kind: RoleKind = "trunk"
    hard_steer_event: asyncio.Event | None = None


@dataclass(frozen=True)
class BranchEngineLimits:
    """BranchEngine 并发、深度与上下文预算限制。"""

    max_active_branches: int = DEFAULT_MAX_ACTIVE_BRANCHES
    max_branch_depth: int = DEFAULT_MAX_BRANCH_DEPTH
    max_idle_branches: int = DEFAULT_MAX_IDLE_BRANCHES
    max_review_rounds: int = DEFAULT_MAX_REVIEW_ROUNDS
    max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS
    token_budget: int | None = None

    def __post_init__(self) -> None:
        if self.max_active_branches < 1:
            raise ValueError("BranchEngineLimits.max_active_branches 必须 >= 1")
        if self.max_branch_depth < 0:
            raise ValueError("BranchEngineLimits.max_branch_depth 不能为负数")
        if self.max_idle_branches < 1:
            raise ValueError("BranchEngineLimits.max_idle_branches 必须 >= 1")
        if self.max_review_rounds < 1:
            raise ValueError("BranchEngineLimits.max_review_rounds 必须 >= 1")


@dataclass(frozen=True)
class BranchReviewPolicy:
    """BranchEngine 默认上下文、剪枝与结构化验收策略。"""

    branch_default_context: ContextMode = DEFAULT_BRANCH_DEFAULT_CONTEXT
    mode_default_context: ContextMode | None = None
    prune_policy: PrunePolicy = DEFAULT_BRANCH_PRUNE_POLICY
    require_review_items: bool = DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS


@dataclass(frozen=True)
class BranchRuntimeBindings:
    """BranchEngine 绑定到宿主会话、工作区与回调的运行时接口。"""

    parent_session_id: str = "trunk"
    trunk_goal: str = ""
    trunk_messages_provider: Callable[[], Sequence[ChatCompletionMessageParam]] | None = None
    snapshot_dir: Path | None = None
    graph_path: Path | None = None
    root: Path | None = None
    worktree_store: WorktreeStore | None = None
    runner: BranchRunner | None = None
    router_hook: RouterHook | None = None
    on_event: Callable[[str, dict[str, Any]], None] | None = None
    on_notice: Callable[[str], None] | None = None
    parent_turn_provider: Callable[[], str | None] | None = None
    budget_resolver: Callable[[BranchHandle], tuple[int | None, int | None]] | None = None


def agent_kwargs_from_runtime(
    *,
    deps: AgentDependencies,
    options: AgentOptions,
    callbacks: AgentCallbacks | None = None,
    branch_context: BranchContext | None = None,
) -> dict[str, Any]:
    """将强类型装配对象规整为 Agent.__init__ 的显式关键字参数（单一真源映射）。"""
    cb = callbacks or AgentCallbacks()
    bc = branch_context or BranchContext()
    limits = options.limits
    ctx = options.context
    br = options.branch

    kwargs: dict[str, Any] = {
        "llm": deps.llm,
        "compact_llm": deps.compact_llm,
        "context_budget_for": deps.context_budget_for,
        "judge_llm": deps.judge_llm,
        "instruction_cleaning": deps.instruction_cleaning,
        "cleaning_llm": deps.cleaning_llm,
        "web_digest_llm": deps.web_digest_llm,
        "web_digest_model": deps.web_digest_model,
        "supports_vision": ctx.supports_vision,
        "registry": deps.registry,
        "approval_service": deps.approval_service,
        "auto_review": deps.auto_review,
        "ask_service": deps.ask_service,
        "max_context_tokens": ctx.max_context_tokens,
        "compact_keep_tokens": ctx.compact_keep_tokens,
        "auto_compact": ctx.auto_compact,
        "goal_max_rounds": limits.goal_max_rounds,
        "max_turns": limits.max_turns,
        "max_budget_usd": limits.max_budget_usd,
        "model_price": limits.model_price,
        "subagent_max_turns": br.branch_max_turns,
        "max_branch_depth": br.max_branch_depth,
        "max_active_branches": br.max_active_branches,
        "max_idle_branches": br.max_idle_branches,
        "branch_max_turns": br.branch_max_turns,
        "branch_timeout_seconds": br.branch_timeout_seconds,
        "branch_model": br.branch_model,
        "branch_reasoning_effort": br.branch_reasoning_effort,
        "branch_default_context": br.branch_default_context,
        "branch_inherit_mcp": br.branch_inherit_mcp,
        "branch_router_enabled": br.branch_router_enabled,
        "branch_router_model": br.branch_router_model,
        "branch_router_effort": br.branch_router_effort,
        "branch_max_active_routers": br.branch_max_active_routers,
        "branch_router_debounce_ms": br.branch_router_debounce_ms,
        "branch_prune_policy": br.branch_prune_policy,
        "branch_verifier_timeout_seconds": br.branch_verifier_timeout_seconds,
        "branch_verifier_max_turns": br.branch_verifier_max_turns,
        "branch_verifier_token_limit": br.branch_verifier_token_limit,
        "branch_require_review_items": br.branch_require_review_items,
        "policy": options.policy,
        "worktree_post_apply_cmd": options.worktree_post_apply_cmd,
        "max_parallel_tools": limits.max_parallel_tools,
        "defer_builtin_tools": options.defer_builtin_tools,
        "defer_tool_groups": options.defer_tool_groups,
        "permission_rules": options.permission_rules,
        "output_schema": limits.output_schema,
        "structured_max_attempts": limits.structured_max_attempts,
        "model": options.model,
        "reasoning_effort": options.reasoning_effort,
        "agent_label": options.agent_label,
        "extra_prompt_notes": ctx.extra_prompt_notes,
        "mcp_prompt_notes": ctx.mcp_prompt_notes,
        "context_soft_limit": ctx.context_soft_limit,
        "checkpoints": options.checkpoints,
        "features": deps.features,
        "model_pool": deps.model_pool,
        "llm_factory": deps.llm_factory,
        "llm_effort_factory": deps.llm_effort_factory,
        "effort_resolver": deps.effort_resolver,
        "live_effort_getter": deps.live_effort_getter,
        "branch_engine": bc.branch_engine,
        "branch_id": bc.branch_id,
        "branch_role_kind": bc.branch_role_kind,
        "hard_steer_event": bc.hard_steer_event,
        "take_interjections": cb.take_interjections,
        "on_envelope_injected": cb.on_envelope_injected,
        "on_step_action": cb.on_step_action,
        "on_effort_changed": cb.on_effort_changed,
        "on_schedules_changed": cb.on_schedules_changed,
    }
    if cb.on_text is not None:
        kwargs["on_text"] = cb.on_text
    if cb.on_reasoning is not None:
        kwargs["on_reasoning"] = cb.on_reasoning
    if cb.on_tool_call is not None:
        kwargs["on_tool_call"] = cb.on_tool_call
    if cb.on_tool_result is not None:
        kwargs["on_tool_result"] = cb.on_tool_result
    if cb.on_usage is not None:
        kwargs["on_usage"] = cb.on_usage
    if cb.on_notice is not None:
        kwargs["on_notice"] = cb.on_notice
    if cb.on_status is not None:
        kwargs["on_status"] = cb.on_status
    if cb.on_activity is not None:
        kwargs["on_activity"] = cb.on_activity
    if cb.on_step_start is not None:
        kwargs["on_step_start"] = cb.on_step_start
    if cb.on_step_update is not None:
        kwargs["on_step_update"] = cb.on_step_update
    if cb.on_step_usage is not None:
        kwargs["on_step_usage"] = cb.on_step_usage
    return kwargs
