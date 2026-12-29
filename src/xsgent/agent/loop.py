"""Agent 主循环：反复调用模型、执行工具，直到模型给出最终文本回答。"""

from __future__ import annotations

import asyncio  # 同一轮的多个一次性子代理并发执行
import contextlib  # 蜂群收尾时忽略记录失败
import contextvars  # 并行工具批内的审批等待墙钟区间跟踪
import difflib
import hashlib  # 计算提示词与工具 Schema 哈希
import json
import logging  # 运行日志（见 xsgent/logs.py）
import os  # 解析模型给的原始参数以校验升权字段
import re  # 解析验收命令的退出码
import time  # 回合、模型请求与工具的耗时
from collections.abc import Callable, Mapping, Sequence  # 回调函数与提示词片段的类型标注
from dataclasses import dataclass, replace  # 更新工具上下文（留底目录）
from datetime import datetime
from pathlib import Path  # 工作区根目录
from typing import TYPE_CHECKING, Any, Literal, cast

# 消息和工具参数在 OpenAI SDK 里的类型
from pydantic import ValidationError  # 校验 subagent 参数

from xsgent.agent.approval import (  # 审批服务、结果与审批记忆
    ApprovalOutcome,
    ApprovalService,
    approval_rule_for,
    command_prefix,
    is_allowed,
    write_grant_rule_for,
)
from xsgent.agent.ask import AskOutcome, AskService  # 交互式提问服务（设计 0019）
from xsgent.agent.ask_tool import (  # ask_user 内置提问工具
    ASK_TOOL_NAME,
    ASK_UNAVAILABLE_RESULT,
    MAX_ASKS_PER_TURN,
    AskUserArgs,
    ask_tool_schema,
    build_ask_options,
    format_ask_result,
)
from xsgent.agent.auto_review import AutoReviewHook, AutoReviewRuntime
from xsgent.agent.branch import (  # 统一分支协作引擎（设计 0017）
    BRANCH_DEPTH_EXCEEDED,
    BRANCH_LIST_TOOL,
    BRANCH_LOGS_TOOL,
    BRANCH_REVIEW_TOOL,
    BRANCH_SEND_TOOL,
    BRANCH_SPAWN_TOOL,
    BRANCH_STOP_TOOL,
    BRANCH_TOOL_NAMES,
    BRANCH_WAIT_TOOL,
    DEFAULT_MAX_ACTIVE_ROUTERS,
    DEFAULT_MAX_IDLE_BRANCHES,
    DEFAULT_ROUTER_DEBOUNCE_MS,
    DEFAULT_ROUTER_EFFORT,
    FACTS_READ_TOOL,
    SIGNAL_EMIT_TOOL,
    TRUNK_NOTE,
    BranchControlError,
    BranchEngine,
    BranchHandle,
    BranchListArgs,
    BranchLogsArgs,
    BranchReviewArgs,
    BranchSendArgs,
    BranchSpawnArgs,
    BranchStopArgs,
    BranchTurnResult,
    BranchWaitArgs,
    ContextMode,
    FactsReadArgs,
    InboxEnvelope,
    PrunePolicy,
    ReviewItemVerdict,
    RoleKind,
    SignalEmitArgs,
    SignalRouter,
    VerifierSignalEmitArgs,
    allowed_worktree_tools,
    branch_tool_schemas,
    format_branch_note,
    format_verifier_note,
)
from xsgent.agent.branch.budget import BUDGET_THRESHOLDS, BudgetAction, BudgetSupervisor
from xsgent.agent.branch.handoff import (
    HandoffError,
    HandoffStore,
    build_manifest,
    collect_worktree_state,
)
from xsgent.agent.branch.run_trace import (
    RunTrace,
    normalize_cancel_reason,
    normalize_cancel_source,
)
from xsgent.agent.compaction import (  # 上下文自动压缩
    CompactionError,
    auto_compact_threshold,
    compact_session,
    needs_auto_compaction,
)
from xsgent.agent.context import (  # Token 估算
    estimate_messages_tokens,
    estimate_tokens,
)
from xsgent.agent.context_snapshots import default_context_snapshot_store
from xsgent.agent.experts import AgentFeatures, ExpertSpec  # 专家、skill、钩子契约
from xsgent.agent.file_state_view import FileHintProjector
from xsgent.agent.goal import (  # 长任务目标：评估器与续跑提示词
    DEFAULT_GOAL_MAX_ROUNDS,
    DEFAULT_GOAL_NO_PROGRESS_LIMIT,
    GoalEvaluationError,
    GoalStatus,
    Verdict,
    continuation_message,
    evaluate_goal,
    goal_prompt_note,
)
from xsgent.agent.instruction_cleaning import (  # 过长项目指令的清洗（缓存 + 同步生成）
    InstructionCleaning,
    cached_replacements,
    describe_outcome,
    ensure_cleaned,
)
from xsgent.agent.kernel import (
    BudgetController,
    ContextPipeline,
    SecurityGate,
    ToolResult,
    ToolRuntime,
    WorkspaceState,
)
from xsgent.agent.kernel.stream_reducer import TurnStreamReducer
from xsgent.agent.kernel.tool_runtime import finalize_tool_result
from xsgent.agent.mcp_discovery import discovery_registry, resolve_mcp_call_with_meta
from xsgent.agent.permissions import (  # 权限状态与模式比较
    ApprovalPolicy,
    SandboxMode,
    effective_child_permission,
    is_wider_mode,
)
from xsgent.agent.recovery import recover_interrupted_session
from xsgent.agent.result_tools import session_spill_dir  # 长命令输出的留底目录
from xsgent.agent.scheduler import (  # 定时任务控制面工具
    SCHEDULE_TOOL_NAME,
    ScheduleToolArgs,
    execute_schedule_action,
    schedule_tool_schema,
)
from xsgent.agent.session import (  # 会话：历史、用量、持久化
    Session,
    SessionError,
    TurnClaim,
    TurnOutcome,
    create_child_session,
)
from xsgent.agent.settlement import ToolBatchSettlement, terminal_state_for_status
from xsgent.agent.sleep_tool import (  # 回合内短等待工具
    SLEEP_TOOL_NAME,
    SleepToolArgs,
    execute_sleep,
    sleep_tool_schema,
)
from xsgent.agent.stats import prompt_sections, stats_for  # /stats 效率统计
from xsgent.agent.structured import parse_structured_text, repair_message  # 结构化输出校验
from xsgent.agent.telemetry import (  # 设计 0010 遥测模型
    ReasonCode,
    ToolExecMeta,
    ToolStatus,
    TurnAccumulator,
    TurnStatus,
    classify_tool_error_text,
    detect_masked_verify_failure,
    harness_fingerprint,
    ms_since,
    new_batch_id,
    new_turn_id,
    usage_to_dict,
)
from xsgent.agent.todo import (  # 会话级任务清单
    TODO_TOOL_NAME,
    TodoWriteArgs,
    render_todos,
    todo_tool_schema,
)
from xsgent.agent.tool_pipeline import (  # 工具执行前 waterfall 门控（设计 0001 阶段 3）
    ToolGateDecision,
    ToolGateOutcome,
    ToolGateRequest,
    ToolPipeline,
    gate_denied_message,
)
from xsgent.agent.tools import (  # 工具注册表、工具错误与升权参数限制
    MAX_JUSTIFICATION_CHARS,
    ToolError,
    ToolRegistry,
    truncate_output,
)
from xsgent.agent.worktrees import (
    ERR_CONFLICT,
    WorktreeApplyArgs,
    WorktreeDiffArgs,
    WorktreeError,
    WorktreeIdArgs,
    WorktreeListArgs,
    WorktreeRecord,
    WorktreeRmArgs,
    WorktreeStore,
    apply_worktree_with_policy,
    format_worktree_list,
    worktree_tool_schemas,
)
from xsgent.attachments import (
    Attachment,
    build_user_content,
)
from xsgent.config import (  # 默认上下文预算、压缩保留量、轮数与分支限制
    DEFAULT_BRANCH_DEFAULT_CONTEXT,
    DEFAULT_BRANCH_PRUNE_POLICY,
    DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS,
    DEFAULT_BRANCH_ROUTER_ENABLED,
    DEFAULT_BRANCH_VERIFIER_MAX_TURNS,
    DEFAULT_BRANCH_VERIFIER_TIMEOUT_SECONDS,
    DEFAULT_BRANCH_VERIFIER_TOKEN_LIMIT,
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
from xsgent.errors import classify_error  # 工具异常三分类（可重试/不可重试/需要人工介入)
from xsgent.llm import (  # 模型客户端和流式事件类型
    ACTIVE_SPEND_BUDGET,
    LLM,
    AssistantTurn,
    BudgetLimitError,
    SpendBudget,
    TokenUsage,
    ToolCall,
)
from xsgent.logs import get_logger, preview  # 运行日志
from xsgent.persona import (  # ~/.xsgent/SOUL.md 与 USER.md
    persona_prompt_note,
    stat_persona_files,
)
from xsgent.project_context import (  # AGENTS.md 项目指令与环境信息
    agents_md_bootstrap_note,
    environment_note,
    project_instructions_note,
    stat_instruction_files,
)
from xsgent.prompt import build_system_prompt, permission_prompt_text  # 系统提示词与权限说明
from xsgent.status import StatusActivity, StatusPhase, activity_for_tool  # 任务活动
from xsgent.winconsole import hidden_window_kwargs

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入约 0.45 s，推迟到真正发请求时
    from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

    from xsgent.agent.runtime_config import (
        AgentCallbacks,
        AgentDependencies,
        AgentOptions,
        BranchContext,
    )

_log = get_logger(__name__)

# 文本增量回调：模型每输出一段文字就调用一次
OnText = Callable[[str], None]
# 推理模型思考过程的回调（只展示，不进入会话历史）
OnReasoning = Callable[[str], None]
# 工具调用开始时的回调（用于展示给用户）
OnToolCall = Callable[[ToolCall], None]
# 工具执行结束时的回调（用于展示结果）
OnToolResult = Callable[[ToolCall, str], None]
# 用量回调：参数是“本次调用的用量”和“会话累计用量”
OnUsage = Callable[[TokenUsage, TokenUsage], None]
# 通知回调：打印上下文裁剪等提示信息
OnNotice = Callable[[str], None]
# 状态回调：阶段变化或工具切换时通知展示层（detail 目前只放工具名）
OnStatus = Callable[[StatusPhase, str], None]
# 活动回调：细分活动种类 + 详情（文件名/关键词/命令开头等）
OnActivity = Callable[[StatusActivity, str], None]
# 本步开始回调：估算上行 token 与“是否估算值”标志
OnStepStart = Callable[[int, bool], None]
# 本步流式更新回调：已收到的下行 token 估算与“是否估算值”标志
OnStepUpdate = Callable[[int, bool], None]
# 本步用量回调：本次真实用量 + 本步耗时（秒），与 StepUsageRenderer.step_usage 一致
OnStepUsage = Callable[[TokenUsage, float], None]


def _ignore_text(text: str) -> None:
    """默认的文本回调：什么都不做。"""


def _ignore_reasoning(text: str) -> None:
    """默认的思考过程回调：什么都不做。"""


def _ignore_tool_call(call: ToolCall) -> None:
    """默认的工具调用回调：什么都不做。"""


def _ignore_tool_result(call: ToolCall, result: str) -> None:
    """默认的工具结果回调：什么都不做。"""


def _ignore_usage(turn_usage: TokenUsage, total_usage: TokenUsage) -> None:
    """默认的用量回调：什么都不做。"""


def _ignore_notice(message: str) -> None:
    """默认的通知回调：什么都不做。"""


def _ignore_status(phase: StatusPhase, detail: str) -> None:
    """默认的状态回调：什么都不做。"""


def _ignore_activity(activity: StatusActivity, detail: str) -> None:
    """默认的活动回调：什么都不做。"""


def _ignore_step_start(tokens_up: int, estimated: bool) -> None:
    """默认的本步开始回调：什么都不做。"""


def _ignore_step_update(tokens_down: int, estimated: bool) -> None:
    """默认的本步流式更新回调：什么都不做。"""


def _ignore_step_usage(usage: TokenUsage, elapsed: float) -> None:
    """默认的本步用量回调：什么都不做。"""


def _bind_activity(renderer: Any) -> OnActivity | None:
    """取渲染器的 activity(activity, detail)；没有则返回 None。"""
    method = getattr(renderer, "activity", None)
    if not callable(method):
        return None

    def call(activity: StatusActivity, detail: str) -> None:
        method(activity, detail)

    return call


def _bind_step_start(renderer: Any) -> OnStepStart | None:
    """把渲染器的 step_start(tokens_up, *, estimated=...) 适配成位置参数回调。"""
    method = getattr(renderer, "step_start", None)
    if not callable(method):
        return None

    def call(tokens_up: int, estimated: bool) -> None:
        method(tokens_up, estimated=estimated)

    return call


def _bind_step_update(renderer: Any) -> OnStepUpdate | None:
    """把渲染器的 step_update(tokens_down, *, estimated=...) 适配成位置参数回调。"""
    method = getattr(renderer, "step_update", None)
    if not callable(method):
        return None

    def call(tokens_down: int, estimated: bool) -> None:
        method(tokens_down, estimated=estimated)

    return call


def _bind_step_usage(renderer: Any) -> OnStepUsage | None:
    """取渲染器的 step_usage(usage, elapsed)；签名与 StepUsageRenderer 一致。"""
    method = getattr(renderer, "step_usage", None)
    if not callable(method):
        return None

    def call(usage: TokenUsage, elapsed: float) -> None:
        method(usage, elapsed)

    return call


# 子代理完成事件里保存的最终回答摘要最多多少字符（只用于审计，不进入父上下文）
MAX_SUBAGENT_SUMMARY_CHARS = 200


class ModelPool:
    """委派树内按 (模型名, 思考强度) 复用 LLM 客户端；默认组合直接复用根会话客户端。

    只有通过工厂创建的额外客户端归池管理，`aclose()` 时统一关闭；
    根会话自己的客户端仍由创建者（CLI 回合函数）关闭。
    """

    def __init__(
        self,
        factory: Callable[[str], LLM] | None = None,
        *,
        default_model: str | None,
        default_llm: LLM,
        default_effort: str | None = None,
        effort_factory: Callable[[str, str | None], LLM] | None = None,
    ) -> None:
        self._factory = factory
        self._effort_factory = effort_factory
        self._default_model = default_model
        self._default_effort = default_effort
        self._default_llm = default_llm
        self._clients: dict[tuple[str, str | None], LLM] = {}

    def update_default_effort(self, effort: str | None) -> None:
        """主客户端即时切换思考强度后同步默认强度标签，避免池内命中旧档位。"""
        self._default_effort = effort

    def client_for(self, model: str | None, *, reasoning_effort: str | None = None) -> LLM:
        """取某个 (模型, 思考强度) 的客户端：与根会话一致则复用主客户端，其余按需创建并缓存。"""
        target_model = model if model is not None else self._default_model
        if target_model is None or (
            target_model == self._default_model and reasoning_effort == self._default_effort
        ):
            return self._default_llm
        key = (target_model, reasoning_effort)
        client = self._clients.get(key)
        if client is None:
            if self._effort_factory is not None:
                client = self._effort_factory(target_model, reasoning_effort)
            elif self._factory is not None:
                if target_model == self._default_model:
                    return self._default_llm
                client = self._factory(target_model)
            else:
                raise RuntimeError("没有配置模型客户端工厂")
            self._clients[key] = client
        return client

    async def aclose(self) -> None:
        """关闭所有由工厂创建的额外模型客户端（不动主客户端）。"""
        clients = list(self._clients.values())
        self._clients.clear()
        for client in clients:
            await client.aclose()


# 当前并发工具批内的审批等待时间区间（单调时钟秒）：用于按区间并集扣减真实阻塞墙钟
_BATCH_APPROVAL_INTERVALS: contextvars.ContextVar[list[tuple[float, float]] | None] = (
    contextvars.ContextVar("xsgent_batch_approval_intervals", default=None)
)
# 当前工具批内的交互式提问等待时间区间（单调时钟秒）：从 tool_wall 与 active 中扣除用户思考时间
_BATCH_ASK_INTERVALS: contextvars.ContextVar[list[tuple[float, float]] | None] = (
    contextvars.ContextVar("xsgent_batch_ask_intervals", default=None)
)
# 当前工具调用所属的批次结算器与下标：用于审批/提问等待期间准确标注 pending 状态
_CURRENT_SETTLEMENT: contextvars.ContextVar[tuple[ToolBatchSettlement, int] | None] = (
    contextvars.ContextVar("xsgent_current_settlement", default=None)
)


def merge_intervals_ms(intervals: Sequence[tuple[float, float]]) -> int:
    """合并重叠的单调时钟时间区间 ``(start_mono, end_mono)`` 并返回总毫秒数。"""
    cleaned = sorted((s, e) for s, e in intervals if e > s)
    if not cleaned:
        return 0
    cur_start, cur_end = cleaned[0]
    total_s = 0.0
    for start, end in cleaned[1:]:
        if start <= cur_end:
            if end > cur_end:
                cur_end = end
        else:
            total_s += cur_end - cur_start
            cur_start, cur_end = start, end
    total_s += cur_end - cur_start
    return max(0, round(total_s * 1000))


class _HardSteerInterrupt(Exception):
    """内部控制信号：收到 urgency=hard 信封时安全中止当前未落盘的流式生成并立即重算。"""


# 取消后等待后台写者结算的宽限（秒）；超出仍有写者→pending_settlement
BRANCH_CLEANUP_GRACE_SECONDS = 1.0


async def settle_branch_writers(
    grace_seconds: float | None = None, *, job_ids: list[str] | None = None
) -> bool:
    """等待后台写者退出；超出清理宽限仍有运行中后台任务返回 True。"""
    grace = BRANCH_CLEANUP_GRACE_SECONDS if grace_seconds is None else grace_seconds
    deadline = time.monotonic() + max(0.0, grace)
    from xsgent.agent import background

    while True:
        candidates = list(background.JOBS.jobs.items())
        if job_ids is not None:
            wanted = set(job_ids)
            candidates = [(jid, job) for jid, job in candidates if jid in wanted]
        running = [jid for jid, job in candidates if getattr(job, "returncode", None) is None]
        if not running:
            return False
        if time.monotonic() >= deadline:
            return True
        await asyncio.sleep(0.02)


class AgentError(RuntimeError):
    """Agent 循环无法继续时抛出的错误，例如达到最大轮数。"""

    def __init__(
        self,
        message: str,
        *,
        status: TurnStatus | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code


# Stop 钩子最多让同一回合续跑几次（防止钩子与模型互相打转）
MAX_STOP_HOOK_ROUNDS = 3
# 子代理未产生任何文件改动时允许连续自动压缩的上限（防止压缩死亡循环空转）
MAX_SUBAGENT_STALL_COMPACTIONS = 3
# 识别旧接口里混入 extra_prompt_notes 的 MCP 服务器说明段落
_MCP_NOTE_HEADER = re.compile(r"^MCP server `([^`]+)`")
# 卡死循环时补给模型的工具结果前缀（用于识别并停止回合）
_STUCK_PREFIX = "错误：[repeat-stop] "
# 同一 (工具, 参数) 连续出现第几次时提醒模型换思路 / 直接停止回合
REPEAT_WARN_AT = 3
REPEAT_STOP_AT = 5


class RepeatGuard:
    """检测模型在一个回合内用完全相同的参数反复调用同一个工具（典型的“卡死循环”）。"""

    def __init__(self) -> None:
        self._last: tuple[str, str] | None = None
        self.count = 0

    @staticmethod
    def _signature(call: ToolCall) -> tuple[str, str]:
        try:  # 参数按 JSON 规范化，键顺序/空白不同也算同一次调用
            normalized = json.dumps(json.loads(call.arguments or "{}"), sort_keys=True)
        except json.JSONDecodeError:
            normalized = call.arguments
        return call.name, normalized

    def observe(self, call: ToolCall) -> int:
        """记录一次调用，返回它是连续第几次出现。"""
        signature = self._signature(call)
        self.count = self.count + 1 if signature == self._last else 1
        self._last = signature
        return self.count

    @staticmethod
    def warning(call: ToolCall, count: int) -> str:
        return (
            f"\n\n[xsgent] 注意：你已连续 {count} 次用完全相同的参数调用 {call.name}，"
            "结果不会改变。换一种方法，或停下来向用户说明遇到的问题。"
        )


def _approval_reason_code(outcome: ApprovalOutcome) -> ReasonCode:
    if outcome is ApprovalOutcome.REJECTED:
        return ReasonCode.APPROVAL_REJECTED
    if outcome is ApprovalOutcome.CANCELLED:
        return ReasonCode.APPROVAL_CANCELLED
    return ReasonCode.APPROVAL_UNAVAILABLE


def approval_denied_message(tool_name: str, outcome: ApprovalOutcome) -> str:
    """把非 allowed-once 的审批结果变成回传给模型的错误文本。"""
    if outcome is ApprovalOutcome.REJECTED:
        return f"错误：审批被拒绝（rejected），{tool_name} 没有执行。请停止并解释，不要绕路重试。"
    if outcome is ApprovalOutcome.CANCELLED:
        return f"错误：审批被取消（cancelled），{tool_name} 没有执行。请停止并解释，不要绕路重试。"
    return (
        f"错误：审批通道不可用（unavailable），{tool_name} 没有执行。请停止并解释，不要绕路重试。"
    )


class EscalationError(ValueError):
    """升权参数不合法：不弹审批，直接作为工具错误回传给模型。"""


class EscalationRequest:
    """一次经过校验的升权申请。"""

    __slots__ = ("justification", "target")

    def __init__(self, target: SandboxMode, justification: str) -> None:
        self.target = target
        self.justification = justification


ESCALATION_TOOLS = frozenset({"write_file", "edit_file", "multi_edit", "run_command", "ssh_exec"})
WRITE_GRANT_TOOLS = frozenset({"write_file", "edit_file", "multi_edit", "run_command"})
MAX_WRITE_GRANT_ROOTS = 4
MAX_WRITE_GRANT_PATH_CHARS = 512
_BLOCKED_GRANT_DIRS = frozenset(
    {
        "/etc",
        "/usr",
        "/bin",
        "/sbin",
        "/lib",
        "/lib64",
        "/var",
        "/home",
        "/root",
        "/opt",
        "/System",
        "/Library",
    }
)
_WINDOWS_BLOCKED_TOP_DIRS = frozenset(
    {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "users",
        "recovery",
        "system volume information",
    }
)


def _is_blocked_grant_dir(resolved: Path) -> bool:
    """判断路径是否命中 POSIX 或 Windows 系统关键目录黑名单。"""
    raw = str(resolved)
    # WindowsPath("/etc") 会渲染成 "\\etc"；比较 POSIX 黑名单前统一分隔符。
    if raw in _BLOCKED_GRANT_DIRS or raw.replace("\\", "/") in _BLOCKED_GRANT_DIRS:
        return True
    # 兼容 Windows 路径（包括测试环境传入的 PureWindowsPath 或原生 nt 路径）
    norm = raw.replace("/", "\\").rstrip("\\")
    lower = norm.casefold()
    if len(norm) >= 3 and norm[1:3] == ":\\":
        rel = lower[3:]
        top = rel.split("\\", 1)[0]
        if top in _WINDOWS_BLOCKED_TOP_DIRS and (
            "\\" not in rel or rel in {"windows\\system32", "windows\\syswow64"}
        ):
            return True
    if os.name == "nt":
        for env_key in (
            "SYSTEMROOT",
            "WINDIR",
            "PROGRAMFILES",
            "PROGRAMFILES(X86)",
            "PROGRAMDATA",
        ):
            val = os.environ.get(env_key, "").strip().replace("/", "\\").rstrip("\\").casefold()
            if val and (lower == val or lower == f"{val}\\system32"):
                return True
    return False


@dataclass(frozen=True)
class WriteGrantRequest:
    """一次经过校验的单次目录写授权申请（设计 0025）。"""

    roots: tuple[Path, ...]
    display_roots: tuple[str, ...]
    justification: str
    uses_tmp: bool = False


def parse_escalation(
    tool_name: str,
    arguments: str,
    current: SandboxMode,
) -> EscalationRequest | None:
    """解析并校验成对的升权参数；不需要升权（no-op）时返回 None。"""
    if tool_name not in ESCALATION_TOOLS:
        return None
    try:
        payload = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return None  # 让注册表按普通参数错误报告
    if not isinstance(payload, dict):
        return None

    raw_mode = payload.get("sandbox_permissions")
    raw_roots = payload.get("writable_roots")
    raw_reason = payload.get("justification")
    has_mode = raw_mode is not None
    has_roots = raw_roots is not None
    has_reason = raw_reason is not None
    if has_mode and has_roots:
        raise EscalationError("sandbox_permissions 和 writable_roots 不能同时出现，工具没有执行。")
    if has_roots:
        return None  # 交由 parse_write_grant 校验
    if not has_mode and not has_reason:
        return None
    if has_mode != has_reason:
        raise EscalationError("sandbox_permissions 和 justification 必须成对出现，工具没有执行。")
    if not isinstance(raw_mode, str):
        raise EscalationError(f"sandbox_permissions 不合法：{raw_mode!r}，工具没有执行。")
    try:
        target = SandboxMode(raw_mode)
    except ValueError as exc:
        raise EscalationError(f"sandbox_permissions 不合法：{raw_mode!r}，工具没有执行。") from exc
    if not isinstance(raw_reason, str):
        raise EscalationError("justification 必须是字符串，工具没有执行。")
    justification = raw_reason.strip()
    if not justification:
        raise EscalationError("justification 不能为空，工具没有执行。")
    if len(justification) > MAX_JUSTIFICATION_CHARS:
        raise EscalationError(
            f"justification 不能超过 {MAX_JUSTIFICATION_CHARS} 个字符，工具没有执行。"
        )
    if not is_wider_mode(target, current):
        return None  # 当前模式或更窄模式：no-op，不审批也不缩权
    return EscalationRequest(target, justification)


def parse_write_grant(
    tool_name: str,
    arguments: str,
    current: SandboxMode,
    *,
    workspace_root: Path,
    additional_roots: tuple[Path, ...] = (),
    session_tmp_fn: Callable[[], Path | None] | None = None,
) -> WriteGrantRequest | None:
    """解析并校验成对的目录写授权参数（writable_roots + justification，设计 0025）。"""
    if tool_name not in WRITE_GRANT_TOOLS:
        return None
    try:
        payload = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None

    raw_roots = payload.get("writable_roots")
    raw_mode = payload.get("sandbox_permissions")
    raw_reason = payload.get("justification")
    if raw_roots is None:
        return None
    if raw_mode is not None:
        raise EscalationError("sandbox_permissions 和 writable_roots 不能同时出现，工具没有执行。")
    if raw_reason is None:
        raise EscalationError("writable_roots 和 justification 必须成对出现，工具没有执行。")
    if not isinstance(raw_reason, str):
        raise EscalationError("justification 必须是字符串，工具没有执行。")
    justification = raw_reason.strip()
    if not justification:
        raise EscalationError("justification 不能为空，工具没有执行。")
    if len(justification) > MAX_JUSTIFICATION_CHARS:
        raise EscalationError(
            f"justification 不能超过 {MAX_JUSTIFICATION_CHARS} 个字符，工具没有执行。"
        )
    if not isinstance(raw_roots, list) or not raw_roots:
        raise EscalationError("writable_roots 必须是非空字符串列表，工具没有执行。")
    if len(raw_roots) > MAX_WRITE_GRANT_ROOTS:
        raise EscalationError(
            f"writable_roots 最多允许 {MAX_WRITE_GRANT_ROOTS} 个目录，工具没有执行。"
        )
    if current is SandboxMode.DANGER_FULL_ACCESS:
        return None  # danger-full-access 下为 no-op，不审批也不缩权

    ws_resolved = workspace_root.resolve()
    home_resolved = Path.home().resolve()
    existing_writable: list[Path] = []
    if current is SandboxMode.WORKSPACE_WRITE:
        existing_writable.append(ws_resolved)
        for extra in additional_roots:
            with contextlib.suppress(OSError):
                existing_writable.append(extra.resolve())

    roots: list[Path] = []
    display_roots: list[str] = []
    seen: set[Path] = set()
    uses_tmp = False

    for item in raw_roots:
        if not isinstance(item, str) or not item.strip():
            raise EscalationError("writable_roots 中的每一项都必须是非空字符串，工具没有执行。")
        raw_entry = item.strip()
        if len(raw_entry) > MAX_WRITE_GRANT_PATH_CHARS:
            raise EscalationError(
                f"writable_roots 路径长度不能超过 {MAX_WRITE_GRANT_PATH_CHARS} 字符，工具没有执行。"
            )
        if raw_entry.lower() == "tmp":
            if tool_name != "run_command":
                raise EscalationError(
                    'writable_roots 别名 "tmp" 仅支持 run_command，工具没有执行。'
                )
            tmp_dir = session_tmp_fn() if session_tmp_fn is not None else None
            if tmp_dir is None:
                raise EscalationError("当前会话没有可用的私有临时目录，无法解析 tmp 别名。")
            resolved = tmp_dir.resolve()
            uses_tmp = True
            if resolved not in seen:
                seen.add(resolved)
                roots.append(resolved)
                display_roots.append(f"tmp ({resolved})")
            continue

        expanded = os.path.expanduser(raw_entry)
        candidate = Path(expanded)
        if not candidate.is_absolute():
            candidate = ws_resolved / candidate
        abs_path = Path(os.path.abspath(candidate))
        if abs_path.is_symlink() or abs_path.is_junction():
            raise EscalationError(
                f"writable_roots 不能是符号链接或目录联接：{raw_entry}，工具没有执行。"
            )
        if not abs_path.exists():
            raise EscalationError(f"writable_roots 目录不存在：{raw_entry}，工具没有执行。")
        if not abs_path.is_dir():
            raise EscalationError(f"writable_roots 不是目录：{raw_entry}，工具没有执行。")
        resolved = abs_path.resolve()
        if resolved == resolved.parent:
            raise EscalationError(f"writable_roots 禁止授权根目录：{raw_entry}，工具没有执行。")
        if resolved == home_resolved:
            raise EscalationError(
                f"writable_roots 禁止授权用户主目录本身：{raw_entry}，工具没有执行。"
            )
        if _is_blocked_grant_dir(resolved):
            raise EscalationError(
                f"writable_roots 禁止授权系统关键目录：{raw_entry}，工具没有执行。"
            )
        if ws_resolved == resolved or ws_resolved.is_relative_to(resolved):
            raise EscalationError(
                f"writable_roots 不能是工作区根或其祖先目录：{raw_entry}，工具没有执行。"
            )
        if any(resolved.is_relative_to(w) for w in existing_writable):
            continue  # 已在当前可写范围内，跳过冗余申请
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
            display_roots.append(str(resolved))

    if not roots:
        return None
    return WriteGrantRequest(
        roots=tuple(roots),
        display_roots=tuple(display_roots),
        justification=justification,
        uses_tmp=uses_tmp,
    )


def _project_note(
    root: Path,
    depth: int,
    registry: ToolRegistry | None = None,
    cleaning: InstructionCleaning | None = None,
    *,
    previous: str | None = None,
) -> str | None:
    """项目指令；顶层代理在项目缺 AGENTS.md 时追加“先写 AGENTS.md”的要求（子代理不管）。

    远程工作区时两者都由远端宿主采集（读的是远端的 AGENTS.md，暂不清洗）。
    cleaning 不为 None 时，超过阈值且已有清洗缓存的文件以清洗版注入。
    """
    remote = registry.remote if registry is not None else None
    if remote is not None:
        try:
            notes = remote.context_notes(environment=False)
        except Exception as exc:  # 远端暂时不可用：本轮不带项目指令，不让回合失败
            _log.info("远端项目指令采集失败：%s", exc)
            return None
        note = notes.get("project_note")
        bootstrap = notes.get("bootstrap_note") if depth == 0 else None
    else:
        note = project_instructions_note(root, replacements=cached_replacements(root, cleaning))
        bootstrap = agents_md_bootstrap_note(root) if depth == 0 else None
        # 删除最后一份本地指令时，不因仍有全局指令或处于 Git 仓库就要求重新建档。
        if previous is not None and bootstrap and not previous.endswith(bootstrap):
            bootstrap = None
    if note and bootstrap:
        return note + bootstrap
    return note or bootstrap


def _environment_for(registry: ToolRegistry, session: Session) -> str:
    """环境信息：本地工作区现场采集；远程工作区取远端宿主采集的（会话内缓存）。"""
    if registry.remote is not None:
        try:
            return registry.remote.environment_note()
        except Exception as exc:
            _log.info("远端环境信息采集失败：%s", exc)
            return (
                f"\n\n# Environment\n- Remote workspace via SSH: {registry.remote.target.display()}"
            )
    now = None
    with contextlib.suppress(ValueError):
        now = datetime.fromisoformat(session.created_at)
    return environment_note(registry.root, now=now)


_UNSET: Any = object()


def _workspace_key(registry: ToolRegistry) -> str:
    """区分工作区快照的键：远端用 target.display()，本机用工作区根路径。"""
    return registry.remote.target.display() if registry.remote else str(registry.root)


def _sandbox_backend_for(session: Session, registry: ToolRegistry) -> Any:
    """仅在非 danger-full-access 模式下查询沙箱后端描述信息。"""
    if (
        registry.provider is not None
        and session.permission.sandbox is not SandboxMode.DANGER_FULL_ACCESS
    ):
        return registry.provider.describe()
    return None


def _available_tools_for(session: Session, registry: ToolRegistry) -> set[str] | None:
    """计算 # Available tools 段落的工具集合（主会话有 run_command 时返回 None）。"""
    if session.depth or registry.get("run_command") is None:
        return (
            {t.name for t in discovery_registry(registry).list_tools()}
            | {"todo_write", SLEEP_TOOL_NAME}
            | ({SCHEDULE_TOOL_NAME} if session.depth == 0 else set())
        )
    return None


def _session_environment(registry: ToolRegistry, session: Session, *, persist: bool) -> str:
    """预览只读，正式回合首次采集后跨 Agent 和进程复用同一工作区的快照。"""
    workspace = _workspace_key(registry)
    snapshot = session.environment_snapshot
    if snapshot is not None and snapshot[0] == workspace:
        return snapshot[1]
    note = _environment_for(registry, session)
    if persist:
        session.environment_snapshot = (workspace, note)
        session.record_telemetry("session/environment", {"workspace": workspace, "note": note})
    return note


def _session_instructions(
    registry: ToolRegistry,
    session: Session,
    cleaning: InstructionCleaning | None,
    *,
    persist: bool,
) -> str | None:
    """项目指令快照：用空串显式区分“已冻结为空（无文件）”与 None（未冻结）。"""
    workspace = _workspace_key(registry)
    snapshot = session.instructions_snapshot
    if snapshot is not None and snapshot[0] == workspace:
        return snapshot[1] or None
    note = _project_note(registry.root, session.depth, registry, cleaning)
    if persist:
        frozen = note or ""
        session.instructions_snapshot = (workspace, frozen)
        session.notified_instructions_text = frozen
        session.notified_instructions_hash = hashlib.sha256(frozen.encode()).hexdigest()
        session.record_telemetry(
            "session/instructions",
            {"workspace": workspace, "note": frozen, "sha256": session.notified_instructions_hash},
        )
    return note


def _session_persona(session: Session, *, persist: bool) -> str | None:
    """人设快照（SOUL.md / USER.md）：用空串显式区分“已冻结为空”与 None（未冻结）。"""
    snapshot = session.persona_snapshot
    if snapshot is not None:
        return snapshot or None
    note = persona_prompt_note()
    if persist:
        frozen = note or ""
        session.persona_snapshot = frozen
        session.notified_persona_text = frozen
        session.notified_persona_hash = hashlib.sha256(frozen.encode()).hexdigest()
        session.record_telemetry(
            "session/persona", {"note": frozen, "sha256": session.notified_persona_hash}
        )
    return note


def _session_permission_prompt(
    registry: ToolRegistry,
    session: Session,
    *,
    shell: bool,
    persist: bool,
) -> str:
    """# Permissions 正文快照：首轮冻结，后续权限切换改为末尾追加增量通知。"""
    snapshot = session.permission_prompt_snapshot
    if snapshot is not None:
        return snapshot
    note = permission_prompt_text(
        session.permission,
        _sandbox_backend_for(session, registry),
        shell=shell,
    )
    if persist:
        key = session.permission.notice_key()
        session.permission_prompt_snapshot = note
        session.notified_permission = key
        # 原子写入冻结基线与已通报权限，避免两条事件之间崩溃产生伪权限变更通知
        session.record_telemetry(
            "session/permission_snapshot",
            {
                "sandbox": key[0],
                "approval": key[1],
                "note": note,
                "strict": session.permission.strict_isolation,
                "network": session.permission.network_mode,
            },
        )
    return note


def _extract_partial_branch_result(child: Session, handle: BranchHandle) -> str:
    """子代理超时或取消时，零 LLM 成本提取已读/已改文件与最后阶段性结论，防止成果归零。"""
    read_files: list[str] = []
    edited_files: list[str] = []
    last_assistant_text = ""
    for msg in getattr(child, "messages", ()) or ():
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, str) and content.strip():
            last_assistant_text = content.strip()
        for call in msg.get("tool_calls") or ():
            if not isinstance(call, dict):
                continue
            fn = call.get("function") or {}
            name = fn.get("name")
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    args = json.loads(raw_args)
                except ValueError:
                    continue
            elif isinstance(raw_args, dict):
                args = raw_args
            else:
                continue
            path = args.get("path")
            if not isinstance(path, str) or not path:
                continue
            if name in ("read_file", "read_symbol", "outline") and path not in read_files:
                read_files.append(path)
            elif name in ("edit_file", "multi_edit", "write_file") and path not in edited_files:
                edited_files.append(path)

    parts: list[str] = []
    if edited_files:
        parts.append("已修改文件：" + ", ".join(edited_files[:12]))
    if read_files:
        parts.append("已读取文件：" + ", ".join(read_files[:15]))
    if last_assistant_text:
        parts.append("最后阶段性输出：\n" + last_assistant_text[-1200:])
    if not parts:
        return ""
    return (
        f"[部分结果保留 · 分支 @{handle.snapshot.branch_id} 未完整收尾，已提取阶段产出]\n"
        + "\n".join(parts)
    )


def compose_system_prompt(
    session: Session,
    registry: ToolRegistry,
    *,
    extension_notes: Sequence[str] = (),
    can_delegate: bool = False,
    expert_note: str | None = None,
    environment: str | None = _UNSET,
    instructions: str | None = _UNSET,
    persona: str | None = _UNSET,
    permission_note: str | None = _UNSET,
    instruction_cleaning: InstructionCleaning | None = None,
) -> str:
    """按会话当前状态拼出系统提示词。Agent 每轮用它，TUI / ``/prompt`` 预览也用它，保证一致。

    各项快照参数未传（_UNSET）时优先复用会话冻结快照，未冻结或跨工作区时只读采集。
    instruction_cleaning 只查清洗缓存，不调模型（生成由 Agent 在回合开始时完成）。
    """
    available_tools = _available_tools_for(session, registry)
    shell = available_tools is None or "run_command" in available_tools
    sandbox_backend = _sandbox_backend_for(session, registry)
    goal = session.goal
    goal_note = (
        goal_prompt_note(goal, session.usage.total_tokens)
        if goal is not None and goal.status is GoalStatus.ACTIVE
        else None
    )
    subagent_note = TRUNK_NOTE + (expert_note or "") if can_delegate else None
    project_note = (
        _session_instructions(registry, session, instruction_cleaning, persist=False)
        if instructions is _UNSET
        else instructions
    )
    resolved_persona = _session_persona(session, persist=False) if persona is _UNSET else persona
    resolved_environment = (
        _session_environment(registry, session, persist=False)
        if environment is _UNSET
        else environment
    )
    resolved_permission = (
        _session_permission_prompt(registry, session, shell=shell, persist=False)
        if permission_note is _UNSET
        else permission_note
    )
    return build_system_prompt(
        session.permission,
        agent_name=session.agent_name,
        user_name=session.user_name,
        sandbox_backend=sandbox_backend,
        goal_note=goal_note,
        subagent_note=subagent_note,
        available_tools=available_tools,
        extension_notes=extension_notes,
        persona_note=resolved_persona,
        project_note=project_note,
        environment_note=resolved_environment,
        permission_note=resolved_permission,
    )


def assistant_message(turn: AssistantTurn) -> ChatCompletionMessageParam:
    """把模型这一轮的回复转成要追加回 messages 的 assistant 消息。"""
    if turn.tool_calls:
        # 带工具调用的 assistant 消息：把每个调用按 OpenAI 要求的格式放进去
        return {
            "role": "assistant",
            "content": turn.content or None,  # 没有文本时按规范填 None
            "tool_calls": [
                {
                    "id": call.id,  # 工具调用的唯一 id，工具结果要用它对应回来
                    "type": "function",  # 目前只有函数调用这一种类型
                    "function": {
                        "name": call.name,  # 工具名
                        "arguments": call.arguments,  # 原始 JSON 字符串
                    },
                }
                for call in turn.tool_calls
            ],
        }
    # 普通文本回复
    return {"role": "assistant", "content": turn.content}


class Agent:
    """多轮工具调用循环。

    每一轮：
    1. 把当前 messages 发给模型，流式接收文本和工具调用请求；
    2. 把 assistant 回复追加进会话历史；
    3. 如果没有工具调用，说明模型给出了最终回答，循环结束；
    4. 否则逐个执行工具，把结果作为 tool 消息追加进历史，进入下一轮。
    """

    @classmethod
    def from_runtime(
        cls,
        *,
        deps: AgentDependencies,
        options: AgentOptions | None = None,
        callbacks: AgentCallbacks | None = None,
        branch_context: BranchContext | None = None,
    ) -> Agent:
        """0038 A1 canonical 工厂：直接走强类型内部初始化，不再经由 88 参 kwargs 转发。"""
        from xsgent.agent.runtime_config import AgentCallbacks, AgentOptions, BranchContext

        inst = cls.__new__(cls)
        inst._init_from_runtime(
            deps=deps,
            options=options if options is not None else AgentOptions(),
            callbacks=callbacks if callbacks is not None else AgentCallbacks(),
            branch_context=branch_context if branch_context is not None else BranchContext(),
        )
        return inst

    def _init_from_runtime(
        self,
        *,
        deps: AgentDependencies,
        options: AgentOptions,
        callbacks: AgentCallbacks,
        branch_context: BranchContext,
    ) -> None:
        """Agent 唯一权威内部初始化体：直接消费强类型值对象。"""
        limits = options.limits
        ctx = options.context
        br = options.branch
        cb = callbacks
        bc = branch_context

        llm = deps.llm
        registry = deps.registry
        approval_service = deps.approval_service

        if limits.goal_max_rounds <= 0:
            raise ValueError("goal_max_rounds 必须大于 0")
        if limits.max_parallel_tools < 1:
            raise ValueError("max_parallel_tools 必须是正整数")
        if limits.structured_max_attempts < 1:
            raise ValueError("structured_max_attempts 必须是正整数")

        self._llm = llm
        self._registry = registry
        self._approval = approval_service
        self._auto_review = deps.auto_review
        self._ask = deps.ask_service
        self._asks_in_turn = 0  # 本回合已发起的提问次数（上限 MAX_ASKS_PER_TURN）
        self._max_turns = limits.max_turns
        self._max_budget_usd = limits.max_budget_usd
        self._model_price = limits.model_price
        self._turns_used = 0
        self._turn_cost_usd = 0.0
        from xsgent.agent.branch.shared_reads import SharedReadRegistry

        self._shared_reads = SharedReadRegistry()
        self._subagent_max_turns = br.branch_max_turns
        self._max_context_tokens = ctx.max_context_tokens
        self._compact_keep_tokens = ctx.compact_keep_tokens
        self._auto_compact = ctx.auto_compact
        self._compact_llm = deps.compact_llm if deps.compact_llm is not None else llm
        self._context_budget_for = deps.context_budget_for
        self._judge_llm = deps.judge_llm if deps.judge_llm is not None else llm
        self._instruction_cleaning = deps.instruction_cleaning
        self._cleaning_llm = deps.cleaning_llm if deps.cleaning_llm is not None else llm
        self._web_digest_llm = deps.web_digest_llm if deps.web_digest_llm is not None else llm
        self._web_digest_model = deps.web_digest_model
        self._supports_vision = ctx.supports_vision
        self._goal_max_rounds = limits.goal_max_rounds

        self._max_branch_depth = br.max_branch_depth
        self._max_active_branches = br.max_active_branches
        self._max_idle_branches = br.max_idle_branches
        self._branch_timeout_seconds = float(
            br.branch_timeout_seconds
            if br.branch_timeout_seconds is not None
            else DEFAULT_SUBAGENT_TIMEOUT_SECONDS
        )
        self._subagent_model = br.branch_model
        self._subagent_reasoning_effort = br.branch_reasoning_effort
        self._subagent_inherit_mcp = br.branch_inherit_mcp
        self._branch_default_context: ContextMode = br.branch_default_context
        self._branch_router_enabled = br.branch_router_enabled
        self._branch_router_model = br.branch_router_model
        self._branch_router_effort = br.branch_router_effort
        self._branch_max_active_routers = br.branch_max_active_routers
        self._branch_router_debounce_ms = br.branch_router_debounce_ms
        self._branch_prune_policy: PrunePolicy = br.branch_prune_policy
        self._branch_verifier_timeout_seconds = float(br.branch_verifier_timeout_seconds)
        self._branch_verifier_max_turns = br.branch_verifier_max_turns
        effective_token_limit = (
            br.branch_verifier_token_limit
            if br.branch_verifier_token_limit is not None
            else DEFAULT_BRANCH_VERIFIER_TOKEN_LIMIT
        )
        self._branch_verifier_token_limit: int | None = (
            effective_token_limit if effective_token_limit > 0 else None
        )
        self._branch_require_review_items = br.branch_require_review_items
        self._policy = options.policy if options.policy is not None else RuntimePolicy()
        self._registry.context = replace(
            self._registry.context,
            read_budget_mode=self._policy.mode("read_budget_mode"),
        )
        self._worktree_post_apply_cmd = options.worktree_post_apply_cmd
        self._branch_engine: BranchEngine | None = bc.branch_engine
        self._owns_branch_engine = bc.branch_engine is None
        self._branch_id = bc.branch_id
        self._context_soft_limit = ctx.context_soft_limit
        self._branch_role_kind: RoleKind = bc.branch_role_kind
        self._last_system_prompt = ""
        self._worktree_store = WorktreeStore(registry.root)
        self._ipc_server: Any = None
        self._agent_label = options.agent_label
        self._model = options.model
        self._reasoning_effort = options.reasoning_effort
        self._effort_resolver = deps.effort_resolver
        self._live_effort_getter = deps.live_effort_getter
        self._on_effort_changed = cb.on_effort_changed
        self._max_parallel_tools = limits.max_parallel_tools
        self._defer_builtin_tools = options.defer_builtin_tools
        self._defer_tool_groups = tuple(options.defer_tool_groups)
        self._permission_rules = tuple(options.permission_rules)
        self._security = SecurityGate(
            approval_service=approval_service,
            permission_rules=self._permission_rules,
            workspace_root=registry.root,
            additional_writable_roots=registry.additional_roots,
            readonly_roots=registry.readonly_roots,
        )
        self._output_schema = (
            dict(limits.output_schema) if limits.output_schema is not None else None
        )
        self._structured_max_attempts = limits.structured_max_attempts
        self._extra_prompt_notes = tuple(ctx.extra_prompt_notes)
        self._mcp_prompt_notes: dict[str, str] = (
            dict(ctx.mcp_prompt_notes) if ctx.mcp_prompt_notes else {}
        )
        self._take_interjections = cb.take_interjections
        self._buffered_interjections: list[str | InboxEnvelope] = []
        self._hard_steer_event = bc.hard_steer_event
        self._web_async: Any | None = None
        self._web_env_seq = 0
        self._active_request_id = ""
        self._on_envelope_injected = cb.on_envelope_injected
        self._on_step_action = cb.on_step_action
        self._checkpoints = options.checkpoints
        self._features = deps.features if deps.features is not None else AgentFeatures()
        # 模块化内核组件（遵循 docs/architecture/kernel-contract.md）：
        self._workspace = WorkspaceState(
            root=registry.root, remote=registry.remote, tracker=registry.files
        )
        self._tool_runtime = ToolRuntime(workspace=self._workspace, security=self._security)
        self._context_pipeline = ContextPipeline(rolling_keep_recent_tools=6)
        self._budget = BudgetController()
        if deps.model_pool is not None:
            self._model_pool: ModelPool | None = deps.model_pool
            self._owns_model_pool = False
        elif deps.llm_effort_factory is not None or deps.llm_factory is not None:
            self._model_pool = ModelPool(
                deps.llm_factory,
                default_model=options.model,
                default_llm=llm,
                default_effort=options.reasoning_effort,
                effort_factory=deps.llm_effort_factory,
            )
            self._owns_model_pool = True
        else:
            self._model_pool = None
            self._owns_model_pool = False

        on_status = cb.on_status if cb.on_status is not None else _ignore_status
        self._on_text: OnText = cb.on_text if cb.on_text is not None else _ignore_text
        self._on_reasoning: OnReasoning = (
            cb.on_reasoning if cb.on_reasoning is not None else _ignore_reasoning
        )
        self._on_tool_call: OnToolCall = (
            cb.on_tool_call if cb.on_tool_call is not None else _ignore_tool_call
        )
        self._on_tool_result: OnToolResult = (
            cb.on_tool_result if cb.on_tool_result is not None else _ignore_tool_result
        )
        self._on_usage: OnUsage = cb.on_usage if cb.on_usage is not None else _ignore_usage
        self._on_notice: OnNotice = cb.on_notice if cb.on_notice is not None else _ignore_notice
        self._on_status: OnStatus = on_status
        self._last_status: tuple[StatusPhase, str] | None = None
        self._last_call_timings: dict[str, int | None] = {}
        self._last_finish_reason: str | None = None
        self._last_activity: tuple[StatusActivity, str] | None = None
        # 未显式传活动/每步回调时，自动探测绑定在 on_status 上的渲染器宿主对象
        # （如 TerminalRenderer：实现 activity/step_start/step_update/step_usage）
        renderer_host = getattr(on_status, "__self__", None)
        bound_activity = _bind_activity(renderer_host) if renderer_host is not None else None
        bound_start = _bind_step_start(renderer_host) if renderer_host is not None else None
        bound_update = _bind_step_update(renderer_host) if renderer_host is not None else None
        bound_usage = _bind_step_usage(renderer_host) if renderer_host is not None else None
        self._on_activity: OnActivity = (
            cb.on_activity if cb.on_activity is not None else (bound_activity or _ignore_activity)
        )
        self._on_step_start: OnStepStart = (
            cb.on_step_start
            if cb.on_step_start is not None
            else (bound_start or _ignore_step_start)
        )
        self._on_step_update: OnStepUpdate = (
            cb.on_step_update
            if cb.on_step_update is not None
            else (bound_update or _ignore_step_update)
        )
        self._on_step_usage: OnStepUsage = (
            cb.on_step_usage
            if cb.on_step_usage is not None
            else (bound_usage or _ignore_step_usage)
        )
        self._on_schedules_changed = cb.on_schedules_changed
        self._visible_registry = registry
        # 设计 0010 遥测状态（仅内存，单回合结束后落盘 turn/completed）
        self._turn_seq = 0
        self._active_turn: TurnAccumulator | None = None
        self._current_step = 0
        self._turn_start_step = 0
        self._spawn_batches: dict[str, str] = {}
        self._last_context_sig: tuple[str, str] | None = None
        self._turn_context_sig: tuple[str, str] | None = None
        self._last_turn_summary: dict[str, Any] | None = None
        self._last_goal_masked_failure: str | None = None
        # 工具 Schema 序列化与哈希缓存（按 tools 集合版本复用）
        self._tools_cache_key: tuple[Any, ...] | None = None
        self._worktrees_exposed: bool = False
        self._cached_tools_list: list[ChatCompletionToolParam] | None = None
        self._cached_tools_json: str = ""
        self._cached_tools_hash: str = ""
        self._cached_tools_tokens: int = 0
        # 设计 0013 遥测状态（仅内存）
        self._last_llm_done_mono: dict[str, float] = {}
        self._pending_discovery: dict[str, dict[str, Any]] = {}
        self._turn_did_edit = False
        # 设计 0030：分支 run 追踪与取消归因（仅内存）
        self._cancel_trace: RunTrace | None = None
        self._branch_run_id: str | None = None
        self._cancel_reason: str | None = None
        self._cancel_source: str | None = None
        self._remaining_budget_provider: Callable[[], float | None] | None = None
        self._file_hints = FileHintProjector()
        self._turn_edited_paths: list[str] = []
        self._last_edit_at: float | None = None
        self._last_verify_at: float | None = None

    def __init__(
        self,
        *,
        llm: LLM,  # 模型客户端（测试时可换成假对象）
        registry: ToolRegistry,  # 工具注册表
        approval_service: ApprovalService,  # 审批服务（按会话策略分发）
        auto_review: AutoReviewRuntime | None = None,  # 实验性 auto 预设的 LLM 评审器运行时
        ask_service: AskService | None = None,  # 交互式提问服务（None 视为不支持）
        max_turns: int = DEFAULT_MAX_TURNS,  # 单个回合最多调用模型多少次，防止无限循环
        max_budget_usd: float | None = None,  # 本次运行累计已知 USD 费用熔断而非账单硬上限
        model_price: Any | None = None,  # 当前模型价格表，用于累计本回合费用
        subagent_max_turns: int | None = None,  # 一次性子代理单回合上限（None 继承 max_turns）
        max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,  # 上下文预算（估算/真实 Token）
        compact_keep_tokens: int | None = None,  # 压缩后保留原文量；None 按上下文预算比例计算
        auto_compact: bool = True,  # 接近预算时是否自动压缩历史
        compact_llm: LLM | None = None,  # 上下文压缩用的模型客户端（默认同主循环）
        context_budget_for: Callable[[str | None], int] | None = None,  # 按模型名查上下文预算
        judge_llm: LLM | None = None,  # /goal 评估器用的模型客户端（默认同主循环）
        goal_max_rounds: int = DEFAULT_GOAL_MAX_ROUNDS,  # 单个目标最多自动推进轮数
        max_branch_depth: int | None = None,  # 统一分支引擎最大嵌套深度
        max_active_branches: int | None = None,  # 同时活跃分支槽位上限
        max_idle_branches: int = DEFAULT_MAX_IDLE_BRANCHES,  # 零 token idle 分支 LRU 上限
        branch_max_turns: int | None = None,  # 单分支单轮上限
        branch_timeout_seconds: float | None = None,  # 单分支超时上限（秒）
        branch_model: str | None = None,  # 分支默认模型
        branch_reasoning_effort: str | None = None,  # 分支默认思考强度
        branch_default_context: ContextMode = DEFAULT_BRANCH_DEFAULT_CONTEXT,  # type: ignore[assignment]
        branch_inherit_mcp: bool | None = None,  # 分支默认是否继承外部 MCP
        branch_router_enabled: bool = DEFAULT_BRANCH_ROUTER_ENABLED,
        branch_router_model: str | None = None,
        branch_router_effort: str | None = DEFAULT_ROUTER_EFFORT,
        branch_max_active_routers: int = DEFAULT_MAX_ACTIVE_ROUTERS,
        branch_router_debounce_ms: int = DEFAULT_ROUTER_DEBOUNCE_MS,
        branch_prune_policy: PrunePolicy = DEFAULT_BRANCH_PRUNE_POLICY,  # type: ignore[assignment]
        branch_verifier_timeout_seconds: float | None = None,  # verifier 单轮超时上限（秒）
        branch_verifier_max_turns: int | None = None,  # verifier 单轮最大步数
        branch_verifier_token_limit: int | None = None,  # verifier 单轮 token 上限（0/None 关闭）
        branch_require_review_items: bool = DEFAULT_BRANCH_REQUIRE_REVIEW_ITEMS,  # 是否强制逐条举证
        policy: RuntimePolicy | None = None,  # 设计 0030：回合不可变策略快照
        worktree_post_apply_cmd: str | None = None,  # worktree_apply 后的组合验证命令
        branch_engine: BranchEngine | None = None,  # 树内共享的统一分支引擎
        branch_id: str = "trunk",  # 当前执行者在分支树中的 ID
        context_soft_limit: int | None = None,  # 仅用于提前压缩，不改变硬窗口
        branch_role_kind: RoleKind = "trunk",  # 工具可见性角色
        max_subagent_depth: int | None = None,  # 兼容旧参数名 -> max_branch_depth
        max_active_subagents: int | None = None,  # 兼容旧参数名 -> max_active_branches
        subagent_timeout_seconds: float | None = None,  # 兼容旧参数名 -> branch_timeout_seconds
        subagent_model: str | None = None,  # 兼容旧参数名 -> branch_model
        subagent_reasoning_effort: str | None = None,  # 兼容旧参数名 -> branch_reasoning_effort
        subagent_inherit_mcp: bool | None = None,  # 兼容旧参数名 -> branch_inherit_mcp
        max_parallel_tools: int = DEFAULT_MAX_PARALLEL_TOOLS,  # 并发只读工具上限（信号量）
        defer_builtin_tools: bool = False,  # 按需延迟暴露低频内置工具与空闲控制面工具
        defer_tool_groups: tuple[str, ...] = (),  # 设计 0030：按组试验延迟暴露
        permission_rules: Sequence[PermissionRuleConfig] = (),  # 统一有序权限规则表
        output_schema: dict[str, Any] | None = None,  # 最终回答的 JSON Schema（可选）
        structured_max_attempts: int = DEFAULT_STRUCTURED_MAX_ATTEMPTS,  # 结构化输出最多尝试次数
        agent_label: str = "main",  # 审批等事件里的执行者来源标签
        model: str | None = None,  # 当前执行者使用的模型名（用于子代理继承/切换）
        reasoning_effort: str | None = None,  # 当前执行者生效的思考强度（子代理可继承/覆盖）
        llm_factory: Callable[[str], LLM] | None = None,  # 按模型名创建客户端的工厂（向后兼容）
        llm_effort_factory: Callable[[str, str | None], LLM] | None = None,  # 按 (模型, 强度) 创建
        effort_resolver: Callable[[str | None, str | None], tuple[str | None, str | None]]
        | None = None,  # 按模型目录校验思考强度并在不支持时回退
        live_effort_getter: Callable[[Session], tuple[str | None, str | None]] | None = None,
        on_effort_changed: Callable[[str | None], None] | None = None,
        model_pool: ModelPool | None = None,  # 树内共享的模型客户端池（子代理继承）
        extra_prompt_notes: Sequence[str] = (),  # 扩展（插件/skill）追加的系统提示词片段
        mcp_prompt_notes: Mapping[str, str] | None = None,  # MCP 服务器说明（按服务器名索引）
        take_interjections: Callable[[], Sequence[str | InboxEnvelope]] | None = None,
        hard_steer_event: asyncio.Event | None = None,  # 硬转向取消信号（设计 0017 §4.1）
        on_envelope_injected: Callable[[InboxEnvelope, int], None] | None = None,
        on_step_action: Callable[[int, str, str, str], None] | None = None,
        checkpoints: bool = False,  # 每个用户回合开始前给工作区打 git 检查点（H9）
        features: AgentFeatures | None = None,  # 专家、skill、钩子（扩展层装配，子代理继承）
        instruction_cleaning: InstructionCleaning | None = None,  # 过长项目指令清洗（None 关闭）
        cleaning_llm: LLM | None = None,  # 清洗用的模型客户端（默认同主循环）
        web_digest_llm: LLM | None = None,  # web_digest 裁剪用模型客户端（默认同主循环）
        web_digest_model: str | None = None,  # web_digest 裁剪用模型名（用于记账）
        supports_vision: bool | None = None,  # 模型是否支持识图（False 时降级图片块，None 透传）
        on_text: OnText = _ignore_text,  # 流式文本回调
        on_reasoning: OnReasoning = _ignore_reasoning,  # 推理模型思考过程回调
        on_tool_call: OnToolCall = _ignore_tool_call,  # 工具调用展示回调
        on_tool_result: OnToolResult = _ignore_tool_result,  # 工具结果展示回调
        on_usage: OnUsage = _ignore_usage,  # Token 用量回调
        on_notice: OnNotice = _ignore_notice,  # 提示信息回调
        on_status: OnStatus = _ignore_status,  # 阶段/工具状态回调
        on_activity: OnActivity | None = None,  # 细分活动回调（工具/阶段切换）
        on_step_start: OnStepStart | None = None,  # 模型请求前：估算上行 token 与是否估算
        on_step_update: OnStepUpdate | None = None,  # 流式期间：估算下行 token 与是否估算
        on_step_usage: OnStepUsage | None = None,  # 模型调用结束：真实用量与本步耗时
        on_schedules_changed: Callable[[], None] | None = None,  # schedule 工具变更后即时通知
    ) -> None:
        """旧关键字构造兼容层：单向归一化为强类型对象后委托给 ``_init_from_runtime``。"""
        from xsgent.agent.runtime_config import (
            AgentCallbacks,
            AgentDependencies,
            AgentOptions,
            BranchContext,
            BranchOptions,
            ContextOptions,
            TurnLimits,
        )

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
        self._init_from_runtime(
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
                    mcp_prompt_notes=mcp_prompt_notes if mcp_prompt_notes is not None else {},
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

    def _record_llm_attempts(
        self,
        session: Session | None,
        *,
        step: int,
        purpose: str,
        model: str | None,
        provider: str | None,
        protocol: str | None,
    ) -> None:
        """设计 0030 P0-4：把 LLM 每次尝试的计时与流可见性写入 llm/attempt（不记成本）。"""
        if session is None:
            return
        attempts = getattr(self._llm, "last_attempts", None)
        if not isinstance(attempts, list):
            return
        for row in attempts:
            if not isinstance(row, dict):
                continue
            payload = dict(row)
            payload.update(
                {
                    "step": step,
                    "purpose": purpose,
                    "model": model,
                    "provider": provider,
                    "protocol": protocol,
                }
            )
            session.record_telemetry("llm/attempt", payload)

    def mark_cancel(self, reason: str, source: str) -> tuple[str, str]:
        """登记取消原因（取消发起方在发出 cancel 前调用；同 run 首个控制事件胜出）。"""
        if self._cancel_trace is not None:
            return self._cancel_trace.claim_terminal(reason, source)
        if self._cancel_reason is None:
            self._cancel_reason = normalize_cancel_reason(reason)
            self._cancel_source = normalize_cancel_source(source)
        return self._cancel_reason, self._cancel_source or "unknown"

    def _resolve_cancel_fields(self, session: Session) -> tuple[str, str, str | None]:
        """解析回合取消的 (reason, source, run_id)，显式字段优先，缺省不猜测。"""
        intent = session.consume_cancel_intent()
        if self._cancel_trace is not None:
            if self._cancel_trace.terminal is None:
                if intent is not None:
                    self._cancel_trace.claim_terminal(*intent)
                elif self._cancel_reason is not None:
                    self._cancel_trace.claim_terminal(
                        self._cancel_reason, self._cancel_source or "unknown"
                    )
                else:
                    self._cancel_trace.claim_terminal("unknown", "unknown")
            reason, source = self._cancel_trace.terminal or ("unknown", "unknown")
            return (
                normalize_cancel_reason(reason),
                normalize_cancel_source(source),
                self._branch_run_id or self._cancel_trace.run_id,
            )
        reason, source = self._cancel_reason, self._cancel_source
        if reason is None and intent is not None:
            reason, source = intent
        if reason is None:
            reason, source = "unknown", "unknown"
        return (
            normalize_cancel_reason(reason),
            normalize_cancel_source(source),
            self._branch_run_id,
        )

    def _apply_llm_effort(self, new_effort: str | None) -> bool:
        """将思考档位应用到当前客户端；返回是否发生变化（旧式客户端兼容路径）。"""
        if new_effort == self._reasoning_effort:
            return False
        self._reasoning_effort = new_effort
        setter = getattr(self._llm, "set_reasoning_effort", None)
        if callable(setter):
            setter(new_effort)
            if self._model_pool is not None:
                self._model_pool.update_default_effort(new_effort)
        elif self._model_pool is not None:
            self._llm = self._model_pool.client_for(self._model, reasoning_effort=new_effort)
        if self._active_turn is not None:
            self._active_turn.reasoning_effort = new_effort
        if self._on_effort_changed is not None:
            self._on_effort_changed(new_effort)
        return True

    def _sync_live_effort(self, session: Session | None) -> None:
        """每次发起模型请求前同步会话最新思考强度，支持回合中即时切换并在下一次调用生效。"""
        if session is None or session.depth > 0 or self._live_effort_getter is None:
            return
        new_effort, notice = self._live_effort_getter(session)
        if self._apply_llm_effort(new_effort) and notice:
            self._on_notice(notice)

    def _maybe_record_effort_policy(
        self, session: Session | None, step: int
    ) -> tuple[str | None, bool]:
        """双向自适应思考强度路由：返回 ``(目标档位, 是否生效)``。"""
        mode = self._policy.mode("effort_policy_mode")
        if mode == "off" or session is None:
            return self._reasoning_effort, False
        phase = (
            "locate"
            if not self._turn_did_edit and step <= 1
            else ("verify" if self._turn_did_edit else "work")
        )
        signals = self._budget.build_step_signals(phase=phase, step=step)
        decision = self._budget.select_effort(self._reasoning_effort, signals)
        chosen = decision.chosen_effort
        enforce = mode == "enforce"
        applied = enforce and chosen != self._reasoning_effort
        session.record_telemetry(
            "harness/effort_policy",
            {
                "mode": mode,
                "phase": phase,
                "base_effort": self._reasoning_effort,
                "chosen_effort": chosen,
                "direction": decision.direction,
                "reason": decision.reason,
                "consecutive_errors": signals.consecutive_errors,
                "applied": applied,
                "forced_reflection": False,
            },
        )
        return chosen, enforce

    def _workspace_version(self) -> str:
        """当前工作树版本（HEAD + 脏摘要），供交付验证门禁校对。"""
        try:
            from xsgent.agent.branch.handoff import collect_worktree_state

            state = collect_worktree_state(self._registry.root)
            if state.get("supported"):
                return f"{state.get('head') or ''}:{state.get('dirty_digest') or ''}"
        except Exception:
            return ""
        return ""

    _CODE_FILE_SUFFIXES = frozenset(
        {
            ".py",
            ".js",
            ".ts",
            ".jsx",
            ".tsx",
            ".c",
            ".cpp",
            ".cc",
            ".h",
            ".hpp",
            ".go",
            ".rs",
            ".java",
        }
    )

    def _should_block_unverified_claim(self, session: Session, text: str) -> bool:
        """claim_gate_mode=enforce 时，判断本回合是否修改了源码却未验证就宣称完成。"""
        if not text or not self._turn_did_edit:
            return False
        code_paths = [
            p for p in self._turn_edited_paths if Path(p).suffix.lower() in self._CODE_FILE_SUFFIXES
        ]
        if not code_paths:
            return False
        turn_id = self._active_turn.turn_id if self._active_turn is not None else ""
        from xsgent.agent.verification.claims import evaluate_claim_check
        from xsgent.agent.verification.gate import evaluate_delivery_gate

        reports = [
            r
            for r in session._verification_reports
            if not r.get("turn_id") or r.get("turn_id") == turn_id
        ]
        ws_version = self._workspace_version()
        payload = evaluate_claim_check(
            text,
            turn_id=turn_id,
            saw_edit=True,
            reports=reports,
            scope_seed=str(self._registry.root),
            changed_paths=code_paths,
            workspace_version=ws_version,
            last_edit_at=self._last_edit_at,
        )
        if payload is None:
            return False
        gate = evaluate_delivery_gate(
            claim_kind=str(payload.get("kind") or ""),
            saw_edit=True,
            reports=reports,
            changed_paths=code_paths,
            workspace_version=ws_version,
            last_edit_at=self._last_edit_at,
            required_checks=(),
            claimed_domains=list(payload.get("domains") or ()),
            full_domains=list(payload.get("full_domains") or ()),
        )
        return gate.get("decision") == "block_success"

    def _record_claim_checked(self, session: Session, text: str, *, turn_id: str) -> None:
        """回合完成后旁路记录完成宣称核对结果（不改变回答与权限）。"""
        if not text:
            return
        from xsgent.agent.verification.claims import evaluate_claim_check
        from xsgent.agent.verification.gate import evaluate_delivery_gate

        reports = [
            r
            for r in session._verification_reports
            if not r.get("turn_id") or r.get("turn_id") == turn_id
        ]
        ws_version = self._workspace_version()
        edited_paths = list(self._turn_edited_paths)
        payload = evaluate_claim_check(
            text,
            turn_id=turn_id,
            saw_edit=bool(self._turn_did_edit),
            reports=reports,
            scope_seed=str(self._registry.root),
            changed_paths=edited_paths,
            workspace_version=ws_version,
            last_edit_at=self._last_edit_at,
        )
        if payload is None:
            return
        gate_mode = self._policy.mode("claim_gate_mode")
        if gate_mode != "off":
            gate = evaluate_delivery_gate(
                claim_kind=str(payload.get("kind") or ""),
                saw_edit=bool(self._turn_did_edit),
                reports=reports,
                changed_paths=edited_paths,
                workspace_version=ws_version,
                last_edit_at=self._last_edit_at,
                required_checks=(),
                claimed_domains=list(payload.get("domains") or ()),
                full_domains=list(payload.get("full_domains") or ()),
            )
            session.record_telemetry(
                "harness/claim_gate",
                {
                    "claim_id": payload.get("claim_id"),
                    "kind": payload.get("kind"),
                    "mode": gate_mode,
                    "enforced": gate_mode == "enforce",
                    **gate,
                },
            )
            if gate_mode == "enforce" and gate.get("decision") == "block_success":
                payload["state"] = "false_positive"
                payload["reason"] = f"gate_{gate.get('state')}"
                payload["gate_decision"] = gate.get("decision")
        session.record_telemetry("harness/claim_checked", payload)

    def _emit_status(self, phase: StatusPhase, detail: str = "") -> None:
        """发状态事件；相邻重复的（阶段, detail）不重复通知。"""
        key = (phase, detail)
        if self._last_status == key:
            return
        self._last_status = key
        # 旧阶段事件会把状态内核的活动清回 IDLE，之后同一活动必须重新通知
        self._last_activity = None
        self._on_status(phase, detail)

    def _emit_activity(self, activity: StatusActivity, detail: str = "") -> None:
        """发细分活动事件；相邻重复的（活动, detail）不重复通知。"""
        key = (activity, detail)
        if self._last_activity == key:
            return
        self._last_activity = key
        self._on_activity(activity, detail)

    def _emit_tool_activity(self, call: ToolCall) -> None:
        """按工具名与参数发出细分活动（阅读/搜索/修改/执行/验证/委派等）。"""
        activity, detail = activity_for_tool(call.name, call.arguments, root=self._registry.root)
        self._emit_activity(activity, detail)

    def _allowed_mcp_servers(
        self,
        spec: ExpertSpec | None,
        requested: Sequence[str] | None = None,
    ) -> set[str] | None:
        """决定子代理/蜂群成员可访问的 MCP 服务器集合；None 表示全部继承，空集表示不传 MCP。"""
        if requested is not None:
            return set(requested)
        if spec is not None and spec.mcp_servers:
            return set(spec.mcp_servers)
        if self._subagent_inherit_mcp:
            return None
        return set()

    def _filter_child_registry(
        self,
        base_registry: ToolRegistry,
        *,
        spec: ExpertSpec | None,
        allowed_mcp: set[str] | None,
    ) -> ToolRegistry:
        """按专家工具范围与 MCP 白名单裁剪子代理的工具注册表。"""
        read_only_only = spec is not None and spec.tools == "read_only"
        inspect_only = spec is not None and spec.tools == "inspect"
        has_mcp_tools = any(tool.source.startswith("mcp:") for tool in base_registry.list_tools())
        if not read_only_only and not inspect_only and (allowed_mcp is None or not has_mcp_tools):
            return base_registry

        def include(tool: Any) -> bool:
            if read_only_only and not tool.read_only:
                return False
            if inspect_only and not tool.read_only and tool.name != "run_command":
                return False
            if allowed_mcp is not None and tool.source.startswith("mcp:"):
                return tool.source.removeprefix("mcp:") in allowed_mcp
            return True

        return base_registry.fork(include=include)

    def _filter_child_notes(
        self, allowed_mcp: set[str] | None, *, spec: ExpertSpec | None = None
    ) -> tuple[list[str], dict[str, str]]:
        """子会话不继承父角色，专家只预加载自己的技能，保留写入边界和插件规则。"""
        notes: list[str] = []
        for note in self._extra_prompt_notes:
            text = note.lstrip()
            if text.startswith("# Role: "):
                continue
            if spec is not None and text.startswith("# Skills\nDomain playbooks"):
                continue
            match = _MCP_NOTE_HEADER.match(text)
            if allowed_mcp is not None and match and match.group(1) not in allowed_mcp:
                continue
            notes.append(note)
        mcp_notes = {
            server: text
            for server, text in self._mcp_prompt_notes.items()
            if allowed_mcp is None or server in allowed_mcp
        }
        return notes, mcp_notes

    def _effective_prompt_notes(self, extra: Sequence[str] = ()) -> tuple[str, ...]:
        """拼合插件说明、MCP 服务器说明与附加片段。"""
        return (*self._extra_prompt_notes, *self._mcp_prompt_notes.values(), *extra)

    def _context_budget_for_model(self, model: str | None) -> int:
        if self._context_budget_for is not None:
            return self._context_budget_for(model)
        return self._max_context_tokens

    def _next_web_envelope_id(self) -> str:
        if self._branch_engine is not None:
            return self._branch_engine.next_envelope_id()
        self._web_env_seq += 1
        return f"webenv-{self._web_env_seq}"

    def _deliver_web_result(self, env: InboxEnvelope) -> None:
        """异步网页结果归属路由：Trunk 回 Trunk，子分支仅回自身信箱（严禁污染 Trunk）。"""
        if self._branch_id == "trunk":
            if self._branch_engine is not None:
                self._branch_engine.enqueue_trunk_envelope(env)
            else:
                self._buffered_interjections.append(env)
            return
        if self._branch_engine is not None:
            from xsgent.agent.branch.models import BranchControlError

            try:
                self._branch_engine.deliver_envelope(self._branch_id, env, caller_branch_id="trunk")
            except BranchControlError:
                self._on_notice(f"子分支 {self._branch_id} 已结束，丢弃异步网页结果 {env.sender}。")
            return
        self._buffered_interjections.append(env)

    def _get_web_async(self) -> Any:
        if self._web_async is None:
            from xsgent.agent.web_async import WebAsyncManager

            self._web_async = WebAsyncManager(
                deliver=self._deliver_web_result,
                next_envelope_id=self._next_web_envelope_id,
                on_notice=self._on_notice,
                owner_branch_id=self._branch_id,
            )
        return self._web_async

    async def aclose(self, *, preserve_branches: bool = False) -> None:
        """关闭本 Agent 拥有的额外模型客户端、异步网页任务、统一分支引擎与会话 IPC。"""
        if self._web_async is not None:
            with contextlib.suppress(Exception):
                await self._web_async.aclose()
        if self._ipc_server is not None:
            server, self._ipc_server = self._ipc_server, None
            with contextlib.suppress(Exception):
                await server.aclose()
        if self._owns_branch_engine and self._branch_engine is not None:
            with contextlib.suppress(Exception):
                await self._branch_engine.aclose(pause=preserve_branches)
        if self._owns_model_pool and self._model_pool is not None:
            await self._model_pool.aclose()

    def _child_model_settings(
        self,
        session: Session,
        spec: ExpertSpec | None,
        *,
        model: str | None = None,
        effort: str | None = None,
    ) -> tuple[str | None, str | None, str | None, str | None]:
        """显式参数 > 专家设置 > 全局子代理默认 > 父会话。"""
        override = model or (spec.model if spec else None) or self._subagent_model or session.model
        effective = override or self._model
        if effort == "auto":
            effort = None
        elif effort is None:
            effort = (
                (spec.reasoning_effort if spec else None)
                or self._subagent_reasoning_effort
                or self._reasoning_effort
            )
        notice = None
        if self._effort_resolver is not None:
            effort, notice = self._effort_resolver(effective, effort)
        return override, effective, effort, notice

    def _make_child_agent(
        self,
        child: Session,
        *,
        label: str,
        llm: LLM,
        model: str | None,
        effort: str | None,
        registry: ToolRegistry,
        notes: Sequence[str],
        mcp_notes: Mapping[str, str],
        max_turns: int,
        on_status: OnStatus,
        on_text: OnText = _ignore_text,
        notice_label: str | None = None,
        branch_role_kind: RoleKind = "branch",
        context_soft_limit: int | None = None,
        take_interjections: Callable[[], Sequence[str | InboxEnvelope]] | None = None,
        hard_steer_event: asyncio.Event | None = None,
        on_envelope_injected: Callable[[InboxEnvelope, int], None] | None = None,
        on_step_action: Callable[[int, str, str, str], None] | None = None,
    ) -> Agent:
        """创建共享权限、模型池、压缩预算与 BranchEngine 的子分支 Agent。"""
        from xsgent.agent.runtime_config import (
            AgentCallbacks,
            AgentDependencies,
            AgentOptions,
            BranchContext,
            BranchOptions,
            ContextOptions,
            TurnLimits,
        )

        same_model = model == self._model and effort == self._reasoning_effort
        return Agent.from_runtime(
            deps=AgentDependencies(
                llm=llm,
                compact_llm=self._compact_llm if same_model else llm,
                context_budget_for=self._context_budget_for,
                judge_llm=self._judge_llm,
                registry=registry,
                approval_service=self._approval.child(child),
                ask_service=self._ask.child(child) if self._ask is not None else None,
                auto_review=self._auto_review,
                effort_resolver=self._effort_resolver,
                model_pool=self._model_pool,
                features=self._features,
                instruction_cleaning=self._instruction_cleaning,
                cleaning_llm=self._cleaning_llm,
            ),
            options=AgentOptions(
                model=model,
                reasoning_effort=effort,
                agent_label=label,
                limits=TurnLimits(
                    max_turns=max_turns,
                    goal_max_rounds=self._goal_max_rounds,
                ),
                context=ContextOptions(
                    max_context_tokens=self._context_budget_for_model(model),
                    compact_keep_tokens=self._compact_keep_tokens,
                    auto_compact=self._auto_compact,
                    context_soft_limit=context_soft_limit,
                    extra_prompt_notes=notes,
                    mcp_prompt_notes=mcp_notes,
                ),
                branch=BranchOptions(
                    max_branch_depth=self._max_branch_depth,
                    max_active_branches=self._max_active_branches,
                    max_idle_branches=self._max_idle_branches,
                    branch_max_turns=self._subagent_max_turns,
                    branch_timeout_seconds=self._branch_timeout_seconds,
                    branch_model=self._subagent_model,
                    branch_reasoning_effort=self._subagent_reasoning_effort,
                    branch_default_context=self._branch_default_context,
                    branch_inherit_mcp=self._subagent_inherit_mcp,
                    branch_router_enabled=self._branch_router_enabled,
                    branch_router_model=self._branch_router_model,
                    branch_router_effort=self._branch_router_effort,
                    branch_max_active_routers=self._branch_max_active_routers,
                    branch_router_debounce_ms=self._branch_router_debounce_ms,
                    branch_prune_policy=self._branch_prune_policy,
                    branch_verifier_timeout_seconds=self._branch_verifier_timeout_seconds,
                    branch_verifier_max_turns=self._branch_verifier_max_turns,
                    branch_verifier_token_limit=self._branch_verifier_token_limit,
                    branch_require_review_items=self._branch_require_review_items,
                ),
                policy=self._policy,
                worktree_post_apply_cmd=self._worktree_post_apply_cmd,
                defer_builtin_tools=self._defer_builtin_tools,
                defer_tool_groups=self._defer_tool_groups,
                permission_rules=self._permission_rules,
            ),
            callbacks=AgentCallbacks(
                take_interjections=take_interjections,
                on_envelope_injected=on_envelope_injected,
                on_step_action=on_step_action,
                on_notice=lambda message: self._on_notice(f"[{notice_label or label}] {message}"),
                on_status=on_status,
                on_text=on_text,
            ),
            branch_context=BranchContext(
                branch_engine=self._branch_engine,
                branch_id=label,
                branch_role_kind=branch_role_kind,
                hard_steer_event=hard_steer_event,
            ),
        )

    def _ensure_branch_engine(self, session: Session) -> BranchEngine:
        """懒加载并绑定当前会话的单一真相源 BranchEngine（可选挂载 SignalRouter）。"""
        if self._branch_engine is not None and (
            not self._owns_branch_engine or self._branch_engine.parent_session_id == session.id
        ):
            if session.branch_engine is None:
                session.branch_engine = self._branch_engine
            if session.swarm is None:
                session.swarm = self._branch_engine
            return self._branch_engine

        snapshot_dir: Path | None = None
        if session.path is not None:
            snapshot_dir = session.path.with_suffix("") / "branches"

        from xsgent.agent.runtime_config import (
            BranchEngineLimits,
            BranchReviewPolicy,
            BranchRuntimeBindings,
        )

        engine = BranchEngine.from_runtime(
            limits=BranchEngineLimits(
                max_active_branches=self._max_active_branches,
                max_branch_depth=self._max_branch_depth,
                max_idle_branches=self._max_idle_branches,
                max_context_tokens=self._max_context_tokens,
            ),
            review_policy=BranchReviewPolicy(
                branch_default_context=self._branch_default_context,
                prune_policy=self._branch_prune_policy,
                require_review_items=self._branch_require_review_items,
            ),
            bindings=BranchRuntimeBindings(
                parent_session_id=session.id,
                trunk_goal="",
                trunk_messages_provider=lambda: session.messages,
                snapshot_dir=snapshot_dir,
                root=self._registry.root,
                worktree_store=self._worktree_store,
                on_event=session.record_telemetry,
                on_notice=self._on_notice,
                parent_turn_provider=lambda: session.active_turn_id,
                budget_resolver=self._branch_budget_ms,
            ),
        )
        restored = engine.restore_state()
        # Trunk 与 BranchEngine 共享同一个硬转向事件，保证 urgency="hard" 零延迟唤醒
        if self._branch_id == "trunk":
            if self._hard_steer_event is None:
                self._hard_steer_event = engine.trunk_hard_steer_event
            else:
                engine.trunk_hard_steer_event = self._hard_steer_event

        engine.set_runner(
            lambda handle, prompt, initial_messages: self._run_branch_turn(
                session, engine, handle, prompt, initial_messages
            )
        )
        if self._branch_router_enabled:
            router_llm_factory = None
            if self._model_pool is not None and (
                self._branch_router_model is not None
                or self._branch_router_effort != self._reasoning_effort
            ):

                def _make_router_llm(model: str | None, effort: str | None) -> LLM:
                    assert self._model_pool is not None
                    return self._model_pool.client_for(model, reasoning_effort=effort)

                router_llm_factory = _make_router_llm

            def _on_router_usage(
                usage: TokenUsage, model_name: str | None, latency_ms: int
            ) -> None:
                session.record_usage(
                    usage,
                    duration_ms=latency_ms,
                    model=model_name or self._model or session.model,
                    purpose="branch_router",
                )
                self._on_usage(usage, session.usage)

            SignalRouter(
                engine=engine,
                llm=self._llm,
                llm_factory=router_llm_factory,
                router_model=self._branch_router_model,
                router_effort=self._branch_router_effort,
                max_active_routers=self._branch_max_active_routers,
                debounce_ms=self._branch_router_debounce_ms,
                max_context_tokens=self._max_context_tokens,
                trunk_system_prompt_provider=lambda: self._last_system_prompt,
                on_usage=_on_router_usage,
            )

        self._branch_engine = engine
        session.branch_engine = engine
        session.swarm = engine
        if restored:
            engine.resume_after_restore()
        return engine

    def _worktree_trace_fields(
        self, worktree_id: str, data: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """设计 0030：worktree/applied 的来源 run、交接、候选/目标提交与验证引用。"""
        origin_run_id: str | None = None
        handoff_id: str | None = None
        engine = self._branch_engine
        if engine is not None:
            for handle in engine.handles.values():
                snap = handle.snapshot
                if worktree_id in (snap.worktree_id, snap.branch_id, snap.child_id):
                    origin_run_id = handle.current_run_id or origin_run_id
                    handoff_id = handle.handoff_id
        payload = data or {}
        record: dict[str, Any] = {}
        if not payload:
            with contextlib.suppress(Exception):
                record = self._worktree_store.status(worktree_id, check_applicable=False)
        composition = payload.get("composition_check")
        verification_ref: str | None = None
        if isinstance(composition, dict):
            raw_ref = composition.get("report_id") or composition.get("checkpoint")
            verification_ref = str(raw_ref) if raw_ref else None
        candidate = payload.get("candidate_commit") or payload.get("head_commit")
        if not candidate:
            candidate = record.get("head_commit")
        target = payload.get("applied_main_head") or payload.get("target_commit")
        return {
            "origin_run_id": origin_run_id,
            "handoff_id": handoff_id,
            "candidate_commit": str(candidate) if candidate else None,
            "target_commit": str(target) if target else None,
            "verification_ref": verification_ref,
        }

    def _branch_budget_ms(self, handle: BranchHandle) -> tuple[int | None, int | None]:
        """计算分支有效预算 B 与硬上限 H（毫秒）；verifier 与显式短上限优先。"""
        snap = handle.snapshot
        spec = handle.spawn_spec
        expert = self._features.experts.get(snap.role) if snap.role else None
        is_verifier = handle.reviewer_of is not None or snap.role == "verifier"
        explicit_requested = (
            spec.timeout_seconds
            if (spec is not None and spec.timeout_seconds is not None)
            else (expert.timeout_seconds if expert is not None else None)
        )
        effective = (
            min(float(explicit_requested), self._branch_timeout_seconds)
            if explicit_requested is not None
            else self._branch_timeout_seconds
        )
        if is_verifier:
            effective = min(effective, self._branch_verifier_timeout_seconds)
        ms = max(1, round(effective * 1000))
        hard = ms
        # 仅普通实现任务在显式启用续期且配置更高绝对上限时放宽 H（至多 +600s）
        if (
            self._policy.mode("branch_budget_mode") == "enforce"
            and not is_verifier
            and explicit_requested is None
            and self._policy.branch_budget_extension_enabled
        ):
            configured_hard = max(0, int(self._policy.branch_budget_hard_cap_seconds)) * 1000
            if configured_hard > ms:
                hard = min(configured_hard, ms + 600_000)
        return ms, hard

    def _resolve_or_create_branch_session(
        self,
        parent_session: Session,
        handle: BranchHandle,
        initial_messages: list[dict[str, Any]],
        *,
        expert: Any,
        is_read_only_role: bool,
        sandbox_cap: SandboxMode | None,
    ) -> Session:
        """复用、恢复或新建分支子会话，并同步模型、推理档位与权限上限。"""
        snap = handle.snapshot
        spec = handle.spawn_spec
        child: Session | None
        restored_child = False
        if isinstance(handle.session_obj, Session):
            child = handle.session_obj
        else:
            child = None
            if parent_session.store is not None:
                try:
                    child = parent_session.store.load(snap.child_id)
                    restored_child = True
                except SessionError:
                    child = None
            if child is None:
                child = create_child_session(
                    parent_session,
                    label=snap.branch_id,
                    session_id=snap.child_id,
                    sandbox_cap=sandbox_cap,
                )
                if snap.context_mode == "fork" and initial_messages:
                    for msg in initial_messages:
                        child.append_message(cast("ChatCompletionMessageParam", msg))
                if spec is not None and spec.model:
                    child.set_model(spec.model)
            else:
                child.subagents = parent_session.subagents
                child.subagent_sessions = parent_session.subagent_sessions
                child.sandbox_cap = sandbox_cap
                child.set_permission_state(
                    effective_child_permission(parent_session.permission, sandbox_cap=sandbox_cap)
                )
        assert child is not None
        inherited_model, child_model, child_effort, effort_notice = self._child_model_settings(
            parent_session,
            expert,
            model=snap.model,
            effort=snap.reasoning_effort,
        )
        if effort_notice:
            self._on_notice(f"[{snap.branch_id}] {effort_notice}")
        if inherited_model is not None and not (spec and spec.model):
            child.set_model(inherited_model)
        if is_read_only_role:
            child.sandbox_cap = sandbox_cap
            child.set_permission_state(
                effective_child_permission(parent_session.permission, sandbox_cap=sandbox_cap)
            )
        if child_effort != self._reasoning_effort:
            child.set_reasoning_effort(child_effort if child_effort is not None else "auto")
        snap.model = child_model
        snap.reasoning_effort = child_effort
        if child.path is not None:
            snap.child_session_path = str(child.path)
        handle.session_obj = child
        parent_session.subagent_sessions[child.id] = child
        handle.persist()
        if restored_child:
            handle.add_event("resumed", f"加载子会话 {snap.child_id} 继续执行")
            handle.persist()
        return child

    def _build_branch_notes(
        self,
        parent_session: Session,
        handle: BranchHandle,
        *,
        expert: Any,
        is_verifier: bool,
        allowed_mcp: set[str] | None,
    ) -> tuple[list[str], dict[str, str]]:
        """组装分支子代理的系统提示补充（角色说明、专家模板与写入范围约束）。"""
        snap = handle.snapshot
        notes, child_mcp_notes = self._filter_child_notes(allowed_mcp, spec=expert)
        if is_verifier:
            notes.append(
                format_verifier_note(
                    snap.branch_id,
                    handle.reviewer_of or snap.branch_id,
                    acceptance=handle.acceptance,
                )
            )
        else:
            notes.append(format_branch_note(snap.branch_id, hypothesis=snap.hypothesis))
        if expert is not None:
            notes.append(self._expert_prompt(expert, session=parent_session))
        if snap.write_scopes and not is_verifier:
            scope_lines = "\n".join(f"- `{scope}`" for scope in snap.write_scopes)
            notes.append(
                "\n\n# Write Scope\n"
                "Stay strictly within these assigned file/directory paths when editing or "
                "creating files (read-only inspection outside them is fine):\n" + scope_lines
            )
        return notes, child_mcp_notes

    def _compute_branch_limits(
        self,
        handle: BranchHandle,
        *,
        expert: Any,
        is_verifier: bool,
    ) -> tuple[int, float, float | None]:
        """计算分支子代理的有效回合上限、超时秒数与显式请求超时（verifier 额外受限）。"""
        spec = handle.spawn_spec
        child_max_turns = (
            min(self._max_turns, self._subagent_max_turns)
            if self._subagent_max_turns is not None
            else self._max_turns
        )
        if is_verifier:
            child_max_turns = min(child_max_turns, self._branch_verifier_max_turns)
        requested_timeout = (
            spec.timeout_seconds
            if (spec is not None and spec.timeout_seconds is not None)
            else (expert.timeout_seconds if expert is not None else None)
        )
        effective_timeout = (
            min(float(requested_timeout), self._branch_timeout_seconds)
            if requested_timeout is not None
            else self._branch_timeout_seconds
        )
        if is_verifier:
            effective_timeout = min(effective_timeout, self._branch_verifier_timeout_seconds)
        return child_max_turns, effective_timeout, requested_timeout

    async def _run_branch_turn(
        self,
        parent_session: Session,
        engine: BranchEngine,
        handle: BranchHandle,
        prompt: str,
        initial_messages: list[dict[str, Any]],
    ) -> BranchTurnResult:
        """在真实子会话上执行 BranchEngine 的一轮分支运行（支持复用上下文与 worktree）。"""
        snap = handle.snapshot
        spec = handle.spawn_spec
        expert = self._features.experts.get(snap.role) if snap.role else None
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

        child = self._resolve_or_create_branch_session(
            parent_session,
            handle,
            initial_messages,
            expert=expert,
            is_read_only_role=is_read_only_role,
            sandbox_cap=sandbox_cap,
        )

        child_model = snap.model
        child_effort = snap.reasoning_effort
        child_llm = self._llm
        if self._model_pool is not None and (
            child_model is not None or child_effort != self._reasoning_effort
        ):
            child_llm = self._model_pool.client_for(child_model, reasoning_effort=child_effort)

        engine.trace.model(snap, getattr(child_llm, "model_name", None) or child_model)
        allowed_mcp = self._allowed_mcp_servers(
            expert, list(spec.mcp_servers) if (spec and spec.mcp_servers is not None) else None
        )
        child_registry = self._filter_child_registry(
            self._registry, spec=expert, allowed_mcp=allowed_mcp
        )
        handoff_root: Path = self._registry.root
        if handle.worktree_id and self._registry.remote is None:
            from xsgent.agent.git_state import subpath_in_worktree

            try:
                wt_rec = await asyncio.to_thread(self._worktree_store.reopen, handle.worktree_id)
                snap.worktree_state = wt_rec.state
                handoff_root = wt_rec.to_worktree().path
                child_registry = child_registry.fork(
                    root=subpath_in_worktree(wt_rec.to_worktree(), self._registry.root)
                )
            except WorktreeError as exc:
                # 绝不能静默退回主干目录执行：worktree 丢失时应明确失败。
                snap.worktree_state = "broken"
                handle.persist()
                return BranchTurnResult(status="failed", answer="", error=f"worktree 不可用：{exc}")

        notes, child_mcp_notes = self._build_branch_notes(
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
            snap.phase = str(phase)
            snap.detail = detail
            row = parent_session.subagents.get(child.id)
            if row is not None:
                row.update(phase=phase, detail=detail)
            if phase is StatusPhase.AWAITING_APPROVAL:
                snap.state = "awaiting_approval"
                self._emit_status(StatusPhase.AWAITING_APPROVAL, f"[{snap.branch_id}] {detail}")
            elif snap.state == "awaiting_approval":
                snap.state = "running"

        child_max_turns, effective_timeout, requested_timeout = self._compute_branch_limits(
            handle,
            expert=expert,
            is_verifier=is_verifier,
        )
        child_agent = self._make_child_agent(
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
            take_interjections=handle.drain_inbox,
            hard_steer_event=handle.hard_steer_event,
            on_envelope_injected=handle.record_envelope_injected,
            on_step_action=handle.record_action,
        )
        run_id = handle.current_run_id or None
        run_trace = engine.trace_for(run_id) if run_id else None
        child_agent._branch_run_id = run_id
        child_agent._cancel_trace = run_trace
        child_agent._shared_reads = self._shared_reads
        self._shared_reads.ingest_tracker(
            self._registry.files, root=self._registry.root, reader_branch="parent"
        )
        shared_brief = self._shared_reads.format_brief(exclude_branch=snap.branch_id)
        if shared_brief:
            prompt = f"{shared_brief}\n\n{prompt}"
        status: Literal["completed", "failed", "timeout", "cancelled"] = "completed"
        answer = ""
        error: str | None = None
        completed_run = False
        verifier_token_limit = self._branch_verifier_token_limit if is_verifier else None

        def _record_child_usage(total: TokenUsage) -> None:
            engine.record_usage(handle, usage_to_dict(total))
            if verifier_token_limit is not None and int(total.total_tokens) > verifier_token_limit:
                raise RuntimeError(
                    "verifier 单轮 token 超过上限"
                    f"（{int(total.total_tokens)}/{verifier_token_limit}），已 fail-closed 熔断"
                )

        child.on_branch_usage = _record_child_usage
        timeout_seconds = float(effective_timeout)

        # ---- 设计 0030 P0-1：预算监督、进度快照与交接清单（策略默认 off 时不介入） ----
        handoff_store = HandoffStore(handoff_root)
        handoff_id: str | None = handle.handoff_id
        settlement_state = {"pending": False, "cleanup_ms": 0}

        def _handoff_verification_refs() -> list[str]:
            return [
                str(r.get("report_id"))
                for r in getattr(child, "_verification_reports", [])
                if r.get("report_id")
            ][-5:]

        def _current_lease_epoch() -> int:
            if not snap.branch_id:
                return 0
            from xsgent.agent.toolchain.lease import TaskLeaseManager

            with contextlib.suppress(Exception):
                payload = TaskLeaseManager(handoff_root).status(snap.branch_id)
                lease = (payload.get("leases") or {}).get(snap.branch_id)
                if isinstance(lease, dict):
                    return int(lease.get("epoch") or 0)
            return 0

        def _save_handoff(
            reason: str, *, settled: bool, elapsed_ms: int, remaining_ms: int
        ) -> None:
            nonlocal handoff_id
            if handoff_id is None:
                handoff_id = handoff_store.next_handoff_id()
                handle.handoff_id = handoff_id
            revision = handoff_store.next_revision(handoff_id)
            pending_ids = [
                str(getattr(item, "id", ""))
                for item in handle.acceptance_items
                if getattr(item, "id", "")
            ]
            manifest, untracked = build_manifest(
                handoff_id=handoff_id,
                run_id=run_id or "",
                revision=revision,
                root=handoff_root,
                task_id=snap.branch_id,
                worktree_id=handle.worktree_id,
                base_commit=(run_trace.base_commit if run_trace is not None else None),
                verification_refs=_handoff_verification_refs(),
                pending_acceptance=pending_ids,
                inflight_effects=[],
                lease_epoch=_current_lease_epoch(),
                elapsed_ms=elapsed_ms,
                remaining_ms=remaining_ms,
                settled=settled,
                pending_settlement=bool(settlement_state["pending"]),
                policy_version=self._policy.policy_version,
            )
            try:
                ref = handoff_store.save(manifest, untracked=untracked)
            except HandoffError as exc:
                parent_session.record_telemetry(
                    "branch/handoff",
                    {
                        "run_id": run_id,
                        "handoff_id": handoff_id,
                        "state": "save_failed",
                        "manifest_ref": None,
                        "epoch": manifest.lease_epoch,
                        "reason": f"{reason}:{exc.code}",
                        "evidence_refs": [],
                    },
                )
                return
            parent_session.record_telemetry(
                "branch/handoff",
                {
                    "run_id": run_id,
                    "handoff_id": handoff_id,
                    "state": "saved",
                    "manifest_ref": ref,
                    "epoch": manifest.lease_epoch,
                    "reason": reason,
                    "evidence_refs": [f"handoff:{manifest.handoff_id}:rev-{revision}"],
                    "pending_settlement": bool(settlement_state["pending"]),
                    "cleanup_ms": int(settlement_state["cleanup_ms"]),
                },
            )

        def _progress_evidence() -> dict[str, Any]:
            state = collect_worktree_state(handoff_root)
            return {
                "head": state.get("head"),
                "dirty_digest": state.get("dirty_digest"),
                "verification": [
                    [str(r.get("report_id") or ""), str(r.get("status") or "")]
                    for r in getattr(child, "_verification_reports", [])[-3:]
                ],
            }

        policy_mode = self._policy.mode("branch_budget_mode")
        supervisor: BudgetSupervisor | None = None
        if policy_mode != "off":
            budget_b_ms, hard_cap_ms = self._branch_budget_ms(handle)
            budget_ms = int(budget_b_ms or round(float(effective_timeout) * 1000))
            extension_enabled = (
                policy_mode == "enforce"
                and not is_verifier
                and requested_timeout is None
                and self._policy.branch_budget_extension_enabled
            )
            supervisor = BudgetSupervisor(
                budget_ms=budget_ms,
                hard_cap_ms=hard_cap_ms if extension_enabled else budget_ms,
                mode=policy_mode,
                extension_enabled=extension_enabled,
                extension_ms=int(self._policy.branch_budget_extension_seconds) * 1000,
                policy_version=self._policy.policy_version,
            )
            child_agent._remaining_budget_provider = lambda: supervisor.remaining_seconds()
        expiry_event = asyncio.Event()
        from xsgent.agent import background as _background_mod
        from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

        DEFAULT_FREEZE_REGISTRY.link_child(parent_session.id, child.id)
        jobs_before = set(_background_mod.JOBS.jobs)
        child_task = asyncio.create_task(child_agent.run(child, prompt))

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
                        evidence = _progress_evidence()
                phase_label = handle.snapshot.phase or "running"
                actions: list[BudgetAction] = supervisor.tick(phase=phase_label, evidence=evidence)
                for action in actions:
                    parent_session.record_telemetry(
                        "branch/budget_checked",
                        action.event_payload(
                            run_id or "",
                            policy_version=self._policy.policy_version,
                        ),
                    )
                    if action.threshold in ("50", "90") or action.decision == "wrap_up":
                        with contextlib.suppress(Exception):
                            _save_handoff(
                                action.decision,
                                settled=False,
                                elapsed_ms=action.elapsed_ms,
                                remaining_ms=action.remaining_ms,
                            )
                    if action.decision == "wrap_up":
                        self._on_notice(f"[{snap.branch_id}] 预算进入收尾阶段，停止接收额外工作")
                        with contextlib.suppress(Exception):
                            handle.inbox.append(
                                InboxEnvelope(
                                    id=self._next_web_envelope_id(),
                                    kind="branch_steer",
                                    sender=snap.parent_branch_id,
                                    text=(
                                        "[预算收尾提醒] 剩余时间预算即将耗尽，请立即停止新探索，"
                                        "汇总当前已验证结论、已修改文件与剩余未完成项并结束回合。"
                                    ),
                                )
                            )
                    if action.decision == "expire":
                        if policy_mode == "enforce":
                            expiry_event.set()
                        return

        async def _soft_timeout_nudge() -> None:
            soft_delay = timeout_seconds * 0.8
            if soft_delay < 1.0:
                return
            await asyncio.sleep(soft_delay)
            if child_task.done():
                return
            with contextlib.suppress(Exception):
                handle.inbox.append(
                    InboxEnvelope(
                        id=self._next_web_envelope_id(),
                        kind="branch_steer",
                        sender=snap.parent_branch_id,
                        text=(
                            "[软超时收口提醒] 已消耗 80% 时间预算，请立即停止新探索，"
                            "用当前已获取的证据给出阶段性结论、已读/已改文件清单并结束回合。"
                        ),
                    )
                )

        monitor_task: asyncio.Task[None] | None = None
        expiry_waiter: asyncio.Task[bool] | None = None
        soft_nudge_task: asyncio.Task[None] | None = None
        if supervisor is not None:
            monitor_task = asyncio.create_task(_monitor_budget())
            expiry_waiter = asyncio.create_task(expiry_event.wait())
        if timeout_seconds >= 5.0 and policy_mode != "enforce":
            soft_nudge_task = asyncio.create_task(_soft_timeout_nudge())
        try:
            try:
                if policy_mode == "enforce" and expiry_waiter is not None:
                    done, _ = await asyncio.wait(
                        {child_task, expiry_waiter}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if child_task in done:
                        answer = child_task.result()
                        completed_run = True
                    else:
                        status = "timeout"
                        elapsed_now = supervisor.elapsed_ms() if supervisor is not None else 0
                        error = f"执行超时（预算到期 {elapsed_now}ms）"
                        engine.mark_cancel(handle, "timeout", "timeout")
                        if run_trace is None:
                            child_agent.mark_cancel("timeout", "timeout")
                        if not child_task.done():
                            child_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await child_task
                        from xsgent.agent.branch.shared_reads import (
                            synthesize_timeout_handoff,
                        )

                        answer = synthesize_timeout_handoff(
                            child,
                            child_registry.files,
                            root=child_registry.root,
                            branch_id=snap.branch_id,
                            timeout_seconds=timeout_seconds,
                        )
                else:
                    answer = await asyncio.wait_for(
                        asyncio.shield(child_task), timeout=timeout_seconds
                    )
                    completed_run = True
            except TimeoutError:
                status = "timeout"
                error = f"执行超时（超过 {timeout_seconds:g}s）"
                # 取消发起方先记录原因，再由子 Agent 写 turn/completed（首位控制事件胜出）
                engine.mark_cancel(handle, "timeout", "timeout")
                if run_trace is None:
                    child_agent.mark_cancel("timeout", "timeout")
                if not child_task.done():
                    child_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await child_task
                from xsgent.agent.branch.shared_reads import synthesize_timeout_handoff

                answer = synthesize_timeout_handoff(
                    child,
                    child_registry.files,
                    root=child_registry.root,
                    branch_id=snap.branch_id,
                    timeout_seconds=timeout_seconds,
                )
            except asyncio.CancelledError:
                engine.mark_cancel(handle, "parent_cancelled", "parent")
                if run_trace is None:
                    child_agent.mark_cancel("parent_cancelled", "parent")
                if not child_task.done():
                    child_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await child_task
                raise
        except Exception as exc:
            status = "failed"
            error = f"{type(exc).__name__}: {exc}"
        finally:
            with contextlib.suppress(Exception):
                self._shared_reads.ingest_tracker(
                    child_registry.files,
                    root=child_registry.root,
                    reader_branch=snap.branch_id,
                )
            for helper_task in (monitor_task, expiry_waiter, soft_nudge_task):
                if helper_task is not None and not helper_task.done():
                    helper_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await helper_task
            # 取消会跳过正常返回；在任何可中断的清理前对账子会话累计值。
            child.on_branch_usage = None
            snap.usage = usage_to_dict(child.usage)
            if handle.worktree_id and not snap.verify and self._registry.remote is None:
                with contextlib.suppress(Exception):
                    rec = await asyncio.to_thread(
                        self._worktree_store.finish,
                        handle.worktree_id,
                        f"branch {snap.branch_id}: {snap.description}",
                        auto_discard_empty=(
                            completed_run and status == "completed" and not snap.keep_alive
                        ),
                    )
                    snap.worktree_state = rec.state
            DEFAULT_FREEZE_REGISTRY.unlink_child(parent_session.id, child.id)
            with contextlib.suppress(Exception):
                await child_agent.aclose()
            cleanup_started = time.monotonic()
            if status in ("timeout", "cancelled"):
                # 取消清理单独计时；超出宽限仍有后台写者时进入 pending_settlement 并禁止接管
                new_job_ids = [jid for jid in _background_mod.JOBS.jobs if jid not in jobs_before]
                with contextlib.suppress(Exception):
                    settlement_state["pending"] = await settle_branch_writers(job_ids=new_job_ids)
            settlement_state["cleanup_ms"] = ms_since(cleanup_started)
            if supervisor is not None:
                # 最终清单在原写者退出、工具结算与 finish 后重采 HEAD 与脏态
                with contextlib.suppress(Exception):
                    _save_handoff(
                        "pending_settlement" if settlement_state["pending"] else "final",
                        settled=True,
                        elapsed_ms=supervisor.elapsed_ms(),
                        remaining_ms=supervisor.remaining_ms(),
                    )
        partial_preserved = False
        if status in ("timeout", "cancelled") and not answer.strip():
            partial = _extract_partial_branch_result(child, handle)
            if partial:
                answer = partial
                partial_preserved = True
                handle.last_answer = partial
                snap.result_preview = partial[:800]
        return BranchTurnResult(
            status=status,
            answer=answer,
            error=error,
            usage=snap.usage,
            partial_result_preserved=partial_preserved,
        )

    def _record_hook_records(
        self, session: Session, records: Sequence[dict[str, object]], *, call_id: str | None = None
    ) -> int:
        total_ms = 0
        for rec in records:
            payload: dict[str, Any] = dict(rec)
            if call_id is not None:
                payload["call_id"] = call_id
            raw_ms = payload.get("duration_ms")
            if isinstance(raw_ms, int | float):
                total_ms += max(0, int(raw_ms))
            session.record_telemetry("hook/executed", payload)
        return total_ms

    def _tools_meta(self, tools: list[ChatCompletionToolParam]) -> tuple[str, str, int]:
        """按工具列表版本缓存序列化结果、sha256 哈希与估算 token。"""
        if self._cached_tools_list is tools and self._cached_tools_hash:
            return (
                self._cached_tools_json,
                self._cached_tools_hash,
                self._cached_tools_tokens,
            )
        tools_json = json.dumps(tools, sort_keys=True, default=str)
        tools_hash = hashlib.sha256(tools_json.encode("utf-8")).hexdigest()[:12]
        tools_tokens = estimate_tokens(tools_json)
        self._cached_tools_list = tools
        self._cached_tools_json = tools_json
        self._cached_tools_hash = tools_hash
        self._cached_tools_tokens = tools_tokens
        return tools_json, tools_hash, tools_tokens

    def _emit_context_snapshot(
        self, session: Session, system_prompt: str, tools: list[ChatCompletionToolParam]
    ) -> None:
        sections = prompt_sections(system_prompt)
        tools_json, tools_hash, tools_tokens = self._tools_meta(tools)
        prompt_hash = hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()[:12]
        sig = (prompt_hash, tools_hash)
        self._turn_context_sig = sig
        if self._last_context_sig == sig:
            return
        self._last_context_sig = sig
        parts = re.split(r"\n\n(?=# )", system_prompt)
        section_rows: list[dict[str, Any]] = []
        for idx, (title, digest) in enumerate(sections):
            body = parts[idx] if idx < len(parts) else ""
            section_rows.append({"title": title, "hash": digest, "tokens": estimate_tokens(body)})
        if session.store is not None:
            with contextlib.suppress(OSError, ValueError):
                snap_store = default_context_snapshot_store()
                snap_store.save_prompt(prompt_hash, system_prompt, sections=section_rows)
                snap_store.save_tools(tools_hash, tools_json)
        session.record_telemetry(
            "context/snapshot",
            {
                "prompt_hash": prompt_hash,
                "tools_hash": tools_hash,
                "system_prompt_tokens": estimate_tokens(system_prompt),
                "tools_schema_tokens": tools_tokens,
                "prefix_sections": section_rows,
                "exposed_skills": list(self._features.skill_catalog),
                "exposed_mcp_servers": [
                    {**row, "schema_tokens": 0, "deferred": True}
                    if self._visible_registry is not self._registry
                    else row
                    for row in self._features.mcp_catalog
                ],
            },
        )

    @staticmethod
    def _turn_error_status(exc: BaseException) -> tuple[TurnStatus, str]:
        if isinstance(exc, AgentError) and (exc.status is not None or exc.error_code is not None):
            status = exc.status or TurnStatus.ERROR
            return status, exc.error_code or status.value.upper()
        if isinstance(exc, BudgetLimitError):
            return TurnStatus.MAX_TURNS, exc.error_code
        return TurnStatus.ERROR, type(exc).__name__

    def _harness_dict(self, session: Session) -> dict[str, Any]:
        """构造当前回合的 Harness 版本与配置指纹（设计 0013）。"""
        fp = harness_fingerprint()
        prompt_hash, tools_hash = (
            self._turn_context_sig if self._turn_context_sig is not None else (None, None)
        )
        return {
            "xsgent_version": fp["xsgent_version"],
            "harness_git_sha": fp["harness_git_sha"],
            "protocol": getattr(self._llm, "api_kind", None),
            "provider": getattr(self._llm, "provider_id", None),
            "defer_builtin_tools": self._defer_builtin_tools,
            "sandbox_mode": session.permission.sandbox.value,
            "approval_policy": session.permission.approval.value,
            "prompt_hash": prompt_hash,
            "tools_hash": tools_hash,
        }

    @staticmethod
    def _read_llm_retry_stats(llm: Any) -> tuple[int, int]:
        raw = getattr(llm, "last_retry_stats", (0, 0))
        if isinstance(raw, tuple) and len(raw) == 2:
            try:
                return int(raw[0]), int(raw[1])
            except (TypeError, ValueError):
                return 0, 0
        return 0, 0

    @staticmethod
    def _read_llm_fallback_and_reasons(llm: Any) -> tuple[int, list[str]]:
        fb_raw = getattr(llm, "last_param_fallback_count", 0)
        try:
            fb_count = int(fb_raw or 0)
        except (TypeError, ValueError):
            fb_count = 0
        reasons_raw = getattr(llm, "last_retry_reasons", ())
        reasons = [str(r) for r in reasons_raw] if isinstance(reasons_raw, list | tuple) else []
        return fb_count, reasons

    async def _compute_git_net_diff(self, commit: str) -> dict[str, int] | None:
        """短超时计算相对检查点提交的净改动行数；失败或超时静默跳过。"""
        if self._registry.remote is not None or not commit:
            return None
        from xsgent.agent.git_state import (
            build_internal_git_env,
            internal_git_argv,
        )

        try:
            argv = await asyncio.to_thread(
                internal_git_argv, self._registry.root, "diff", "--numstat", commit, timeout=2
            )
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=self._registry.root,
                env=build_internal_git_env(),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                **hidden_window_kwargs(),
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), timeout=2.0)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
                return None
            if proc.returncode != 0:
                return None
            files = 0
            added = 0
            removed = 0
            for line in out.decode("utf-8", errors="replace").splitlines():
                parts = line.split("\t", 2)
                if len(parts) < 3:
                    continue
                files += 1
                if parts[0].isdigit():
                    added += int(parts[0])
                if parts[1].isdigit():
                    removed += int(parts[1])
            return {"files": files, "added": added, "removed": removed}
        except Exception:
            return None

    async def run(
        self,
        session: Session,
        question: str,
        *,
        attachments: Sequence[Attachment] = (),
        trigger: str | None = None,
        swarm_workers: int | None = None,
        swarm_budget: int | None = None,
        swarm_context: ContextMode | None = None,
        request_id: str = "",
    ) -> str:
        """运行一个用户任务并记录日志与结构化回合遥测（开始、结束、耗时分布、失败原因）。"""
        started = time.monotonic()
        # 先把上次崩溃/中断遗留的悬空 tool_calls 与回合占位恢复闭合，再为本次外层回合
        # 写唯一 claim（/goal 多轮续跑共用这一个 claim，且不会误恢复当前回合自身）。
        recovery = recover_interrupted_session(session, persist=True, check_lease=False)
        if recovery.had_dangling:
            if recovery.repaired_call_ids:
                unknown_note = (
                    f"（其中 {len(recovery.unknown_call_ids)} 项可能已产生副作用，结果未知）"
                    if recovery.unknown_call_ids
                    else ""
                )
                self._on_notice(
                    f"已自动补齐上次中断遗留的 {len(recovery.repaired_call_ids)} 条工具调用记录"
                    f"{unknown_note}。"
                )
            elif recovery.interrupted_claim is not None:
                self._on_notice("已闭合上次中断遗留的回合占位，开始新回合。")
        self._turn_seq += 1
        self._turn_start_step = self._current_step
        effective_trigger = trigger or ("subagent" if session.depth > 0 else "user")
        acc = TurnAccumulator(
            turn_id=new_turn_id(self._turn_seq),
            trigger=effective_trigger,
            agent=self._agent_label or "main",
            model=self._model or session.model,
            reasoning_effort=self._reasoning_effort,
            started_mono=started,
            usage_start=session.usage,
        )
        prev_acc = self._active_turn
        prev_turn_id = session.active_turn_id
        prev_did_edit = self._turn_did_edit
        prev_turn_ctx_sig = self._turn_context_sig
        prev_request_id = self._active_request_id
        self._active_turn = acc
        self._turn_did_edit = False
        self._turn_edited_paths = []
        self._last_edit_at = None
        self._last_verify_at = None
        self._budget.reset_turn(prompt_chars=len(question))
        self._turn_context_sig = None
        self._active_request_id = request_id or acc.turn_id
        session.active_turn_id = acc.turn_id
        self._last_turn_summary = None
        session.record_telemetry(
            "turn/started",
            {
                "trigger": acc.trigger,
                "agent": acc.agent,
                "model": acc.model,
                "reasoning_effort": acc.reasoning_effort,
                "input_chars": len(question),
                "harness": self._harness_dict(session),
            },
        )
        _log.info(
            "回合开始 session=%s agent=%s 输入%d字：%s",
            session.id,
            self._agent_label or "main",
            len(question),
            preview(question),
        )
        _log.debug("回合输入全文 session=%s：%s", session.id, question)
        cp_before = len(session.checkpoints)
        if self._checkpoints and session.depth == 0 and not session.permission.strict_isolation:
            cp_started = time.monotonic()
            await self._checkpoint(session, question)
            acc.add_harness("checkpoint", ms_since(cp_started))
        last_cp = session.checkpoints[-1] if len(session.checkpoints) > cp_before else None
        turn_cp_commit = (
            str(last_cp.get("commit"))
            if isinstance(last_cp, dict) and last_cp.get("commit")
            else None
        )
        if session.depth == 0 and session.path is not None and self._registry.remote is None:
            await self._ensure_ipc_server(session)
        turn_status = TurnStatus.COMPLETED
        error_code: str | None = None
        error_kind: str | None = None
        is_swarm_preset = (
            swarm_workers is not None or swarm_budget is not None or swarm_context is not None
        )
        effective_question = question
        prior_engine_cfg: tuple[int, int | None, ContextMode | None] | None = None
        # 仅主会话落盘回合占位；turn_id 直接复用外层回合 ID，收尾按 ID 严格配对
        claim: TurnClaim | None = None
        if session.depth == 0:
            claim = session.claim_turn(
                turn_id=acc.turn_id,
                request_id=request_id,
                user_preview=question,
            )
        claim_outcome: TurnOutcome = "failed"
        text = ""
        budget_token = None
        if ACTIVE_SPEND_BUDGET.get() is None and self._max_budget_usd is not None:
            from xsgent.agent.cost import calculate_cost

            budget_token = ACTIVE_SPEND_BUDGET.set(
                SpendBudget(
                    self._max_budget_usd,
                    lambda usage, price: calculate_cost(usage, price).total_cost,
                    self._model_price,
                )
            )
        self._turn_cost_usd = 0.0
        try:
            if session.depth == 0:
                engine = self._ensure_branch_engine(session)
                engine.set_trunk_goal(question)
                if is_swarm_preset:
                    prior_engine_cfg = (
                        engine.max_active_branches,
                        engine.token_budget,
                        engine.mode_default_context,
                    )
                    if swarm_workers is not None:
                        engine.max_active_branches = max(1, swarm_workers)
                    if swarm_budget is not None:
                        engine.token_budget = swarm_budget
                    engine.mode_default_context = swarm_context or "fork"
                    budget_hint = (
                        f"，token_budget={swarm_budget}" if swarm_budget is not None else ""
                    )
                    effective_question = (
                        f"[/swarm 预设：并行上限 {engine.max_active_branches}"
                        f"，默认 context={engine.mode_default_context}{budget_hint}"
                        "，已启用异步 SignalRouter]\n"
                        "请优先并行调用 `branch_spawn(wait=false, ...)` 切出独立假设或任务分支，"
                        "用 `depends_on` 串联依赖、`verify=true` 复核、`signal_emit` 实时同步"
                        f"线索。\n目标：{question}"
                    )
            try:
                text = await self._run(
                    session, effective_question, attachments=attachments, request_id=request_id
                )
            finally:
                if prior_engine_cfg is not None and self._branch_engine is not None:
                    (
                        self._branch_engine.max_active_branches,
                        self._branch_engine.token_budget,
                        self._branch_engine.mode_default_context,
                    ) = prior_engine_cfg
            budget = ACTIVE_SPEND_BUDGET.get()
            if budget is not None and (budget.unknown or budget.spent > budget.limit):
                raise AgentError(
                    budget.message(), status=TurnStatus.MAX_TURNS, error_code="BUDGET_EXCEEDED"
                )
            claim_outcome = "completed"
        except asyncio.CancelledError:
            turn_status = TurnStatus.CANCELLED
            claim_outcome = "cancelled"
            error_code = "CANCELLED"
            _log.info("回合取消 session=%s 耗时%.2fs", session.id, time.monotonic() - started)
            raise
        except Exception as exc:
            turn_status, error_code = self._turn_error_status(exc)
            claim_outcome = "failed"
            error_kind = classify_error(exc).value
            _log.warning(
                "回合失败 session=%s 耗时%.2fs：%s",
                session.id,
                time.monotonic() - started,
                exc,
                exc_info=not isinstance(exc, AgentError),
            )
            raise
        finally:
            if budget_token is not None:
                budget = ACTIVE_SPEND_BUDGET.get()
                if budget is not None:
                    self._turn_cost_usd = budget.spent
                ACTIVE_SPEND_BUDGET.reset(budget_token)
            if claim is not None:
                session.finish_turn(claim.turn_id, outcome=claim_outcome)
            turn_did_edit = self._turn_did_edit
            git_net_diff: dict[str, int] | None = None
            if (
                turn_status is not TurnStatus.CANCELLED
                and turn_did_edit
                and turn_cp_commit
                and self._registry.remote is None
            ):
                git_net_diff = await self._compute_git_net_diff(turn_cp_commit)
            wall_ms = ms_since(started)
            timing = acc.timing_dict(wall_ms=wall_ms)
            counts = acc.counts_dict()
            usage_delta = acc.usage_delta(session.usage)
            summary: dict[str, Any] = {
                "trigger": acc.trigger,
                "agent": acc.agent,
                "model": acc.model,
                "reasoning_effort": acc.reasoning_effort,
                "status": turn_status.value,
                "error_code": error_code,
                "error_kind": error_kind,
                "timing_ms": timing,
                "counts": counts,
                "usage_delta": usage_to_dict(usage_delta),
                "harness": self._harness_dict(session),
            }
            if git_net_diff is not None:
                summary["git_net_diff"] = git_net_diff
            if turn_status is TurnStatus.CANCELLED:
                cancel_reason, cancel_source, cancel_run_id = self._resolve_cancel_fields(session)
                summary["cancel_reason"] = cancel_reason
                summary["cancel_source"] = cancel_source
                if cancel_run_id:
                    summary["run_id"] = cancel_run_id
            elif session.cancel_intent is not None:
                session.consume_cancel_intent()
            self._last_turn_summary = summary
            session.record_telemetry("turn/completed", summary)
            if turn_status is TurnStatus.COMPLETED:
                with contextlib.suppress(Exception):
                    self._record_claim_checked(session, text, turn_id=acc.turn_id)
            if session.store is not None and turn_status is not TurnStatus.CANCELLED:
                # 回合结束顺手封存超过阈值的活跃明文段；失败不影响回合结果
                with contextlib.suppress(Exception):
                    await asyncio.shield(
                        asyncio.to_thread(session.store.seal_if_needed, session.id)
                    )
            self._active_turn = prev_acc
            self._turn_did_edit = prev_did_edit
            self._turn_context_sig = prev_turn_ctx_sig
            self._active_request_id = prev_request_id
            session.active_turn_id = prev_turn_id
            if prev_acc is None:
                self._pending_discovery.clear()
        _log.info(
            "回合结束 session=%s 耗时%.2fs 回答%d字 累计tokens=%d",
            session.id,
            wall_ms / 1000,
            len(text),
            session.usage.total_tokens,
        )
        return text

    def _turn_tools(self, session: Session) -> list[ChatCompletionToolParam]:
        self._visible_registry = discovery_registry(
            self._registry,
            defer_builtin=self._defer_builtin_tools,
            defer_groups=self._defer_tool_groups or None,
            experiment_metrics=bool(self._defer_tool_groups),
        )
        is_read_only_agent = session.permission.sandbox is SandboxMode.READ_ONLY
        # 仅只读子分支裁剪 mutating 工具 Schema；Trunk 保持字节稳定并在运行时按 §4.5 拦截
        child_read_only = session.depth > 0 and is_read_only_agent
        include_mutating = not child_read_only
        role_kind: RoleKind = (
            "branch"
            if (session.depth > 0 and self._branch_role_kind == "trunk")
            else self._branch_role_kind
        )
        branch_tools = branch_tool_schemas(
            role_kind,
            depth=session.depth,
            max_branch_depth=self._max_branch_depth,
            read_only=child_read_only,
        )
        include_worktrees = False
        allowed_wt = allowed_worktree_tools(role_kind, read_only=child_read_only)
        if self._registry.remote is None and allowed_wt:
            include_worktrees = not self._defer_builtin_tools
            if not include_worktrees:
                if self._worktrees_exposed:
                    include_worktrees = True
                else:
                    with contextlib.suppress(Exception):
                        if self._worktree_store.list():
                            self._worktrees_exposed = True
                            include_worktrees = True
        include_schedule = session.depth == 0
        # 只有主会话且装配了提问服务时才暴露 ask_user，避免向模型公布不可用的交互工具
        include_ask = session.depth == 0 and self._ask is not None
        tool_names = tuple(t.name for t in self._visible_registry.list_tools())
        cache_key = (
            id(self._visible_registry),
            tool_names,
            session.permission.sandbox,
            self._branch_role_kind,
            self._max_branch_depth,
            session.depth,
            include_mutating,
            include_worktrees,
            include_schedule,
            include_ask,
        )
        if cache_key == self._tools_cache_key and self._cached_tools_list is not None:
            return self._cached_tools_list
        tools = self._visible_registry.schemas(
            include_escalation=session.permission.sandbox is not SandboxMode.DANGER_FULL_ACCESS
        )
        tools.append(todo_tool_schema())
        tools.append(sleep_tool_schema())
        if include_ask:
            tools.append(ask_tool_schema())
        if include_schedule:
            tools.append(schedule_tool_schema())
        tools.extend(branch_tools)
        if include_worktrees:
            wt_schemas = worktree_tool_schemas(include_mutating=include_mutating)
            tools.extend(
                [t for t in wt_schemas if str(t["function"]["name"]) in allowed_wt]  # type: ignore[index]
            )
        self._tools_cache_key = cache_key
        self._cached_tools_list = tools
        self._cached_tools_hash = ""
        return tools

    async def _run(
        self,
        session: Session,
        question: str,
        *,
        attachments: Sequence[Attachment] = (),
        request_id: str = "",
    ) -> str:
        """在会话里运行一个用户任务，返回模型的最终文本回答。

        如果会话里有 active 的 /goal 目标，每轮（一次完整的工具循环）结束后由独立
        评估器判断目标是否达成；未达成且护栏允许时自动注入续跑消息进入下一轮。
        """
        prompt = question
        self._last_status = None
        self._last_activity = None
        hooks = None if session.permission.strict_isolation else self._features.hooks
        if hooks is not None:
            decision = await hooks.user_prompt(session.id, question)
            hook_ms = self._record_hook_records(session, decision.records)
            if self._active_turn is not None:
                self._active_turn.add_harness("hooks", hook_ms)
            if decision.block:
                raise AgentError(
                    f"UserPromptSubmit 钩子拦截了这条输入：{decision.text}",
                    status=TurnStatus.HOOK_BLOCKED,
                    error_code="HOOK_BLOCKED",
                )
            if decision.text:
                prompt = f"{question}\n\n[hook 补充上下文]\n{decision.text}"
        stop_rounds = 0
        claim_gate_rounds = 0
        is_user_turn = True
        pending_attachments: Sequence[Attachment] = attachments
        last_goal_id: str | None = None
        last_round_fp: str | None = None
        no_progress_streak = 0
        while True:
            prev_msg_count = len(session.messages)
            prev_verify_count = len(getattr(session, "_verification_reports", ()) or ())
            prev_edit_at = self._last_edit_at
            prev_ws_version = self._workspace_version()
            text, tool_call_count = await self._run_round(
                session,
                prompt,
                attachments=pending_attachments,
                request_id=request_id,
                is_user_turn=is_user_turn,
                user_prompt=question if is_user_turn else None,
            )
            is_user_turn = False
            pending_attachments = ()
            if hooks is not None and stop_rounds < MAX_STOP_HOOK_ROUNDS:
                decision = await hooks.stop(session.id, text)
                hook_ms = self._record_hook_records(session, decision.records)
                if self._active_turn is not None:
                    self._active_turn.add_harness("hooks", hook_ms)
                if decision.block:
                    # Stop 钩子要求继续（例如检查脚本失败）：把原因交给模型接着做
                    stop_rounds += 1
                    self._on_notice(f"Stop 钩子要求继续：{preview(decision.text, 80)}")
                    prompt = f"[Stop hook] 任务还不能结束：{decision.text}"
                    continue
            if (
                session.depth == 0
                and claim_gate_rounds == 0
                and self._turn_did_edit
                and self._policy.mode("claim_gate_mode") == "enforce"
                and self._should_block_unverified_claim(session, text)
            ):
                claim_gate_rounds += 1
                self._on_notice("交付门禁拦截：检测到源码改动未验证，要求先运行增量构建/测试/检查")
                prompt = (
                    "[交付验证门禁] 检测到本回合修改了源码文件但尚未执行有效验证。"
                    "请先按当前项目技术栈运行增量构建、测试或静态检查"
                    "（如项目自身的构建/测试命令，或已配置的 `verify` 工具），"
                    "确认通过后再汇报完成；"
                    "若项目无某类检查工具请勿强行运行，直接如实说明实际执行的验证。"
                )
                continue
            goal = session.goal
            if goal is None or goal.status is not GoalStatus.ACTIVE:
                return text

            self._emit_status(StatusPhase.EVALUATING, "")
            self._emit_activity(StatusActivity.VERIFYING, "")
            self._last_goal_masked_failure = None
            eval_started = time.monotonic()
            try:
                verify_mode = goal.verify_mode
                if verify_mode == "llm-only":
                    evaluation = await evaluate_goal(
                        self._judge_llm,
                        session,
                        goal,
                        max_context_tokens=self._max_context_tokens,
                    )
                elif verify_mode == "check-then-llm" and goal.check_command:
                    evaluation = await self._check_goal(session, goal.check_command)
                    if evaluation.verdict is Verdict.MET:
                        evaluation = await evaluate_goal(
                            self._judge_llm,
                            session,
                            goal,
                            max_context_tokens=self._max_context_tokens,
                        )
                elif goal.check_command:
                    evaluation = await self._check_goal(session, goal.check_command)
                else:
                    evaluation = await evaluate_goal(
                        self._judge_llm,
                        session,
                        goal,
                        max_context_tokens=self._max_context_tokens,
                    )
            except GoalEvaluationError as exc:
                self._on_notice(f"目标评估失败：{exc}；停止自动续跑，目标保持 active。")
                return text
            finally:
                if self._active_turn is not None:
                    self._active_turn.add_harness("goal_eval", ms_since(eval_started))

            verdict = evaluation.verdict
            reason_text = evaluation.reason or "（无说明）"
            masked_failure = self._last_goal_masked_failure
            self._last_goal_masked_failure = None
            if verdict is Verdict.MET:
                finished = session.record_goal_evaluation(
                    verdict, evaluation.reason, status=GoalStatus.COMPLETE
                )
                session.record_telemetry(
                    "goal/evaluated",
                    {
                        "verdict": "met",
                        "rounds": finished.rounds,
                        "token_budget": finished.token_budget,
                        "tokens_used": session.goal_tokens_used,
                        "command": goal.check_command,
                        "masked_failure": masked_failure,
                    },
                )
                self._on_notice(f"目标达成（第 {finished.rounds} 轮）：{finished.objective}")
                return text
            if verdict is Verdict.IMPOSSIBLE:
                finished = session.record_goal_evaluation(
                    verdict, evaluation.reason, status=GoalStatus.IMPOSSIBLE
                )
                session.record_telemetry(
                    "goal/evaluated",
                    {
                        "verdict": "impossible",
                        "rounds": finished.rounds,
                        "token_budget": finished.token_budget,
                        "tokens_used": session.goal_tokens_used,
                        "command": goal.check_command,
                        "masked_failure": masked_failure,
                    },
                )
                self._on_notice(f"目标被评估为无法达成：{reason_text}；已停止自动推进。")
                return text

            evaluated = session.record_goal_evaluation(verdict, evaluation.reason)
            used = session.goal_tokens_used
            budget_hit = evaluated.token_budget is not None and used >= evaluated.token_budget
            if budget_hit:
                session.set_goal_status(GoalStatus.BUDGET_LIMITED)
            session.record_telemetry(
                "goal/evaluated",
                {
                    "verdict": "budget_limited" if budget_hit else "not_met",
                    "rounds": evaluated.rounds,
                    "token_budget": evaluated.token_budget,
                    "tokens_used": used,
                    "command": goal.check_command,
                    "masked_failure": masked_failure,
                },
            )
            self._on_notice(f"目标尚未达成（第 {evaluated.rounds} 轮）：{reason_text}")
            if tool_call_count == 0:
                self._on_notice(
                    "本轮没有调用任何工具，停止自动续跑；目标保持 active，"
                    "可继续发消息推进或 /goal clear 清除。"
                )
                return text
            if budget_hit:
                self._on_notice(
                    f"目标 token 预算已用尽（{used}/{evaluated.token_budget}），"
                    "停止自动续跑并标记为 budget_limited。"
                )
                return text
            # F9: 跨轮无有效进展熔断（连续 N 轮重复相同只读调用且无新编辑/新验证）
            from xsgent.agent.goal import GoalProgressState, evaluate_goal_progress_guard

            did_edit_round = (
                self._turn_did_edit
                or self._last_edit_at != prev_edit_at
                or self._workspace_version() != prev_ws_version
            )
            new_verify_reports = (
                len(getattr(session, "_verification_reports", ()) or ()) > prev_verify_count
            )
            _progress_state, _no_progress_hit = evaluate_goal_progress_guard(
                GoalProgressState(
                    goal_id=last_goal_id,
                    last_round_fp=last_round_fp,
                    no_progress_streak=no_progress_streak,
                ),
                goal_id=evaluated.goal_id,
                did_edit_round=did_edit_round,
                new_verify_reports=new_verify_reports,
                round_messages=session.messages[prev_msg_count:],
                limit=DEFAULT_GOAL_NO_PROGRESS_LIMIT,
            )
            last_goal_id = _progress_state.goal_id
            last_round_fp = _progress_state.last_round_fp
            no_progress_streak = _progress_state.no_progress_streak
            if _no_progress_hit:
                session.set_goal_status(
                    GoalStatus.PAUSED,
                    reason="连续多轮无有效进展，已暂停自动续跑",
                    pause_reason="no_progress",
                )
                session.record_telemetry(
                    "goal/evaluated",
                    {
                        "verdict": "paused",
                        "pause_reason": "no_progress",
                        "rounds": evaluated.rounds,
                        "token_budget": evaluated.token_budget,
                        "tokens_used": used,
                        "command": goal.check_command,
                        "masked_failure": masked_failure,
                    },
                )
                self._on_notice(
                    f"检测到连续 {no_progress_streak} 轮无有效进展（重复只读且无状态变化），"
                    "已暂停自动续跑并标记为 paused；可补充指令后继续或 /goal clear 清除。"
                )
                return text
            if evaluated.rounds >= self._goal_max_rounds:
                self._on_notice(
                    f"已达到目标轮数上限 {self._goal_max_rounds}，停止自动续跑；"
                    "目标保持 active，可继续发消息推进或 /goal clear 清除。"
                )
                return text
            prompt = continuation_message(
                evaluated,
                total_tokens=session.usage.total_tokens,
                max_rounds=self._goal_max_rounds,
            )

    async def _prepare_instructions(self, session: Session) -> None:
        """过长的项目指令没有清洗缓存时，同步调模型清洗（首次稍慢，之后命中缓存）。

        远程工作区的指令由远端宿主拼好送回，暂不清洗。失败时退回原文截断，不让回合失败。
        """
        cleaning = self._instruction_cleaning
        if cleaning is None or self._registry.remote is not None:
            return

        def record(usage: TokenUsage) -> None:
            model = getattr(self._cleaning_llm, "model_name", None) or self._model or session.model
            protocol = getattr(self._cleaning_llm, "api_kind", None)
            finish_reason = getattr(self._cleaning_llm, "_last_cleaning_finish_reason", None)
            session.record_telemetry(
                "llm/call",
                {
                    "model": model,
                    "protocol": protocol,
                    "finish_reason": finish_reason,
                    "purpose": "instruction_cleaning",
                    "status": "ok",
                    "usage": usage_to_dict(usage),
                },
            )
            session.record_usage(
                usage, model=model, purpose="instruction_cleaning"
            )  # 清洗也是真实模型调用
            self._on_usage(usage, session.usage)

        def started(path: Path) -> None:
            self._emit_status(StatusPhase.COMPACTING, f"清洗项目指令 {path.name}")
            self._emit_activity(StatusActivity.COMPACTING, "")

        clean_started = time.monotonic()
        try:
            outcomes = await ensure_cleaned(
                self._registry.root,
                cleaning,
                self._cleaning_llm,
                on_usage=record,
                on_start=started,
            )
        finally:
            if self._active_turn is not None:
                self._active_turn.add_harness("instruction_cleaning", ms_since(clean_started))
            self._emit_status(StatusPhase.THINKING, "")
            self._emit_activity(StatusActivity.THINKING, "")
        for outcome in outcomes:
            message = describe_outcome(outcome)
            if message:
                self._on_notice(message)

    async def _build_round_system_prompt(
        self,
        session: Session,
        *,
        can_delegate: bool,
        expert_note: str | None,
        include_tail: bool = True,
    ) -> str:
        """冻结或复用会话级系统提示词快照，拼装本轮系统提示词。"""
        workspace = _workspace_key(self._registry)
        environment = _session_environment(self._registry, session, persist=True)
        monitor = session.depth == 0 and session.remote is None and self._registry.remote is None
        if session.instructions_snapshot is None or session.instructions_snapshot[0] != workspace:
            # 先取指纹，清洗期间若文件又有变化，下一次检查仍能发现。
            session.instructions_fp = (
                stat_instruction_files(self._registry.root) if monitor else None
            )
            await self._prepare_instructions(session)
        instructions = _session_instructions(
            self._registry, session, self._instruction_cleaning, persist=True
        )
        if session.persona_snapshot is None and monitor:
            session.persona_fp = stat_persona_files()
        persona = _session_persona(session, persist=True)
        available_tools = _available_tools_for(session, self._registry)
        shell = available_tools is None or "run_command" in available_tools
        permission_note = _session_permission_prompt(
            self._registry, session, shell=shell, persist=True
        )
        prompt = compose_system_prompt(
            session,
            self._registry,
            extension_notes=self._effective_prompt_notes(),
            can_delegate=can_delegate,
            expert_note=expert_note,
            environment=environment,
            instructions=instructions,
            persona=persona,
            permission_note=permission_note,
            instruction_cleaning=self._instruction_cleaning,
        )
        if include_tail and self._output_schema is not None:
            prompt += (
                "\n\n# Structured output\n"
                "When you give the final answer (no tool calls), return only a JSON value "
                "matching this JSON Schema:\n" + json.dumps(self._output_schema, ensure_ascii=False)
            )
        self._last_system_prompt = prompt
        return prompt

    @staticmethod
    def _delta_body(previous: str, latest: str, cleared: str) -> tuple[str, str]:
        """按变更大小选择 unified diff、完整正文或清空说明。"""
        if not latest:
            return "cleared", cleared
        if previous:
            diff = "\n".join(
                difflib.unified_diff(
                    previous.splitlines(),
                    latest.splitlines(),
                    fromfile="previous",
                    tofile="current",
                    lineterm="",
                )
            )
            if diff and len(diff) <= 1500 and len(diff) <= int(len(latest) * 0.8):
                return "diff", f"```diff\n{diff}\n```"
        return "full", latest

    async def _sync_instructions_notice(self, session: Session) -> None:
        """检测项目指令正文变化并以追加通知通报，不改写冻结 system prompt。"""
        if (
            session.depth > 0
            or session.remote is not None
            or self._registry.remote is not None
            or session.instructions_snapshot is None
            or session.instructions_snapshot[0] != _workspace_key(self._registry)
        ):
            return
        fingerprint = stat_instruction_files(self._registry.root)
        if session.instructions_fp == fingerprint:
            return
        if self._instruction_cleaning is not None:
            await self._prepare_instructions(session)
        previous = session.notified_instructions_text
        if previous is None:
            previous = session.instructions_snapshot[1]
        latest = (
            _project_note(
                self._registry.root,
                session.depth,
                self._registry,
                self._instruction_cleaning,
                previous=previous,
            )
            or ""
        )
        digest = hashlib.sha256(latest.encode()).hexdigest()
        previous_hash = (
            session.notified_instructions_hash or hashlib.sha256(previous.encode()).hexdigest()
        )
        if digest == previous_hash:
            session.instructions_fp = fingerprint
            return
        mode, body = self._delta_body(
            previous,
            latest,
            "项目指令文件（AGENTS.md / XSGENT.md）已移除或清空，"
            "系统提示词中原 # Project instructions 段落不再适用。",
        )
        text = (
            "[项目指令已更新] 磁盘上的项目指令文件（AGENTS.md / XSGENT.md）已变更，"
            "即日起以以下更新为准（系统提示词前缀保持冻结以维持缓存）：\n"
            f"{body}"
        )
        session.append_message({"role": "user", "content": f"[系统通知] {text}"})
        session.record_instructions_notified(session.instructions_snapshot[0], digest, latest)
        session.instructions_fp = fingerprint
        session.record_telemetry(
            "turn/instructions_notice",
            {"step": self._current_step, "mode": mode, "sha256": digest, "chars": len(text)},
        )
        self._on_notice("检测到项目指令变更，已向模型增量通报（前缀缓存未失效）。")

    def _sync_persona_notice(self, session: Session) -> None:
        """检测人设正文变化并以追加通知通报，不改写冻结 system prompt。"""
        if (
            session.depth > 0
            or session.remote is not None
            or self._registry.remote is not None
            or session.persona_snapshot is None
        ):
            return
        fingerprint = stat_persona_files()
        if session.persona_fp == fingerprint:
            return
        latest = persona_prompt_note() or ""
        digest = hashlib.sha256(latest.encode()).hexdigest()
        previous = session.notified_persona_text
        if previous is None:
            previous = session.persona_snapshot
        previous_hash = (
            session.notified_persona_hash or hashlib.sha256(previous.encode()).hexdigest()
        )
        if digest == previous_hash:
            session.persona_fp = fingerprint
            return
        mode, body = self._delta_body(
            previous,
            latest,
            "人设文件（SOUL.md / USER.md）已移除或清空，系统提示词中原 # Persona 段落不再适用。",
        )
        text = (
            "[人设已更新] 磁盘上的人设文件（SOUL.md / USER.md）已变更，"
            "即日起以以下更新为准（系统提示词前缀保持冻结以维持缓存）：\n"
            f"{body}"
        )
        session.append_message({"role": "user", "content": f"[系统通知] {text}"})
        session.record_persona_notified(digest, latest)
        session.persona_fp = fingerprint
        session.record_telemetry(
            "turn/persona_notice",
            {"step": self._current_step, "mode": mode, "sha256": digest, "chars": len(text)},
        )
        self._on_notice("检测到人设变更，已向模型增量通报（前缀缓存未失效）。")

    def _sync_file_state_hint(self, session: Session) -> None:
        """设计 0030 P0-2：状态改变且有编辑意图时，把可信文件状态投影到请求尾部。"""
        mode = self._policy.mode("file_hint_mode")
        if mode == "off":
            return
        files = self._registry.files
        if files is None:
            return
        if mode == "enforce":
            self._file_hints.retain_visible_hint(session.messages)
        entries = files.snapshot(root=self._registry.root)
        text = self._file_hints.render(entries, edit_intent=bool(self._turn_did_edit))
        if not text:
            return
        payload = {
            "mode": mode,
            "chars": len(text),
            "tokens_est": estimate_tokens(text),
            **self._file_hints.hint_payload(entries),
        }
        if mode == "observe":
            session.record_telemetry("harness/file_hint", {**payload, "emitted": False})
            return
        session.append_message({"role": "user", "content": f"[文件状态提示]\n{text}"})
        session.record_telemetry("harness/file_hint", {**payload, "emitted": True})

    def _sync_permission_notice(self, session: Session) -> None:
        """权限相对上次通报值变化时，在对话末尾幂等追加完整权限变更通知。"""
        current = session.permission
        key = current.notice_key()
        if session.notified_permission is None or session.notified_permission == key:
            return
        available_tools = _available_tools_for(session, self._registry)
        shell = available_tools is None or "run_command" in available_tools
        detail = permission_prompt_text(
            current,
            _sandbox_backend_for(session, self._registry),
            shell=shell,
        )
        text = (
            f"[系统权限变更] 我已把本会话权限切换为 {current.preset_name}"
            f"（sandbox={current.sandbox.value}, approval={current.approval.value}），"
            "立即生效；系统提示词里关于沙箱与审批模式的说明以以下内容为准：\n"
            f"{detail}"
        )
        session.append_message({"role": "user", "content": f"[系统通知] {text}"})
        session.record_permission_notified(current)
        session.record_telemetry(
            "turn/permission_notice",
            {
                "step": self._current_step,
                "sandbox": key[0],
                "approval": key[1],
                "preset": current.preset_name,
                "chars": len(text),
            },
        )
        self._on_notice(f"已向模型通报权限变更：{current.describe()}")

    async def _prepare_round_prompt_and_tools(
        self,
        session: Session,
    ) -> tuple[str, list[ChatCompletionToolParam], bool, str | None]:
        """准备本轮的 spill 目录、系统提示词、动态通知、工具集与上下文快照。"""
        if session.depth == 0 and session.path is not None:
            # 长命令输出留底到主会话目录；子代理共用注册表，ref 在整棵委派树内通用
            self._registry.context = replace(
                self._registry.context, spill_dir=session_spill_dir(session.path)
            )
        # 系统提示词不存进会话文件：首轮冻结四份快照后跨轮复用，避免破坏前缀缓存
        can_delegate = self._branch_role_kind == "trunk" and session.depth < self._max_branch_depth
        expert_note = self._features.expert_note() if can_delegate else None
        system_prompt = await self._build_round_system_prompt(
            session,
            can_delegate=can_delegate,
            expert_note=expert_note,
            include_tail=True,
        )
        # 权限、项目指令和人设变化都以追加通知进入末尾，不重写 system_prompt
        self._sync_permission_notice(session)
        await self._sync_instructions_notice(session)
        self._sync_persona_notice(session)
        tools = self._turn_tools(session)
        self._emit_context_snapshot(session, system_prompt, tools)
        return system_prompt, tools, can_delegate, expert_note

    async def _run_round(
        self,
        session: Session,
        question: str,
        *,
        attachments: Sequence[Attachment] = (),
        request_id: str = "",
        is_user_turn: bool = True,
        user_prompt: str | None = None,
    ) -> tuple[str, int]:
        """运行一轮完整的工具循环，返回 (最终文本, 本轮执行过的工具调用数)。"""
        self._emit_status(StatusPhase.THINKING, "")
        self._emit_activity(StatusActivity.THINKING, "")
        (
            system_prompt,
            tools,
            can_delegate,
            expert_note,
        ) = await self._prepare_round_prompt_and_tools(session)
        notified_trim = False  # 上下文裁剪提示只打印一次
        notified_vision_drop = False  # 不支持识图时的图片降级提示只打印一次
        notified_usage_missing = False  # 用量缺失提示只打印一次
        auto_compact_disabled = False  # 本回合自动压缩失败/无进展后不再重试
        early_compact_failed = False  # 本回合提前压缩已失败，不再反复尝试
        auto_compact_count = 0  # 本回合成功触发自动压缩的次数（用于子代理防空转检测）
        did_write = False  # 本回合是否已成功写入/编辑过文件
        can_write_files = (
            self._registry.get("write_file") is not None
            or self._registry.get("edit_file") is not None
            or self._registry.get("multi_edit") is not None
        )
        last_prompt_tokens: int | None = None  # 上一轮服务端返回的真实输入 token 数
        last_prompt_msg_count = 0  # 上一轮发送请求时 session.messages 的长度
        self._context_pipeline.select_scope(
            session.id,
            str(getattr(self._llm, "model_name", "") or self._model or session.model or ""),
            str(getattr(self._llm, "provider_id", "") or ""),
            str(getattr(self._llm, "api_kind", "") or ""),
        )
        tool_call_count = 0  # 本轮实际处理过的工具调用数（无工具回合不自动续跑）
        structured_attempts = 0  # 结构化输出已尝试次数（最终回答校验失败时重试）
        truncation_retries = 0  # 连续因 finish_reason=length 截断后的恢复重试次数
        max_truncation_retries = 2
        repeats = RepeatGuard()  # 相同调用反复出现时提醒/止损
        delegated_in_turn = False  # 本回合是否已派出子代理或切入蜂群
        ssh_hosts_in_turn: set[str] = set()  # 本回合串行接触过的 SSH 目标
        ssh_calls_in_turn = 0  # 本回合累计 ssh_exec 调用次数
        parallel_nudge_sent = False  # 轻量并行提醒每回合最多提示一次
        todo_only_nudge_sent = False  # 单独 todo_write 效率提醒每回合最多提示一次

        self._approval.begin_turn()  # 本轮内才允许发起审批
        self._asks_in_turn = 0  # 每回合重置提问次数上限
        if self._ask is not None:
            self._ask.begin_turn()
        prev_round_request_id = self._active_request_id
        effective_request_id = (
            request_id
            or prev_round_request_id
            or f"turn-{id(session)}-{self._turn_seq}-{time.monotonic_ns()}"
        )
        self._active_request_id = effective_request_id
        from xsgent.agent.freeze import CURRENT_FREEZE_SESSION_ID

        freeze_ctx_token = CURRENT_FREEZE_SESSION_ID.set(session.id)
        try:
            # 把用户这次的问题（或目标/续跑指令）记入会话历史（同时落盘）；有附件时按多模态结构保存
            session.append_message(
                cast(
                    "ChatCompletionMessageParam",
                    {"role": "user", "content": build_user_content(question, attachments)},
                )
            )
            # range(n) 产生 n 个轮次编号；这里最多循环 max_turns 次
            self._turns_used = 0
            for _ in range(self._max_turns):
                from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY

                freeze_ctl = DEFAULT_FREEZE_REGISTRY.get(session.id)
                if freeze_ctl is not None and freeze_ctl.is_frozen:
                    await freeze_ctl.wait_if_frozen()
                self._inject_interjections(session)
                if session.store is not None:
                    # 长回合中途活跃文件过大时强制封存（尝试独占锁，忙则跳过）
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(session.store.seal_if_massive, session.id)
                # 历史接近预算时先把较早对话压成交接摘要（保留最近原文），
                # 避免直接在请求里丢掉较早轮次；失败则退回下面的请求裁剪。
                delta_tokens = (
                    estimate_messages_tokens(session.messages[last_prompt_msg_count:])
                    if last_prompt_tokens is not None
                    else 0
                )
                if (
                    self._auto_compact
                    and not auto_compact_disabled
                    and needs_auto_compaction(
                        session,
                        system_prompt,
                        self._max_context_tokens,
                        observed_prompt_tokens=last_prompt_tokens,
                        delta_tokens=delta_tokens,
                        soft_limit=self._context_soft_limit,
                    )
                ):
                    self._emit_status(StatusPhase.COMPACTING, "")
                    self._emit_activity(StatusActivity.COMPACTING, "")
                    compact_started = time.monotonic()
                    est_total = (
                        last_prompt_tokens + max(0, delta_tokens)
                        if last_prompt_tokens is not None and last_prompt_tokens > 0
                        else estimate_messages_tokens(
                            [
                                cast(
                                    "ChatCompletionMessageParam",
                                    {"role": "system", "content": system_prompt},
                                ),
                                *session.messages,
                            ]
                        )
                    )
                    early_compact = est_total < auto_compact_threshold(self._max_context_tokens)
                    if early_compact and early_compact_failed:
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
                    else:
                        try:
                            compacted = await compact_session(
                                self._compact_llm,
                                session,
                                max_context_tokens=self._max_context_tokens,
                                keep_tokens=self._compact_keep_tokens,
                                calibration_ratio=self._context_pipeline.calibration_ratio,
                                trigger="auto",
                                skip_low_yield=early_compact,
                            )
                        except CompactionError as exc:
                            if early_compact:
                                early_compact_failed = True
                            else:
                                auto_compact_disabled = True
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
                            self._on_notice(f"自动压缩上下文失败，继续使用请求裁剪：{exc}")
                        else:
                            if compacted is None:
                                if not early_compact:
                                    auto_compact_disabled = True
                                session.record_telemetry(
                                    "compaction/decided",
                                    {
                                        "outcome": "skipped",
                                        "reason": "low_yield"
                                        if early_compact
                                        else "nothing_to_compact",
                                        "tokens_before": est_total,
                                        "tokens_after": None,
                                        "summary_chars": None,
                                    },
                                )
                            else:
                                if self._active_turn is not None:
                                    self._active_turn.compactions += 1
                                self._workspace.clear_read_cache()
                                self._file_hints.reset()
                                last_prompt_tokens = None
                                last_prompt_msg_count = 0
                                auto_compact_count += 1
                                # 压缩已重置冻结快照：立即重新采集并重拼系统提示词，补发快照
                                system_prompt = await self._build_round_system_prompt(
                                    session,
                                    can_delegate=can_delegate,
                                    expert_note=expert_note,
                                    include_tail=True,
                                )
                                tools = self._turn_tools(session)
                                self._emit_context_snapshot(session, system_prompt, tools)
                                tokens_after = estimate_messages_tokens(
                                    [
                                        cast(
                                            "ChatCompletionMessageParam",
                                            {"role": "system", "content": system_prompt},
                                        ),
                                        *session.messages,
                                    ]
                                )
                                session.record_telemetry(
                                    "compaction/decided",
                                    {
                                        "outcome": "done",
                                        "reason": "early_boundary"
                                        if early_compact
                                        else "auto_threshold",
                                        "tokens_before": est_total,
                                        "tokens_after": tokens_after,
                                        "summary_chars": compacted.summary_chars,
                                    },
                                )
                                self._on_notice(
                                    "上下文接近预算：已将较早的 "
                                    f"{compacted.summarized_messages} 条消息压缩为交接摘要"
                                    f"（{compacted.summary_chars} 字符），"
                                    f"保留最近 {compacted.kept_messages} 条消息原文。"
                                )
                                if (
                                    session.depth > 0
                                    and can_write_files
                                    and not did_write
                                    and auto_compact_count >= MAX_SUBAGENT_STALL_COMPACTIONS
                                ):
                                    raise AgentError(
                                        f"SUBAGENT_COMPACTION_STALL：子代理连续自动压缩 "
                                        f"{auto_compact_count} 次仍未产生任何文件改动，"
                                        "疑似任务范围过大或上下文不足，已提前停止；请把任务拆小后重试。",
                                        status=TurnStatus.COMPACTION_STALL,
                                        error_code="SUBAGENT_COMPACTION_STALL",
                                    )
                        finally:
                            if self._active_turn is not None:
                                self._active_turn.add_harness(
                                    "compaction", ms_since(compact_started)
                                )

                # 压缩结束或无需压缩：下一轮模型请求前回到“思考中”
                self._emit_status(StatusPhase.THINKING, "")
                self._emit_activity(StatusActivity.THINKING, "")

                # 按上下文预算构造本次请求的消息；历史完整保留在 session 里，只裁剪请求视图
                ctx_started = time.monotonic()
                self._sync_file_state_hint(session)
                # 配置是裁剪目标；仅对目录确认的真实窗口实施估算后的硬保护，避免
                # 估算器偏差把未知窗口上的请求误拒绝。Schema 和输出额度也占窗口。
                model_window = getattr(self._llm, "context_window", None)
                known_window = (
                    model_window if isinstance(model_window, int) and model_window > 0 else None
                )
                reserve_tokens = (
                    int(getattr(self._llm, "output_token_reserve", 1024))
                    if known_window is not None
                    else 0
                )
                trimmed = self._context_pipeline.assemble(
                    system_prompt,
                    session.messages,
                    max_tokens=min(self._max_context_tokens, known_window)
                    if known_window is not None
                    else self._max_context_tokens,
                    reserve_tokens=reserve_tokens,
                    tool_schema_tokens=self._tools_meta(tools)[2],
                    supports_vision=self._supports_vision,
                    model_name=self._model or session.model or "",
                )
                request_messages = trimmed.messages
                if trimmed.budget_exceeded:
                    if known_window is not None and trimmed.estimated_tokens > known_window:
                        raise AgentError(
                            f"上下文估算 {trimmed.estimated_tokens} Token（含工具及输出预留）"
                            f"超过模型窗口 {known_window}；不可裁剪内容已保留，"
                            "请缩小输入或更换模型。",
                            error_code="CONTEXT_BUDGET_EXCEEDED",
                        )
                    if not notified_trim:
                        self._on_notice(
                            "不可裁剪的上下文超过配置目标，保留原文；当前预算非硬窗口。"
                        )
                if trimmed.dropped_images and not notified_vision_drop:
                    target = self._model or session.model or "当前模型"
                    self._on_notice(
                        f"模型 {target} 不支持识图，本次请求已将 {trimmed.dropped_images} 张图片"
                        "降级为文字占位（可用 /model 切换到支持识图的模型）。"
                    )
                    notified_vision_drop = True
                if self._active_turn is not None:
                    self._active_turn.add_harness("context_assembly", ms_since(ctx_started))
                hard_trimmed = trimmed.hard_trimmed
                was_trimmed = trimmed.was_trimmed
                if hard_trimmed:
                    self._workspace.clear_read_cache()
                    if self._policy.mode("file_hint_mode") == "enforce":
                        self._file_hints.retain_visible_hint(request_messages)
                elif trimmed.compacted_tool_call_ids:
                    self._workspace.evict_call_ids(trimmed.compacted_tool_call_ids)
                if hard_trimmed and not notified_trim:
                    self._on_notice(
                        "上下文接近预算：省略了 "
                        f"{trimmed.dropped_turns} 个较早轮次，缩短了 "
                        f"{trimmed.shortened_tool_messages} 条工具输出，丢弃了 "
                        f"{trimmed.dropped_messages} 条较早消息。"
                    )
                    notified_trim = True

                # 请求模型并收齐这一轮结果（同时拿到这一轮的 Token 用量与耗时采样）
                self._current_step += 1
                prev_hashes = list(stats_for(session).prompt_hashes)
                cache_note = stats_for(session).record_prompt(system_prompt, tools)
                curr_hashes = list(stats_for(session).prompt_hashes)
                changed_sections = (
                    [
                        title
                        for idx, (title, digest) in enumerate(curr_hashes)
                        if idx >= len(prev_hashes) or prev_hashes[idx] != (title, digest)
                    ]
                    if prev_hashes
                    else []
                )
                if prev_hashes and len(prev_hashes) > len(curr_hashes):
                    changed_sections.append("（末尾段被移除）")
                if cache_note is not None:
                    _log.info("前缀缓存变化 session=%s %s", session.id, cache_note)
                sent_msg_count = len(session.messages)
                trimmed_info = {
                    "dropped_turns": trimmed.dropped_turns,
                    "shortened_tools": trimmed.shortened_tool_messages,
                    "dropped_messages": trimmed.dropped_messages,
                }
                try:
                    turn, usage = await self._collect_turn(
                        request_messages,
                        tools,
                        session_id=session.id,
                        session=session,
                        step=self._current_step,
                        trimmed_info=trimmed_info,
                        prefix_changed=bool(cache_note),
                        prefix_changed_sections=changed_sections,
                    )
                except _HardSteerInterrupt:
                    # 未落盘任何 assistant/tool 消息：协议完整无撕裂，立即回到顶部注入 hard 信封重算
                    self._on_notice("收到硬转向指令，已中止当前生成并在下一步重新推演。")
                    self._emit_status(StatusPhase.THINKING, "")
                    self._emit_activity(StatusActivity.THINKING, "")
                    continue

                if usage is not None:
                    call_timings = self._last_call_timings
                    session.record_usage(
                        usage,
                        duration_ms=call_timings.get("duration_ms"),
                        ttft_ms=call_timings.get("ttft_ms"),
                        generation_ms=call_timings.get("stream_gen_ms"),
                        model=getattr(self._llm, "model_name", None)
                        or self._model
                        or session.model,
                        purpose="subagent" if session.depth > 0 else "main",
                    )  # 累加到会话并写入带耗时/速率的 usage 事件
                    self._on_usage(usage, session.usage)  # 打印本轮/累计用量
                    # 裁剪后的消息也有准确的实际请求估算，可用于校准；
                    # 只是不能用裁剪后的用量推断未裁剪完整历史。
                    est_up = call_timings.get("estimated_prompt_tokens")
                    if est_up and est_up > 0 and usage.prompt_tokens > 0:
                        self._context_pipeline.observe_usage(est_up, usage.prompt_tokens)
                    if not was_trimmed and usage.prompt_tokens > 0:
                        last_prompt_tokens = usage.prompt_tokens
                        last_prompt_msg_count = sent_msg_count
                    else:
                        last_prompt_tokens = None
                        last_prompt_msg_count = 0
                else:
                    last_prompt_tokens = None
                    last_prompt_msg_count = 0
                    if not notified_usage_missing:
                        self._on_notice("服务端没有返回 Token 用量。")
                        notified_usage_missing = True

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

                finish_reason = self._last_finish_reason
                if not turn.tool_calls:  # 没有工具调用 = 模型给出了最终回答
                    if finish_reason == "length":
                        kind = "structured" if self._output_schema is not None else "text"
                        session.record_telemetry(
                            "llm/truncation_detected",
                            {
                                "step": self._current_step,
                                "kind": kind,
                                "attempt": truncation_retries + 1,
                            },
                        )
                        if self._output_schema is None:
                            truncation_retries += 1
                            if truncation_retries <= max_truncation_retries:
                                self._on_notice(
                                    f"模型输出因长度上限截断，正在尝试续写"
                                    f"（{truncation_retries}/{max_truncation_retries}）。"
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
                                continue
                            raise AgentError(
                                f"模型输出在 {max_truncation_retries} 次续写后仍被长度上限截断，"
                                "回答不完整。"
                            )
                    else:
                        truncation_retries = 0
                    # 回合收尾守卫：若仍有在飞异步网页任务，等待其结算并继续下一拍注入结果
                    if self._web_async is not None and self._web_async.has_inflight():
                        self._on_notice("尚有后台网页任务未完成，等待结果回注后继续收尾。")
                        self._emit_status(StatusPhase.THINKING, "等待后台网页结果")
                        await self._web_async.wait_all()
                        continue
                    if self._output_schema is None:
                        return turn.content, tool_call_count  # 结束本轮，把最终文本交给调用方
                    structured_attempts += 1
                    _, errors = parse_structured_text(turn.content, self._output_schema)
                    if not errors:
                        return turn.content, tool_call_count
                    if structured_attempts >= self._structured_max_attempts:
                        raise AgentError(
                            f"结构化输出在 {structured_attempts} 次尝试后仍不合法：{errors[0]}",
                            status=TurnStatus.STRUCTURED_FAILED,
                            error_code="STRUCTURED_FAILED",
                        )
                    self._on_notice(
                        f"结构化输出校验失败（第 {structured_attempts} 次）："
                        f"{errors[0]}，让模型修正。"
                    )
                    session.append_message({"role": "user", "content": repair_message(errors)})
                    continue

                if finish_reason == "length":
                    truncation_retries += 1
                    session.record_telemetry(
                        "llm/truncation_detected",
                        {
                            "step": self._current_step,
                            "kind": "tool_call",
                            "attempt": truncation_retries,
                            "tool_count": len(turn.tool_calls),
                        },
                    )
                    if truncation_retries <= max_truncation_retries:
                        self._on_notice(
                            f"工具调用因输出长度上限被截断，已跳过执行并要求重新生成"
                            f"（{truncation_retries}/{max_truncation_retries}）。"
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
                        continue
                    raise AgentError(
                        "工具调用因输出长度上限连续被截断，已中止以避免执行不完整调用。"
                    )
                truncation_retries = 0

                calls = turn.tool_calls
                if self._visible_registry is not self._registry:
                    resolved_calls: list[ToolCall] = []
                    for call in calls:
                        resolved, disc = resolve_mcp_call_with_meta(self._registry, call)
                        if disc is not None:
                            self._pending_discovery[resolved.id] = disc
                        resolved_calls.append(resolved)
                    calls = resolved_calls
                tool_call_count += len(calls)
                from xsgent.agent.tools import bind_user_prompt, bind_web_async, bind_web_digest
                from xsgent.agent.web_async import WebAsyncContext
                from xsgent.agent.web_digest import WebDigestRuntime

                bound_prompt = (
                    (user_prompt if user_prompt is not None else question)
                    if session.depth == 0 and is_user_turn
                    else None
                )

                def _on_web_digest_usage(
                    usage: TokenUsage, model_name: str | None, latency_ms: int
                ) -> None:
                    session.record_usage(
                        usage,
                        duration_ms=latency_ms,
                        model=(
                            model_name or self._web_digest_model or self._model or session.model
                        ),
                        purpose="web_digest",
                    )
                    self._on_usage(usage, session.usage)

                digest_runtime = WebDigestRuntime(
                    llm=self._web_digest_llm,
                    model=self._web_digest_model or self._model or session.model,
                    on_usage=_on_web_digest_usage,
                )
                async_ctx = WebAsyncContext(
                    manager=self._get_web_async(),
                    request_id=effective_request_id,
                    owner_branch_id=self._branch_id,
                )
                with (
                    bind_user_prompt(bound_prompt),
                    bind_web_digest(digest_runtime),
                    bind_web_async(async_ctx),
                ):
                    results = await self._run_tool_batch(calls, session, repeats)
                if any(call.name == BRANCH_SPAWN_TOOL for call in calls):
                    delegated_in_turn = True
                nudge = ""
                if can_delegate and not delegated_in_turn and not parallel_nudge_sent:
                    for call, result in zip(calls, results, strict=True):
                        if call.name == "ssh_exec" and result.ok:
                            ssh_calls_in_turn += 1
                            try:
                                parsed_args = json.loads(call.arguments or "{}")
                                host = str(parsed_args.get("host") or "").strip()
                            except ValueError:
                                host = ""
                            if host:
                                ssh_hosts_in_turn.add(host)
                    pending_todos = sum(1 for item in session.todos if item.status == "pending")
                    if any(call.name == "todo_write" for call in calls) and pending_todos >= 3:
                        nudge = (
                            f"\n\n[并行提示] 清单当前有 {pending_todos} 项待办：独立只读取证或"
                            "互不重叠的修改可同轮并发调用 `branch_spawn(wait=false, ...)`"
                            "（选对应 `role`）；依赖项传 `depends_on`，关键线索用 `signal_emit`。"
                        )
                        if len(calls) == 1:
                            nudge += "（请把 `todo_write` 与实际工具调用同批发出，勿单独占一轮。）"
                            todo_only_nudge_sent = True
                    elif len(ssh_hosts_in_turn) >= 2 or ssh_calls_in_turn >= 3:
                        nudge = (
                            "\n\n[并行提示] 本回合已多次执行远端 `ssh_exec`：若涉及多台主机或"
                            '多条独立排查假设，请同轮并发派发 `branch_spawn(role="sys-triage", '
                            "wait=false)` 隔离采样并通过 `signal_emit` 同步关键证据。"
                        )
                todo_only_nudge = ""
                if (
                    not nudge
                    and not todo_only_nudge_sent
                    and len(calls) == 1
                    and calls[0].name == "todo_write"
                    and results[0].ok
                ):
                    todo_only_nudge = (
                        "\n\n[效率提示] 下次创建或更新 `todo_write` 时，请与首批/下一步实际"
                        "读取、搜索、编辑或验证工具同批发出，避免单独占一轮往返。"
                    )
                    todo_only_nudge_sent = True
                for idx, (call, result) in enumerate(zip(calls, results, strict=True)):
                    if (
                        call.name
                        in (
                            "write_file",
                            "edit_file",
                            "multi_edit",
                        )
                        and result.ok
                    ):
                        did_write = True
                    content = result.output
                    if nudge and idx == len(results) - 1:
                        content += nudge
                        parallel_nudge_sent = True
                    elif todo_only_nudge and idx == len(results) - 1:
                        content += todo_only_nudge
                    # 工具结果作为 role=tool 的消息追加，tool_call_id 用来和上面的调用对应
                    session.append_message(
                        {"role": "tool", "tool_call_id": call.id, "content": content}
                    )
                    self._record_branch_receipt(call, content)
                stuck = next(
                    (
                        call
                        for call, result in zip(calls, results, strict=True)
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
                # 工具批次结束，下一轮模型请求前回到“思考中”
                self._emit_status(StatusPhase.THINKING, "")
                self._emit_activity(StatusActivity.THINKING, "")

            # 循环跑满 max_turns 仍未得到最终回答：停下来并明确报错
            raise AgentError(
                f"已达到单回合最大模型请求次数 {self._max_turns}，停止执行；"
                "发一条消息（例如“继续”）即可接着做，或在配置里调大 max_turns。",
                status=TurnStatus.MAX_TURNS,
                error_code="MAX_TURNS",
            )
        finally:
            if self._web_async is not None:
                with contextlib.suppress(Exception):
                    await self._web_async.aclose()
            CURRENT_FREEZE_SESSION_ID.reset(freeze_ctx_token)
            self._active_request_id = prev_round_request_id
            self._approval.end_turn()  # 本轮结束，关闭审批窗口
            if self._ask is not None:
                self._ask.end_turn()

    @staticmethod
    def _goal_round_fingerprint(round_messages: Sequence[Any]) -> str:
        """计算本轮工具调用与输出的确定性指纹（委托给 `goal.goal_round_fingerprint`）。"""
        from xsgent.agent.goal import goal_round_fingerprint

        return goal_round_fingerprint(round_messages)

    async def _check_goal(self, session: Session, command: str) -> Any:
        """确定性验收（H10.3）：在当前沙箱策略下跑检查命令，退出码 0 且无掩盖失败才达成。"""
        from xsgent.agent.goal import GoalEvaluation
        from xsgent.agent.tools import CURRENT_TELEMETRY

        policy = self._security.build_sandbox_policy(
            mode=session.permission.sandbox,
            session=session,
        )
        args_json = json.dumps({"command": command})
        meta = ToolExecMeta()
        cmd = meta.ensure_cmd(command)
        cmd.is_verify = True
        self._on_notice(f"运行验收命令：{command}")
        started = time.monotonic()
        tok = CURRENT_TELEMETRY.set(meta)
        try:
            output = await self._registry.execute("run_command", args_json, policy=policy)
        except ToolError as exc:
            output = f"错误：{exc}"
            if meta.status is ToolStatus.OK:
                meta.status, meta.reason_code = classify_tool_error_text("run_command", output)
                meta.error_kind = classify_error(exc).value
        finally:
            CURRENT_TELEMETRY.reset(tok)
        elapsed_ms = ms_since(started)
        match = re.search(r"退出码：(-?\d+)", output)
        code = int(match.group(1)) if match else None
        if code is not None and cmd.exit_code is None:
            cmd.exit_code = code
        masked_failure: str | None = None
        if code == 0:
            masked_failure = cmd.masked_failure or detect_masked_verify_failure(command, output)
            if masked_failure is not None:
                cmd.masked_failure = masked_failure
                meta.status = ToolStatus.FAILED
                meta.reason_code = ReasonCode.NONZERO_EXIT
        elif meta.status is ToolStatus.OK:
            meta.status = ToolStatus.FAILED
            meta.reason_code = ReasonCode.NONZERO_EXIT
        self._last_goal_masked_failure = masked_failure
        call_id = f"goal_check_{(session.goal.rounds + 1) if session.goal else 1}"
        fake_call = ToolCall(id=call_id, name="run_command", arguments=args_json)
        self._emit_tool_telemetry(
            session,
            fake_call,
            meta,
            output,
            activity_key="verifying",
            batch_id=new_batch_id(self._current_step, 0),
            batch_size=1,
            repeat_count=1,
            duration_ms=elapsed_ms,
            exec_ms=elapsed_ms,
            pre_hook_ms=0,
            post_hook_ms=0,
        )
        if code == 0 and masked_failure is None:
            return GoalEvaluation(Verdict.MET, f"验收命令 `{command}` 通过（退出码 0）")
        if masked_failure is not None:
            return GoalEvaluation(
                Verdict.NOT_MET,
                f"验收命令 `{command}` 退出码为 0，但输出检测到验证失败（可能被管道掩盖）："
                f"{masked_failure}",
            )
        tail = output[-1500:]
        return GoalEvaluation(
            Verdict.NOT_MET,
            f"验收命令 `{command}` 未通过（退出码 {code}）。输出末尾：\n{tail}",
        )

    def _expert_prompt(self, spec: ExpertSpec, *, session: Session | None = None) -> str:
        """专家的角色设定 + 默认 skill 正文，追加到子代理系统提示词并记录 skill/used。"""
        parts = [f"\n\n# Role: {spec.title}\n{spec.persona or spec.description}"]
        loader = self._features.skill_loader
        for name in spec.skills:
            body = loader(name) if loader is not None else None
            if body:
                parts.append(f"\n\n# Skill: {name}\n{body}")
                if session is not None:
                    session.record_telemetry(
                        "skill/used",
                        {
                            "skill_name": name,
                            "source": "expert",
                            "channel": "expert_auto",
                            "agent": spec.name,
                            "body_chars": len(body),
                            "ok": True,
                            "error": None,
                        },
                    )
        return "".join(parts)

    async def _close_worktree(
        self, worktree: Any, label: str, description: str
    ) -> tuple[str, dict[str, Any] | None]:
        """子代理结束：用 WorktreeStore.finish 提交改动或回收空树，返回 (结构化提示, 遥测摘要)。"""
        wt_id = worktree.id if isinstance(worktree, WorktreeRecord) else worktree.path.name
        try:
            rec = await asyncio.to_thread(
                self._worktree_store.finish,
                wt_id,
                f"xsgent {label}: {description}",
                auto_discard_empty=True,
            )
        except (WorktreeError, OSError) as exc:
            return f"\n\n[worktree] 提交 {wt_id} 失败：{exc}", None
        summary: dict[str, Any] = {
            "id": rec.id,
            "branch": rec.branch,
            "state": rec.state,
            "changed_files": len(rec.changed_files),
            "out_of_scope_files": list(rec.out_of_scope_files),
            "merged": rec.state == "merged",
            "conflict": rec.state == "conflict",
            "empty_discarded": rec.state == "discarded",
        }
        if rec.state == "discarded":
            return f"\n\n[worktree] {rec.id} 没有改动文件，已自动回收。", summary
        oos_note = (
            f"\n⚠ 越界文件：{', '.join(rec.out_of_scope_files)}" if rec.out_of_scope_files else ""
        )
        note = (
            f"\n\n[worktree] 改动已提交：worktree_id={rec.id}"
            f"（分支 {rec.branch}，未合入主工作区）\n"
            f"{rec.diff_stat}{oos_note}\n"
            f'审阅：worktree_diff(worktree_id="{rec.id}") · '
            f'状态/重叠：worktree_status(worktree_id="{rec.id}") · '
            f'合并：worktree_apply(worktree_id="{rec.id}", check_only=true)'
        )
        return note, summary

    async def _checkpoint(self, session: Session, question: str) -> None:
        """回合开始前的 git 检查点；失败只记日志，不影响回合。"""
        from xsgent.agent.git_state import create_checkpoint

        index = len(session.checkpoints) + 1
        try:
            if self._registry.remote is not None:
                checkpoint = await self._remote_checkpoint(session.id, index, question)
            else:
                checkpoint = await asyncio.to_thread(
                    create_checkpoint, self._registry.root, session.id, index, question
                )
        except Exception as exc:  # 检查点失败（含远端错误）不影响回合
            _log.info("检查点跳过 session=%s：%s", session.id, exc)
            return
        if checkpoint is not None:
            session.record_checkpoint(
                index=index,
                ref=checkpoint.ref,
                commit=checkpoint.commit,
                label=preview(question, 60),
            )

    async def _remote_checkpoint(self, session_id: str, index: int, question: str) -> Any:
        """远程工作区：检查点在远端仓库里创建。"""
        from types import SimpleNamespace

        remote = self._registry.remote
        assert remote is not None
        data = await remote.call(
            "checkpoint",
            {"session_id": session_id, "index": index, "label": question},
        )
        if not isinstance(data, dict):
            return None
        return SimpleNamespace(ref=str(data["ref"]), commit=str(data["commit"]))

    @staticmethod
    def _has_tool_result(session: Session, call_id: str) -> bool:
        for message in reversed(session.messages):
            if message.get("role") == "tool" and message.get("tool_call_id") == call_id:
                content = message.get("content")
                return not (
                    isinstance(content, str)
                    and (
                        "[已滚动压缩较早工具输出" in content
                        or content == "[较早的工具输出已省略，以节省上下文]"
                    )
                )
        return False

    @staticmethod
    def _is_system_permission_interjection(text: str) -> bool:
        return text.startswith("[系统权限变更]") or text.startswith("我已把本会话权限切换为 ")

    def _drain_new_interjections(self) -> None:
        if self._take_interjections is not None:
            items = self._take_interjections()
            if items:
                self._buffered_interjections.extend(items)
        if self._branch_id == "trunk" and self._branch_engine is not None:
            trunk_envs = self._branch_engine.drain_trunk_inbox()
            if trunk_envs:
                self._buffered_interjections.extend(trunk_envs)

    def _is_stale_web_result(self, env: InboxEnvelope) -> bool:
        return (
            env.kind == "web_result"
            and env.request_id is not None
            and bool(self._active_request_id)
            and env.request_id != self._active_request_id
        )

    def _has_pending_user_interjection(self) -> bool:
        self._drain_new_interjections()
        for item in self._buffered_interjections:
            if isinstance(item, InboxEnvelope):
                if item.kind != "system_permission" and not self._is_stale_web_result(item):
                    return True
            elif not self._is_system_permission_interjection(item):
                return True
        return False

    def _inject_interjections(self, session: Session) -> None:
        """把回合中用户新输入的消息或 InboxEnvelope 插到下一次模型请求之前。

        只能插在“工具结果之后、下一次请求之前”：tool_calls 与 tool 结果必须成对相邻。
        """
        self._drain_new_interjections()
        if self._branch_id == "trunk" and self._branch_engine is not None:
            self._branch_engine.acknowledge_user_input()
        if self._hard_steer_event is not None:
            # 原子清空硬转向标志：待消费项已全部进入 _buffered_interjections
            self._hard_steer_event.clear()
        if not self._buffered_interjections:
            return
        pending = self._buffered_interjections
        self._buffered_interjections = []
        for item in pending:
            if isinstance(item, InboxEnvelope):
                env = item
                if self._is_stale_web_result(env):
                    self._on_notice(
                        f"已丢弃过期回合的异步网页结果：{env.sender}（request_id 不匹配）"
                    )
                    session.record_telemetry(
                        "turn/web_result_dropped",
                        {
                            "step": self._current_step,
                            "job_id": env.sender,
                            "envelope_request_id": env.request_id,
                            "active_request_id": self._active_request_id,
                        },
                    )
                    continue
                is_sys_perm = env.kind == "system_permission"
                session.append_message({"role": "user", "content": env.format_for_prompt()})
                if is_sys_perm and session.permission_prompt_snapshot is not None:
                    session.record_permission_notified(session.permission)
                if not is_sys_perm and env.kind != "web_result" and self._active_turn is not None:
                    self._active_turn.interjections += 1
                session.record_telemetry(
                    "turn/interjection",
                    {
                        "step": self._current_step,
                        "chars": len(env.text),
                        "source": env.kind,
                        "urgency": env.urgency,
                        "sender": env.sender,
                        "signal_id": env.signal_id,
                    },
                )
                if self._on_envelope_injected is not None:
                    with contextlib.suppress(Exception):
                        self._on_envelope_injected(env, self._current_step)
                if (
                    self._branch_id == "trunk"
                    and self._branch_engine is not None
                    and (
                        env.signal_id is not None
                        or env.kind
                        in ("branch_signal", "branch_steer", "branch_escalation", "branch_review")
                    )
                ):
                    with contextlib.suppress(Exception):
                        self._branch_engine.record_envelope_injected(
                            "trunk", env, self._current_step
                        )
                self._on_notice(f"已把 {env.kind} 交给模型：{preview(env.text, 60)}")
                continue

            text = item
            is_sys_perm = self._is_system_permission_interjection(text)
            source = "system_permission" if is_sys_perm else "user"
            prefix = "[系统通知]" if is_sys_perm else "[用户在你工作时补充]"
            session.append_message({"role": "user", "content": f"{prefix} {text}"})
            if is_sys_perm and session.permission_prompt_snapshot is not None:
                # 回合中已通过插话通报当前权限，避免下一回合重复追加
                session.record_permission_notified(session.permission)
            if not is_sys_perm and self._active_turn is not None:
                self._active_turn.interjections += 1
            session.record_telemetry(
                "turn/interjection",
                {"step": self._current_step, "chars": len(text), "source": source},
            )
            self._on_notice(f"已把插话交给模型：{preview(text, 60)}")

    def _parallel_safe(self, call: ToolCall) -> bool:
        """只读工具、纯只读 shell 命令与统一分支协作工具可以和相邻同类调用并发执行。"""
        if call.name == SLEEP_TOOL_NAME:
            return False
        if call.name in (
            BRANCH_SPAWN_TOOL,
            BRANCH_LIST_TOOL,
            BRANCH_LOGS_TOOL,
            FACTS_READ_TOOL,
            SIGNAL_EMIT_TOOL,
            "worktree_list",
            "worktree_status",
            "worktree_diff",
        ):
            return True
        if call.name == SCHEDULE_TOOL_NAME:
            try:
                payload = json.loads(call.arguments or "{}")
            except json.JSONDecodeError:
                return False
            return isinstance(payload, dict) and str(payload.get("action", "")).lower() == "list"
        if call.name == "run_command":
            return self._is_parallel_safe_command(call.arguments)
        tool = self._registry.get(call.name) or self._visible_registry.get(call.name)
        return tool is not None and tool.read_only

    @staticmethod
    def _is_parallel_safe_command(arguments: str) -> bool:
        """非后台、无升权且严格无写入副作用的 run_command 可自动并发执行。"""
        try:
            payload = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            return False
        if not isinstance(payload, dict):
            return False
        if payload.get("background") or payload.get("sandbox_permissions"):
            return False
        command = payload.get("command")
        if not isinstance(command, str):
            return False
        from xsgent.agent.output_filter import is_read_only_shell_command

        return is_read_only_shell_command(command)

    def _warn_overlapping_subagent_scopes(self, calls: Sequence[ToolCall]) -> None:
        """同批并发多个非 worktree 子代理且 write_scopes 重叠时给出可见提示。"""
        shared: list[tuple[str, list[str]]] = []
        for call in calls:
            if call.name != BRANCH_SPAWN_TOOL:
                continue
            try:
                payload = json.loads(call.arguments or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict) or payload.get("isolation") == "worktree":
                continue
            raw_scopes = payload.get("write_scopes")
            if isinstance(raw_scopes, list) and raw_scopes:
                scopes = [str(s).strip().rstrip("/") for s in raw_scopes if str(s).strip()]
                if scopes:
                    shared.append((str(payload.get("description") or call.id), scopes))
        if len(shared) < 2:
            return
        overlaps: list[str] = []
        for i in range(len(shared)):
            name_a, scopes_a = shared[i]
            for j in range(i + 1, len(shared)):
                name_b, scopes_b = shared[j]
                for a in scopes_a:
                    for b in scopes_b:
                        if a == b or a.startswith(b + "/") or b.startswith(a + "/"):
                            overlaps.append(f"「{name_a}」与「{name_b}」（{a} ↔ {b}）")
                            break
        if overlaps:
            self._on_notice(
                "注意：同批并发子代理未使用 worktree 且 write_scopes 重叠："
                + "；".join(overlaps[:3])
            )

    async def _run_tool_batch(
        self, calls: list[ToolCall], session: Session, repeats: RepeatGuard
    ) -> list[ToolResult]:
        """执行同一条回复里的工具调用，按原顺序返回结果。

        相邻的只读调用（read_file / grep / outline / calculate …）和子代理并发执行，
        其余调用（写文件、命令、MCP、todo）按顺序逐个执行（审批也在其中进行）。
        """
        self._spawn_batches.clear()
        sigs = [RepeatGuard._signature(call) for call in calls]
        counts = [repeats.observe(call) for call in calls]
        stuck_sigs = {
            sig for sig, count in zip(sigs, counts, strict=True) if count >= REPEAT_STOP_AT
        }
        semaphore = asyncio.Semaphore(self._max_parallel_tools)
        settlement = ToolBatchSettlement(calls, registry=self._registry)
        notified_results: set[int] = set()

        async def run_one(
            index: int, batch_id: str, batch_size: int
        ) -> tuple[ToolResult, str, int]:
            call = calls[index]
            self._on_tool_call(call)  # 先展示“要调用什么”
            if counts[index] >= REPEAT_WARN_AT and self._active_turn is not None:
                self._active_turn.repeat_warnings += 1
            activity_key = self._activity_bucket(call)
            item_started = time.monotonic()
            exec_ms = 0
            if counts[index] >= REPEAT_STOP_AT or sigs[index] in stuck_sigs:
                stuck_disc = self._pending_discovery.pop(call.id, None)
                # 卡死循环：仅拦截触发重复的调用，保持同批其他正常调用照常执行
                result = (
                    f"{_STUCK_PREFIX}{call.name} 已用相同参数连续调用 {counts[index]} 次，"
                    "xsgent 停止了本回合。"
                )
                stuck_payload: dict[str, Any] = {
                    "step": self._current_step,
                    "batch_id": batch_id,
                    "parallel_batch_size": batch_size,
                    "call_id": call.id,
                    "tool": call.name,
                    "source": "builtin",
                    "activity": activity_key,
                    "status": ToolStatus.BLOCKED.value,
                    "reason_code": ReasonCode.REPEAT_STOP.value,
                    "error_kind": "non_retryable",
                    "duration_ms": 0,
                    "exec_ms": 0,
                    "approval_wait_ms": 0,
                    "ask_wait_ms": 0,
                    "pre_hook_ms": 0,
                    "post_hook_ms": 0,
                    "args_bytes": len(call.arguments),
                    "output_chars": len(result),
                    "repeat_count": counts[index],
                    "dedup_hit": False,
                    "syntax_error_detected": False,
                }
                if stuck_disc is not None:
                    stuck_payload["discovery"] = stuck_disc
                session.record_telemetry("tool/executed", stuck_payload)
                if self._active_turn is not None:
                    self._active_turn.tool_calls += 1
                    self._active_turn.tool_errors += 1
                outcome = ToolResult(
                    status=ToolStatus.BLOCKED,
                    output=result,
                    reason_code=ReasonCode.REPEAT_STOP,
                    next_action="stop",
                )
                settlement.mark_finished(
                    index, result, state=terminal_state_for_status(outcome.status)
                )
            else:
                async with semaphore:  # 限流：同时执行的工具不超过 max_parallel_tools
                    tok_settle = _CURRENT_SETTLEMENT.set((settlement, index))
                    settlement.mark_running(index)
                    try:
                        outcome, exec_ms = await self._execute_tool_with_meta(
                            call,
                            session,
                            batch_id=batch_id,
                            batch_size=batch_size,
                            repeat_count=counts[index],
                        )  # 审批 + 执行
                        result = outcome.output
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # 单点失败不拖垮同批其他工具
                        kind = classify_error(exc)
                        _log.warning(
                            "工具 %s 执行异常（%s）：%s",
                            call.name,
                            kind.value,
                            exc,
                            exc_info=True,
                        )
                        result = (
                            f"错误：工具 {call.name} 执行异常（{kind.value}）："
                            f"{type(exc).__name__}: {exc}"
                        )
                        outcome = ToolResult(
                            status=ToolStatus.FAILED,
                            output=result,
                            reason_code=ReasonCode.TOOL_EXCEPTION,
                            next_action="stop",
                        )
                        exec_ms = ms_since(item_started)
                    finally:
                        _CURRENT_SETTLEMENT.reset(tok_settle)
                if counts[index] >= REPEAT_WARN_AT:
                    result += RepeatGuard.warning(call, counts[index])
                if self._on_step_action is not None:
                    with contextlib.suppress(Exception):
                        self._on_step_action(self._current_step, call.name, call.arguments, result)
                outcome = replace(outcome, output=result)
                settlement.mark_finished(
                    index, result, state=terminal_state_for_status(outcome.status)
                )
            self._on_tool_result(call, result)  # 展示结果
            notified_results.add(index)
            return outcome, activity_key, exec_ms

        results: list[ToolResult] = []
        index = 0
        batch_seq = 0
        try:
            while index < len(calls):
                end = index + 1
                if self._parallel_safe(calls[index]):
                    while end < len(calls) and self._parallel_safe(calls[end]):
                        end += 1
                batch_seq += 1
                batch_id = new_batch_id(self._current_step, batch_seq)
                batch_size = end - index
                for item in calls[index:end]:
                    if item.name == BRANCH_SPAWN_TOOL:
                        self._spawn_batches[item.id] = batch_id
                batch_intervals: list[tuple[float, float]] = []
                batch_ask_intervals: list[tuple[float, float]] = []
                tok_appr = _BATCH_APPROVAL_INTERVALS.set(batch_intervals)
                tok_ask = _BATCH_ASK_INTERVALS.set(batch_ask_intervals)
                batch_started = time.monotonic()
                try:
                    if batch_size > 1:
                        self._warn_overlapping_subagent_scopes(calls[index:end])
                        outcomes = list(
                            await asyncio.gather(
                                *(run_one(i, batch_id, batch_size) for i in range(index, end))
                            )
                        )
                    else:
                        outcomes = [await run_one(index, batch_id, batch_size)]
                finally:
                    _BATCH_APPROVAL_INTERVALS.reset(tok_appr)
                    _BATCH_ASK_INTERVALS.reset(tok_ask)
                    approval_delta = merge_intervals_ms(batch_intervals)
                    ask_delta = merge_intervals_ms(batch_ask_intervals)
                    if self._active_turn is not None and approval_delta:
                        self._active_turn.approval_wait_ms += approval_delta
                    if self._active_turn is not None and ask_delta:
                        self._active_turn.ask_wait_ms += ask_delta
                raw_wall = ms_since(batch_started)
                active_wall = max(0, raw_wall - approval_delta - ask_delta)
                if self._active_turn is not None:
                    self._active_turn.add_tool_batch(
                        active_wall, [(act, ems) for _, act, ems in outcomes]
                    )
                results.extend(res for res, _, _ in outcomes)
                index = end
        except BaseException:
            # 取消或批次级异常：整批按原序结算并落盘，避免悬空 tool_calls 损坏会话历史
            settlement.settle_cancelled()
            for idx, (call, content, _state) in enumerate(settlement.settled_results()):
                if idx not in notified_results:
                    self._on_tool_result(call, content)
                    notified_results.add(idx)
                session.append_message(
                    {"role": "tool", "tool_call_id": call.id, "content": content}
                )
                self._record_branch_receipt(call, content)
            session.record_telemetry("tool/batch_settled", settlement.summary())
            raise
        return results

    def _activity_bucket(self, call: ToolCall) -> str:
        """把工具调用归入设计 0010 的时间分布桶。"""
        tool = self._registry.get(call.name)
        if tool is not None and tool.source.startswith("mcp:"):
            return "mcp"
        activity, _ = activity_for_tool(call.name, call.arguments, root=self._registry.root)
        mapping = {
            StatusActivity.READING: "reading",
            StatusActivity.SEARCHING: "searching",
            StatusActivity.EDITING: "editing",
            StatusActivity.EXECUTING: "executing",
            StatusActivity.VERIFYING: "verifying",
            StatusActivity.DELEGATING: "delegating",
        }
        return mapping.get(activity, "other")

    async def _collect_turn(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam],
        *,
        session_id: str = "",
        session: Session | None = None,
        step: int = 0,
        trimmed_info: dict[str, int] | None = None,
        prefix_changed: bool = False,
        prefix_changed_sections: Sequence[str] = (),
    ) -> tuple[AssistantTurn, TokenUsage | None]:
        """请求一轮模型回复并记录：会话、消息数、首字延迟、思考/生成耗时、用量、工具调用。"""
        started = time.monotonic()
        self._sync_live_effort(session)
        step_effort, enforce_effort = self._maybe_record_effort_policy(session, step)
        budget = ACTIVE_SPEND_BUDGET.get()
        if budget is not None:
            budget.ensure_available()
            if not isinstance(self._llm, LLM):
                budget.price_for(
                    self._model or getattr(self._llm, "model_name", None), self._model_price
                )
        actual_effort = step_effort if enforce_effort else self._reasoning_effort
        gap_key = session.id if session is not None else (session_id or "__default__")
        prev_done_mono = self._last_llm_done_mono.get(gap_key)
        gap_ms = (
            None if prev_done_mono is None else max(0, round((started - prev_done_mono) * 1000))
        )
        protocol = getattr(self._llm, "api_kind", None)
        provider = getattr(self._llm, "provider_id", None)
        agent_tag = self._agent_label or "main"
        model = getattr(self._llm, "model_name", None) or self._model or (session and session.model)
        _log.info(
            "模型请求 session=%s agent=%s model=%s 消息%d条 工具%d个",
            session_id or "-",
            agent_tag,
            model,
            len(messages),
            len(tools),
        )
        # 请求发出前先按估算器给出上行 token（消息 + 工具定义），复用工具缓存避免重复序列化
        up_tokens = estimate_messages_tokens(messages)
        if tools:
            _tools_json, _tools_hash, tools_tokens = self._tools_meta(tools)
            up_tokens += tools_tokens
        self._emit_activity(StatusActivity.THINKING, "")
        self._on_step_start(up_tokens, True)
        timings: dict[str, int | None] = {
            "ttft_ms": None,
            "reasoning_ms": 0,
            "generation_ms": 0,
            "stream_gen_ms": None,
        }
        call_meta: dict[str, Any] = {}
        hard_steer_event = self._hard_steer_event
        try:
            if hard_steer_event is None:
                turn, usage = await self._collect_turn_inner(
                    messages,
                    tools,
                    timings=timings,
                    meta=call_meta,
                    step_effort=step_effort,
                    enforce_effort=enforce_effort,
                )
            elif hard_steer_event.is_set():
                raise _HardSteerInterrupt()
            else:
                llm_task = asyncio.create_task(
                    self._collect_turn_inner(
                        messages,
                        tools,
                        timings=timings,
                        meta=call_meta,
                        step_effort=step_effort,
                        enforce_effort=enforce_effort,
                    )
                )
                steer_task = asyncio.create_task(hard_steer_event.wait())
                try:
                    done, _ = await asyncio.wait(
                        {llm_task, steer_task}, return_when=asyncio.FIRST_COMPLETED
                    )
                    if steer_task in done and hard_steer_event.is_set():
                        if not llm_task.done():
                            llm_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError, Exception):
                                await llm_task
                        else:
                            with contextlib.suppress(asyncio.CancelledError, Exception):
                                llm_task.result()
                        raise _HardSteerInterrupt()
                    if not steer_task.done():
                        steer_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await steer_task
                    turn, usage = llm_task.result()
                except asyncio.CancelledError:
                    for pending_task in (llm_task, steer_task):
                        if not pending_task.done():
                            pending_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError, Exception):
                                await pending_task
                    raise
        except _HardSteerInterrupt:
            done_mono = time.monotonic()
            self._last_llm_done_mono[gap_key] = done_mono
            elapsed_ms = ms_since(started, done_mono)
            if session is not None:
                session.record_telemetry(
                    "llm/call",
                    {
                        "step": step,
                        "purpose": "subagent" if session.depth > 0 else "main",
                        "model": model,
                        "protocol": protocol,
                        "provider": provider,
                        "reasoning_effort": actual_effort,
                        "status": "cancelled",
                        "http_status": None,
                        "error_kind": "hard_steer",
                        "duration_ms": elapsed_ms,
                        "gap_ms": gap_ms,
                        "ttft_ms": timings["ttft_ms"],
                        "reasoning_ms": timings["reasoning_ms"] or 0,
                        "generation_ms": timings["generation_ms"] or 0,
                        "retry_count": 0,
                        "retry_backoff_ms": 0,
                        "param_fallback_count": 0,
                        "retry_reasons": [],
                        "finish_reason": None,
                        "estimated_prompt_tokens": up_tokens,
                        "message_count": len(messages),
                        "tool_schema_count": len(tools),
                        "error": "hard_steer",
                    },
                )
                self._record_llm_attempts(
                    session,
                    step=step,
                    purpose="main",
                    model=model,
                    provider=provider,
                    protocol=protocol,
                )
            raise
        except asyncio.CancelledError:
            done_mono = time.monotonic()
            self._last_llm_done_mono[gap_key] = done_mono
            elapsed_ms = ms_since(started, done_mono)
            retry_count, retry_backoff_ms = self._read_llm_retry_stats(self._llm)
            fb_count, retry_reasons = self._read_llm_fallback_and_reasons(self._llm)
            if session is not None:
                session.record_telemetry(
                    "llm/call",
                    {
                        "step": step,
                        "purpose": "main",
                        "model": model,
                        "protocol": protocol,
                        "provider": provider,
                        "reasoning_effort": actual_effort,
                        "status": "cancelled",
                        "http_status": None,
                        "error_kind": "cancelled",
                        "duration_ms": elapsed_ms,
                        "gap_ms": gap_ms,
                        "ttft_ms": timings["ttft_ms"],
                        "reasoning_ms": timings["reasoning_ms"] or 0,
                        "generation_ms": timings["generation_ms"] or 0,
                        "retry_count": retry_count,
                        "retry_backoff_ms": retry_backoff_ms,
                        "param_fallback_count": fb_count,
                        "retry_reasons": retry_reasons,
                        "finish_reason": None,
                        "estimated_prompt_tokens": up_tokens,
                        "message_count": len(messages),
                        "tool_schema_count": len(tools),
                        "error": "cancelled",
                    },
                )
                self._record_llm_attempts(
                    session,
                    step=step,
                    purpose="main",
                    model=model,
                    provider=provider,
                    protocol=protocol,
                )
            raise
        except Exception as exc:
            done_mono = time.monotonic()
            self._last_llm_done_mono[gap_key] = done_mono
            elapsed_ms = ms_since(started, done_mono)
            retry_count, retry_backoff_ms = self._read_llm_retry_stats(self._llm)
            fb_count, retry_reasons = self._read_llm_fallback_and_reasons(self._llm)
            http_status = getattr(exc, "status_code", None) or getattr(
                exc.__cause__, "status_code", None
            )
            if session is not None:
                session.record_telemetry(
                    "llm/call",
                    {
                        "step": step,
                        "purpose": "main",
                        "model": model,
                        "protocol": protocol,
                        "provider": provider,
                        "reasoning_effort": actual_effort,
                        "status": "error",
                        "http_status": http_status if isinstance(http_status, int) else None,
                        "error_kind": classify_error(exc).value,
                        "duration_ms": elapsed_ms,
                        "gap_ms": gap_ms,
                        "ttft_ms": timings["ttft_ms"],
                        "reasoning_ms": timings["reasoning_ms"] or 0,
                        "generation_ms": timings["generation_ms"] or 0,
                        "retry_count": retry_count,
                        "retry_backoff_ms": retry_backoff_ms,
                        "param_fallback_count": fb_count,
                        "retry_reasons": retry_reasons,
                        "finish_reason": None,
                        "estimated_prompt_tokens": up_tokens,
                        "message_count": len(messages),
                        "tool_schema_count": len(tools),
                        "error": str(exc)[:200],
                    },
                )
                self._record_llm_attempts(
                    session,
                    step=step,
                    purpose="main",
                    model=model,
                    provider=provider,
                    protocol=protocol,
                )
            if self._active_turn is not None:
                self._active_turn.add_llm(
                    duration_ms=elapsed_ms,
                    ttft_ms=timings["ttft_ms"],
                    reasoning_ms=timings["reasoning_ms"] or 0,
                    generation_ms=timings["generation_ms"] or 0,
                    retry_backoff_ms=retry_backoff_ms,
                )
            _log.warning(
                "模型请求失败 session=%s agent=%s 耗时%.2fs：%s",
                session_id or "-",
                agent_tag,
                elapsed_ms / 1000,
                exc,
            )
            raise
        done_mono = time.monotonic()
        self._last_llm_done_mono[gap_key] = done_mono
        elapsed = done_mono - started
        elapsed_ms = max(0, round(elapsed * 1000))
        ttft_ms = timings["ttft_ms"]
        reasoning_ms = timings["reasoning_ms"] or 0
        generation_ms = timings["generation_ms"] or 0
        fallback_count, fallback_backoff = self._read_llm_retry_stats(self._llm)
        fb_fallback_count, fb_reasons = self._read_llm_fallback_and_reasons(self._llm)
        retry_count = int(call_meta.get("retry_count", 0)) or fallback_count
        retry_backoff_ms = int(call_meta.get("retry_backoff_ms", 0)) or fallback_backoff
        param_fallback_count = int(call_meta.get("param_fallback_count", 0)) or fb_fallback_count
        retry_reasons = call_meta.get("retry_reasons") or fb_reasons
        finish_reason = call_meta.get("finish_reason")
        self._last_finish_reason = finish_reason if isinstance(finish_reason, str) else None
        self._last_call_timings = {
            "duration_ms": elapsed_ms,
            "ttft_ms": ttft_ms,
            "stream_gen_ms": timings["stream_gen_ms"],
            "estimated_prompt_tokens": up_tokens,
        }
        if self._active_turn is not None:
            self._active_turn.add_llm(
                duration_ms=elapsed_ms,
                ttft_ms=ttft_ms,
                reasoning_ms=reasoning_ms,
                generation_ms=generation_ms,
                retry_backoff_ms=retry_backoff_ms,
            )
        if session is not None:
            session.record_telemetry(
                "llm/call",
                {
                    "step": step,
                    "purpose": "main",
                    "model": model,
                    "protocol": protocol,
                    "provider": provider,
                    "reasoning_effort": actual_effort,
                    "status": "ok",
                    "http_status": None,
                    "error_kind": None,
                    "duration_ms": elapsed_ms,
                    "gap_ms": gap_ms,
                    "ttft_ms": ttft_ms,
                    "reasoning_ms": reasoning_ms,
                    "generation_ms": generation_ms,
                    "retry_count": retry_count,
                    "retry_backoff_ms": retry_backoff_ms,
                    "param_fallback_count": param_fallback_count,
                    "retry_reasons": list(retry_reasons),
                    "finish_reason": finish_reason,
                    "usage": usage_to_dict(usage),
                    "estimated_prompt_tokens": up_tokens,
                    "context_calibration_ratio": round(self._context_pipeline.calibration_ratio, 4),
                    "context_calibration_samples": self._context_pipeline.calibration_samples,
                    "calibrated_prompt_estimate": self._context_pipeline.calibrated_estimate(
                        up_tokens
                    ),
                    "message_count": len(messages),
                    "tool_schema_count": len(tools),
                    "tool_calls_emitted": [call.name for call in turn.tool_calls],
                    "tool_call_ids": [call.id for call in turn.tool_calls],
                    "request_id": getattr(self._llm, "last_request_id", ""),
                    "context_trimmed": trimmed_info
                    or {"dropped_turns": 0, "shortened_tools": 0, "dropped_messages": 0},
                    "prefix_changed": prefix_changed,
                    "prefix_changed_sections": list(prefix_changed_sections),
                },
            )
        self._record_llm_attempts(
            session,
            step=step,
            purpose="main",
            model=model,
            provider=provider,
            protocol=protocol,
        )
        _log.info(
            "模型回复 session=%s agent=%s 耗时%.2fs 文本%d字 工具调用%s "
            "tokens=%s cached=%s reasoning=%s",
            session_id or "-",
            agent_tag,
            elapsed,
            len(turn.content),
            [call.name for call in turn.tool_calls] or "无",
            usage.total_tokens if usage is not None else "未知",
            usage.cached_tokens if usage is not None else 0,
            usage.reasoning_tokens if usage is not None else 0,
        )
        self._turns_used += 1
        if usage is not None:
            self._on_step_usage(usage, elapsed)
        if budget is not None:
            if not isinstance(self._llm, LLM):
                price = budget.price_for(
                    self._model or getattr(self._llm, "model_name", None), self._model_price
                )
                budget.charge(usage, price)
            self._turn_cost_usd = budget.spent
        return turn, usage

    async def _collect_turn_inner(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam],
        *,
        timings: dict[str, int | None] | None = None,
        meta: dict[str, Any] | None = None,
        step_effort: str | None = None,
        enforce_effort: bool = False,
    ) -> tuple[AssistantTurn, TokenUsage | None]:
        """请求一轮模型回复：文本边收边通过回调输出，最后返回回复和用量。"""
        reducer = TurnStreamReducer(started=time.monotonic())

        # stream_turn 产出两种事件：文本增量、轮次完成
        guard_mode = self._policy.mode("request_guard_mode")
        guard_kwargs: dict[str, Any] = {}
        if guard_mode != "off":
            guard_kwargs["request_mode"] = guard_mode
            guard_kwargs["attempt_budget"] = 2
            if self._policy.request_guard_no_progress_seconds > 0:
                guard_kwargs["no_progress_seconds"] = self._policy.request_guard_no_progress_seconds
            if self._policy.request_guard_absolute_cap_seconds > 0:
                guard_kwargs["absolute_cap_seconds"] = (
                    self._policy.request_guard_absolute_cap_seconds
                )
            provider_fn = self._remaining_budget_provider
            if provider_fn is not None:
                remaining = provider_fn()
                if remaining is not None:
                    guard_kwargs["remaining_seconds"] = remaining
        if enforce_effort or isinstance(self._llm, LLM):
            # 即使调频关闭也显式传入 Agent 的基准档位，避免共享模型池被其他 Agent 改档。
            guard_kwargs["reasoning_effort"] = (
                step_effort if enforce_effort else self._reasoning_effort
            )
        if guard_kwargs:
            import inspect

            try:
                sig = inspect.signature(self._llm.stream_turn)
                has_var_kw = any(
                    param.kind is inspect.Parameter.VAR_KEYWORD for param in sig.parameters.values()
                )
                if not has_var_kw:
                    if enforce_effort and "reasoning_effort" not in sig.parameters:
                        # 兼容未接受无状态 reasoning_effort 入参的旧式客户端/测试桩
                        self._apply_llm_effort(step_effort)
                    guard_kwargs = {k: v for k, v in guard_kwargs.items() if k in sig.parameters}
            except (TypeError, ValueError):
                if enforce_effort:
                    self._apply_llm_effort(step_effort)
                    guard_kwargs.pop("reasoning_effort", None)
        stream = (
            self._llm.stream_turn(messages, tools=tools, **guard_kwargs)
            if guard_kwargs
            else self._llm.stream_turn(messages, tools=tools)
        )
        try:
            async for event in stream:
                effects = reducer.step(event, now=time.monotonic())
                if effects.became_responding:
                    if effects.first_text_latency_s is not None:
                        _log.debug("模型首字延迟 %.2fs", effects.first_text_latency_s)
                    self._emit_status(StatusPhase.RESPONDING, "")
                    self._emit_activity(StatusActivity.RESPONDING, "")
                if effects.down_tokens_update is not None:
                    self._on_step_update(effects.down_tokens_update, True)
                if effects.text_delta is not None:
                    self._on_text(effects.text_delta)  # 交给回调立即打印
                if effects.reasoning_delta is not None:
                    self._on_reasoning(effects.reasoning_delta)
                if effects.completed is not None:
                    done = effects.completed
                    if self._branch_id != "trunk" and self._branch_engine is not None:
                        with contextlib.suppress(BranchControlError):
                            self._branch_engine.trace.model(
                                self._branch_engine.resolve(self._branch_id).snapshot,
                                getattr(self._llm, "model_name", None) or self._model,
                                done.turn.response_model,
                            )
                    if done.turn.reasoning:
                        _log.debug(
                            "模型思考过程 %d 字：%s",
                            len(done.turn.reasoning),
                            preview(done.turn.reasoning, 200),
                        )
        finally:
            close_stream = getattr(stream, "aclose", None)
            if close_stream is not None:
                await close_stream()
        if timings is not None:
            reducer.populate_timings(timings, finished=time.monotonic())
        if reducer.complete is None:  # 正常不应发生：流结束却没有完整结果
            raise AgentError("模型响应意外结束：没有收到完整结果")
        if meta is not None:
            reducer.populate_meta(meta)
        return reducer.complete.turn, reducer.complete.usage

    async def _execute_tool(self, call: ToolCall, session: Session) -> str:
        """执行工具并记录遥测与日志（向后兼容入口）。"""
        result, _ = await self._execute_tool_with_meta(call, session)
        return result.output

    async def _execute_tool_with_meta(
        self,
        call: ToolCall,
        session: Session,
        *,
        batch_id: str = "",
        batch_size: int = 1,
        repeat_count: int = 1,
    ) -> tuple[ToolResult, int]:
        """执行工具并写入结构化 ``tool/executed`` 遥测（精确剥离审批等待与钩子耗时）。"""
        started = time.monotonic()
        _log.info("工具开始 session=%s %s 参数%d字节", session.id, call.name, len(call.arguments))
        _log.debug("工具参数 %s：%s", call.name, call.arguments)
        hooks = None if session.permission.strict_isolation else self._features.hooks
        meta = ToolExecMeta()
        pending_disc = self._pending_discovery.pop(call.id, None)
        if pending_disc is not None:
            meta.discovery = pending_disc
        tool = self._registry.get(call.name)
        if tool is not None:
            meta.source = tool.source
        pre_hook_ms = 0
        post_hook_ms = 0
        activity_key = self._activity_bucket(call)
        try:
            if hooks is not None:
                h_start = time.monotonic()
                decision = await hooks.pre_tool(session.id, call.name, call.arguments)
                pre_hook_ms = self._record_hook_records(
                    session, decision.records, call_id=call.id
                ) or ms_since(h_start)
                if self._active_turn is not None:
                    self._active_turn.add_harness("hooks", pre_hook_ms)
                if decision.block:
                    meta.status = ToolStatus.BLOCKED
                    meta.reason_code = ReasonCode.HOOK_BLOCKED
                    result = f"错误：PreToolUse 钩子拦截了 {call.name}：{decision.text or '未说明'}"
                    outcome = finalize_tool_result(call.name, result, meta)
                    stats_for(session).record_tool(call.name, result, 0.0, status=outcome.status)
                    self._emit_tool_telemetry(
                        session,
                        call,
                        meta,
                        result,
                        activity_key=activity_key,
                        batch_id=batch_id,
                        batch_size=batch_size,
                        repeat_count=repeat_count,
                        duration_ms=ms_since(started),
                        exec_ms=0,
                        pre_hook_ms=pre_hook_ms,
                        post_hook_ms=0,
                        tool_result=outcome,
                    )
                    return outcome, 0
            result = await self._execute_tool_inner(call, session, meta=meta)
            if hooks is not None:
                h_start = time.monotonic()
                after = await hooks.post_tool(session.id, call.name, call.arguments, result)
                post_hook_ms = self._record_hook_records(
                    session, after.records, call_id=call.id
                ) or ms_since(h_start)
                if self._active_turn is not None:
                    self._active_turn.add_harness("hooks", post_hook_ms)
                if after.text:
                    result += f"\n\n[PostToolUse 钩子] {after.text}"
        except asyncio.CancelledError:
            meta.status = ToolStatus.CANCELLED
            meta.reason_code = ReasonCode.CANCELLED
            self._emit_tool_telemetry(
                session,
                call,
                meta,
                "",
                activity_key=activity_key,
                batch_id=batch_id,
                batch_size=batch_size,
                repeat_count=repeat_count,
                duration_ms=ms_since(started),
                exec_ms=max(
                    0,
                    ms_since(started)
                    - meta.approval_wait_ms
                    - meta.ask_wait_ms
                    - meta.review_wait_ms
                    - pre_hook_ms,
                ),
                pre_hook_ms=pre_hook_ms,
                post_hook_ms=post_hook_ms,
            )
            _log.info("工具取消 %s 耗时%.2fs", call.name, time.monotonic() - started)
            raise
        duration_ms = ms_since(started)
        exec_ms = max(
            0,
            duration_ms
            - meta.approval_wait_ms
            - meta.ask_wait_ms
            - meta.review_wait_ms
            - pre_hook_ms
            - post_hook_ms,
        )
        outcome = finalize_tool_result(call.name, result, meta)
        stats_for(session).record_tool(call.name, result, exec_ms / 1000, status=outcome.status)
        self._detect_direct_skill_read(call, session, result)
        if meta.skill_used is not None:
            session.record_telemetry(
                "skill/used",
                {
                    "call_id": call.id,
                    "channel": "tool_call",
                    "agent": self._agent_label or "main",
                    **meta.skill_used,
                },
            )
        self._emit_tool_telemetry(
            session,
            call,
            meta,
            result,
            activity_key=activity_key,
            batch_id=batch_id,
            batch_size=batch_size,
            repeat_count=repeat_count,
            duration_ms=duration_ms,
            exec_ms=exec_ms,
            pre_hook_ms=pre_hook_ms,
            post_hook_ms=post_hook_ms,
            tool_result=outcome,
        )
        level = (
            logging.WARNING
            if meta.status not in (ToolStatus.OK, ToolStatus.DEDUP_HIT)
            else logging.INFO
        )
        _log.log(
            level,
            "工具结束 session=%s %s 耗时%.2fs 状态=%s 结果%d字%s",
            session.id,
            call.name,
            exec_ms / 1000,
            meta.reason_code.value,
            len(result),
            f"：{preview(result, 120)}" if level == logging.WARNING else "",
        )
        return outcome, exec_ms

    def _detect_direct_skill_read(self, call: ToolCall, session: Session, result: str) -> None:
        """检测模型是否绕过 ``skill()`` 直接 ``read_file`` 了某个 ``SKILL.md``。"""
        if call.name != "read_file" or not self._features.skill_paths:
            return
        if result.startswith("错误"):
            return
        try:
            args = json.loads(call.arguments or "{}")
            raw_path = args.get("path")
            if not isinstance(raw_path, str):
                return
            candidate = Path(raw_path)
            if not candidate.is_absolute():
                candidate = self._registry.root / candidate
            resolved = str(candidate.resolve())
        except Exception:
            return
        hit = self._features.skill_paths.get(resolved)
        if hit is not None:
            skill_name, source = hit
            session.record_telemetry(
                "skill/used",
                {
                    "call_id": call.id,
                    "skill_name": skill_name,
                    "source": source,
                    "channel": "direct_file_read",
                    "agent": self._agent_label or "main",
                    "body_chars": len(result),
                    "ok": True,
                    "error": None,
                },
            )

    def _emit_tool_telemetry(
        self,
        session: Session,
        call: ToolCall,
        meta: ToolExecMeta,
        result: str,
        *,
        activity_key: str,
        batch_id: str,
        batch_size: int,
        repeat_count: int,
        duration_ms: int,
        exec_ms: int,
        pre_hook_ms: int,
        post_hook_ms: int,
        tool_result: ToolResult | None = None,
    ) -> None:
        acc = self._active_turn
        if acc is not None:
            acc.tool_calls += 1
            if meta.dedup_hit:
                acc.dedup_reads += 1
            if meta.status not in (ToolStatus.OK, ToolStatus.DEDUP_HIT, ToolStatus.CANCELLED):
                acc.tool_errors += 1
            if meta.status is ToolStatus.OK and call.name in (
                "write_file",
                "edit_file",
                "multi_edit",
            ):
                self._turn_did_edit = True
                self._last_edit_at = time.time()
                for target in meta.changed_paths:
                    if target not in self._turn_edited_paths:
                        self._turn_edited_paths.append(target)
            self._budget.record_tool_outcome(
                call.name,
                failed=meta.status
                not in (ToolStatus.OK, ToolStatus.DEDUP_HIT, ToolStatus.CANCELLED),
            )
            if meta.cmd is not None:
                acc.command_calls += 1
                if meta.status is ToolStatus.TIMEOUT:
                    acc.command_timeouts += 1
                elif meta.status not in (ToolStatus.OK, ToolStatus.CANCELLED):
                    acc.command_failures += 1
                elif meta.cmd.is_verify and not meta.cmd.masked_failure:
                    self._last_verify_at = time.time()
        payload: dict[str, Any] = {
            "step": self._current_step,
            "batch_id": batch_id,
            "parallel_batch_size": batch_size,
            "call_id": call.id,
            "tool": call.name,
            "source": meta.source,
            "activity": activity_key,
            "status": meta.status.value,
            "reason_code": meta.reason_code.value,
            "error_kind": meta.error_kind,
            "duration_ms": duration_ms,
            "exec_ms": exec_ms,
            "approval_wait_ms": meta.approval_wait_ms,
            "ask_wait_ms": meta.ask_wait_ms,
            "review_wait_ms": meta.review_wait_ms,
            "pre_hook_ms": pre_hook_ms,
            "post_hook_ms": post_hook_ms,
            "args_bytes": len(call.arguments),
            "output_chars": len(result),
            "repeat_count": repeat_count,
            "dedup_hit": meta.dedup_hit,
            "syntax_error_detected": meta.syntax_error_detected,
        }
        if tool_result is not None:
            payload["changed_paths"] = list(tool_result.changed_paths)
            payload["result_evidence"] = list(tool_result.evidence)
            payload["recoverable"] = tool_result.recoverable
            payload["next_action"] = tool_result.next_action
        if meta.verify_meta is not None:
            payload["verification"] = meta.verify_meta
        if meta.cmd is not None:
            payload["cmd"] = meta.cmd.to_dict()
        if meta.target_paths:
            payload["target_paths"] = list(meta.target_paths[:20])
        if meta.edit_lines_added or meta.edit_lines_removed:
            payload["edit"] = {
                "added_lines": meta.edit_lines_added,
                "removed_lines": meta.edit_lines_removed,
            }
        if meta.discovery is not None:
            payload["discovery"] = meta.discovery
        if meta.read_meta:
            payload.update(meta.read_meta)
        if meta.write_meta:
            payload.update(meta.write_meta)
        if meta.spill_ref is not None:
            payload["spill_ref"] = meta.spill_ref
        if meta.auto_review_verdict is not None or meta.auto_review_decision is not None:
            payload["auto_review"] = {
                "verdict": meta.auto_review_verdict,
                "decision": meta.auto_review_decision,
            }
        session.record_telemetry("tool/executed", payload)
        cmd = meta.cmd
        if call.name == "run_command" and cmd is not None and cmd.is_verify:
            # 保存成功与失败；不能只凭最后一个成功 shell 命令覆盖前序失败。
            if cmd.masked_failure or meta.status not in (ToolStatus.OK, ToolStatus.CANCELLED):
                status = "failed"
            elif meta.status is ToolStatus.CANCELLED:
                status = "cancelled"
            elif cmd.background or cmd.exit_code is None:
                status = "pending"
            else:
                status = "passed" if cmd.exit_code == 0 else "failed"
            session.record_telemetry(
                "harness/verification_report",
                {
                    "report_id": f"shell-{call.id}",
                    "status": status,
                    "tool": cmd.command_prefix,
                    "command": cmd.command_preview,
                    "changed_files": list(self._turn_edited_paths),
                    "workspace_version": self._workspace_version(),
                    "incomplete": cmd.command_preview.endswith("…"),
                },
            )

    def _permission_command_prefix(self, call: ToolCall) -> str | None:
        """提取权限规则匹配用的命令前缀（run_command 子命令 / ssh_exec 目标主机）。"""
        if call.name == "run_command":
            try:
                payload = json.loads(call.arguments or "{}")
            except (json.JSONDecodeError, TypeError):
                return None
            if not isinstance(payload, dict):
                return None
            command = payload.get("command")
            if not isinstance(command, str):
                return None
            return command_prefix(command) or None
        if call.name == "ssh_exec":
            rule = approval_rule_for(call.name, call.arguments, None)
            if rule is not None and rule.startswith("ssh_exec:"):
                return rule.split(":", 1)[1] or None
        return None

    def _deny_by_permission_rule(
        self,
        call: ToolCall,
        session: Session,
        meta: ToolExecMeta | None,
    ) -> str:
        """规则表显式 deny：直接拒绝并写配对审计，不弹窗也不可被审批记忆覆盖。"""
        request = self._approval.create_request(
            session_id=session.id,
            tool_name=call.name,
            call_id=call.id,
            agent=self._agent_label,
            reason="permission_rule_deny",
            display_reason="权限规则禁止执行",
        )
        self._approval.record_rule_denied(request, reason="permission_rule_deny")
        if meta is not None:
            meta.status = ToolStatus.DENIED
            meta.reason_code = ReasonCode.PERMISSION_RULE_DENY
        return f"错误：权限规则禁止执行（permission_rule_deny），{call.name} 没有执行。"

    async def _request_tool_approval(
        self,
        call: ToolCall,
        session: Session,
        meta: ToolExecMeta | None,
        *,
        rule: str | None,
        reason: str | None,
        requested_mode: SandboxMode | None = None,
        requested_roots: tuple[str, ...] = (),
        force_ask: bool = False,
    ) -> ApprovalOutcome:
        """统一审批入口：记录等待耗时、结算状态与计数；force_ask 时忽略审批记忆。"""
        was_remembered = (
            not force_ask
            and rule is not None
            and rule in session.approval_rules
            and session.permission.approval is not ApprovalPolicy.NEVER
        )
        request = self._approval.create_request(
            session_id=session.id,
            tool_name=call.name,
            call_id=call.id,
            reason=reason,
            display_reason=reason,
            requested_mode=requested_mode,
            requested_roots=requested_roots,
            agent=self._agent_label,
            rule=rule,
        )
        if not was_remembered:
            self._emit_status(StatusPhase.AWAITING_APPROVAL, call.name)
        settle_ctx = _CURRENT_SETTLEMENT.get()
        if settle_ctx is not None and not was_remembered:
            settle_ctx[0].mark_approval_pending(settle_ctx[1])
        appr_started = time.monotonic()
        try:
            outcome = await self._approval.request(request, ignore_memory=force_ask)
        finally:
            appr_ended = time.monotonic()
            waited = ms_since(appr_started, appr_ended)
            if not was_remembered:
                intervals = _BATCH_APPROVAL_INTERVALS.get()
                if intervals is not None:
                    intervals.append((appr_started, appr_ended))
                elif self._active_turn is not None:
                    self._active_turn.approval_wait_ms += waited
            if meta is not None and not was_remembered:
                meta.approval_wait_ms += waited
        if self._active_turn is not None:
            if was_remembered:
                self._active_turn.approvals_remembered += 1
            else:
                self._active_turn.approvals_asked += 1
            if not is_allowed(outcome):
                self._active_turn.approvals_denied += 1
        if not is_allowed(outcome):
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = _approval_reason_code(outcome)
        else:
            if settle_ctx is not None:
                settle_ctx[0].mark_running(settle_ctx[1])
            self._emit_status(StatusPhase.TOOL_RUNNING, call.name)
            self._emit_tool_activity(call)
        return outcome

    async def _execute_tool_inner(
        self,
        call: ToolCall,
        session: Session,
        *,
        meta: ToolExecMeta | None = None,
    ) -> str:
        """执行一次工具调用，返回要回传给模型的文本；异常都转成错误文本。"""
        self._emit_status(StatusPhase.TOOL_RUNNING, call.name)
        self._emit_tool_activity(call)
        permission = session.permission
        mode = permission.sandbox
        tool = self._registry.get(call.name)
        rule_eval = self._security.evaluate_rule(
            tool_name=call.name,
            command_prefix=self._permission_command_prefix(call),
            mode=mode,
        )
        if rule_eval.denied:
            return self._deny_by_permission_rule(call, session, meta)
        force_ask = rule_eval.force_ask
        tool_reason = tool.approval_reason if tool is not None else None
        ordinary_reason = tool_reason or ("权限规则要求每次调用前审批" if force_ask else None)
        needs_ordinary = self._security.needs_ordinary_approval(
            tool_requires_approval=bool(tool is not None and tool.requires_approval),
            mode=mode,
            rule_eval=rule_eval,
        )
        gate_ask = False  # 自动评审 medium：强制逐次审批，且不允许审批记忆绕过

        async def approve_ordinary() -> str | None:
            """普通逐次审批（受规则 allow/ask 影响；升权审批不走这里）。"""
            outcome = await self._request_tool_approval(
                call,
                session,
                meta,
                rule=(None if gate_ask else approval_rule_for(call.name, call.arguments, None)),
                reason=ordinary_reason,
                requested_mode=None,
                force_ask=force_ask,
            )
            if not is_allowed(outcome):
                return approval_denied_message(call.name, outcome)
            return None

        try:
            escalation = parse_escalation(call.name, call.arguments, mode)
            if (
                permission.strict_isolation
                and escalation is not None
                and escalation.target is SandboxMode.DANGER_FULL_ACCESS
            ):
                raise EscalationError("严格隔离不能升权至 danger-full-access")
            write_grant = parse_write_grant(
                call.name,
                call.arguments,
                mode,
                workspace_root=self._registry.root,
                additional_roots=self._registry.additional_roots,
                session_tmp_fn=lambda: session.private_tmp_dir(create=True),
            )
        except EscalationError as exc:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.ESCALATION_INVALID
            return f"错误：{exc}"

        # 只读模式下的外部非只读工具（MCP / 插件）强制升权审批，即使 trust=True 或规则 allow
        forced_escalation: EscalationRequest | None = None
        if (
            mode is SandboxMode.READ_ONLY
            and tool is not None
            and tool.source.startswith(("mcp:", "plugin:"))
            and not tool.read_only
        ):
            forced_escalation = EscalationRequest(
                SandboxMode.WORKSPACE_WRITE,
                "当前处于只读模式（read-only），该外部工具未标记为只读且在本地沙箱外执行",
            )

        # tools/pre-execute waterfall：仅实验性 auto 预设启用；规则 deny 已在上方优先拦截
        if permission.preset_name == "auto":
            gate_target = (
                forced_escalation.target
                if forced_escalation is not None
                else escalation.target
                if escalation is not None
                else None
            )
            gate_request = ToolGateRequest(
                session_id=session.id,
                tool_name=call.name,
                call_id=call.id,
                agent=self._agent_label or "main",
                arguments=call.arguments,
                permission=permission,
                effective_mode=gate_target if gate_target is not None else mode,
                escalation_target=gate_target,
                requested_writable_roots=(
                    write_grant.display_roots if write_grant is not None else ()
                ),
                tool_source=tool.source if tool is not None else "",
                read_only=bool(tool.read_only) if tool is not None else False,
            )
            gate_ms = 0
            if self._auto_review is None:
                gate_outcome = ToolGateOutcome(
                    decision=ToolGateDecision.DENY,
                    source="auto-review",
                    reason=(
                        "auto 预设需要在配置启用 [auto_review] enabled = true"
                        "（评审器不可用），已按 fail-closed 拒绝"
                    ),
                    verdict="high",
                    error="auto-review reviewer not enabled",
                )
            else:
                runtime = replace(
                    self._auto_review,
                    on_audit=session.append_audit_event,
                    on_event=self._auto_review.on_event or session.record_telemetry,
                    step=self._current_step - self._turn_start_step,
                )
                gate_started = time.monotonic()
                gate_outcome = await ToolPipeline([AutoReviewHook(runtime)]).pre_execute(
                    gate_request
                )
                gate_ms = ms_since(gate_started)
            if meta is not None:
                meta.review_wait_ms += gate_ms
                meta.auto_review_verdict = gate_outcome.verdict
                if gate_outcome.verdict is not None:
                    meta.auto_review_decision = gate_outcome.decision.value
            if gate_outcome.decision is ToolGateDecision.DENY:
                if meta is not None:
                    meta.status = ToolStatus.DENIED
                    meta.reason_code = (
                        ReasonCode.AUTO_REVIEW_UNAVAILABLE
                        if gate_outcome.error
                        else ReasonCode.AUTO_REVIEW_DENY
                    )
                return gate_denied_message(call.name, gate_outcome)
            if gate_outcome.decision is ToolGateDecision.CANCEL:
                if meta is not None:
                    meta.status = ToolStatus.DENIED
                    meta.reason_code = ReasonCode.AUTO_REVIEW_CANCELLED
                return gate_denied_message(call.name, gate_outcome)
            if gate_outcome.decision is ToolGateDecision.ASK:
                # 自动评审 medium：走审批服务；approval=never 时照旧直接拒绝
                gate_ask = True
                force_ask = True
                needs_ordinary = True
                ordinary_reason = (
                    gate_outcome.display_reason or gate_outcome.reason or "自动评审要求审批"
                )

        if call.name == ASK_TOOL_NAME:
            denied = await approve_ordinary() if needs_ordinary else None
            if denied is not None:
                return denied
            return await self._run_ask_user_tool(call, session, meta=meta)
        if call.name in BRANCH_TOOL_NAMES:
            denied = await approve_ordinary() if needs_ordinary else None
            if denied is not None:
                return denied
            return await self._run_branch_tool(call, session, meta=meta)
        if call.name in (
            "worktree_list",
            "worktree_status",
            "worktree_diff",
            "worktree_apply",
            "worktree_rm",
        ):
            denied = await approve_ordinary() if needs_ordinary else None
            if denied is not None:
                return denied
            return await self._run_worktree_tool(call, session)
        if call.name == TODO_TOOL_NAME:
            denied = await approve_ordinary() if needs_ordinary else None
            if denied is not None:
                return denied
            return self._write_todos(call, session)
        if call.name == SLEEP_TOOL_NAME:
            denied = await approve_ordinary() if needs_ordinary else None
            if denied is not None:
                return denied
            return await self._run_sleep_tool(call, session)
        if call.name == SCHEDULE_TOOL_NAME:
            denied = await approve_ordinary() if needs_ordinary else None
            if denied is not None:
                return denied
            return self._run_schedule_tool(call, session)

        if forced_escalation is not None:
            outcome = await self._request_tool_approval(
                call,
                session,
                meta,
                rule=approval_rule_for(call.name, call.arguments, forced_escalation.target),
                reason=forced_escalation.justification,
                requested_mode=forced_escalation.target,
                force_ask=force_ask,
            )
            if not is_allowed(outcome):
                return approval_denied_message(call.name, outcome)
            mode = forced_escalation.target
        elif escalation is not None:
            # 显式请求升权：规则 allow 只影响普通审批，不能越过升权审批
            outcome = await self._request_tool_approval(
                call,
                session,
                meta,
                rule=approval_rule_for(call.name, call.arguments, escalation.target),
                reason=escalation.justification,
                requested_mode=escalation.target,
                force_ask=force_ask,
            )
            if not is_allowed(outcome):
                return approval_denied_message(call.name, outcome)
            mode = escalation.target
        elif write_grant is not None:
            # 显式请求目录写授权（设计 0025 Phase 1–3）：支持按目录+命令前缀的会话级审批记忆
            outcome = await self._request_tool_approval(
                call,
                session,
                meta,
                rule=write_grant_rule_for(call.name, call.arguments, write_grant.display_roots),
                reason=write_grant.justification,
                requested_roots=write_grant.display_roots,
                force_ask=force_ask,
            )
            if not is_allowed(outcome):
                return approval_denied_message(call.name, outcome)
        elif needs_ordinary:
            denied = await approve_ordinary()
            if denied is not None:
                return denied

        engine = self._branch_engine
        swarm_trunk = (
            self._branch_id == "trunk"
            and engine is not None
            and engine.mode_default_context is not None
        )

        def on_bg_exit(job: Any) -> None:
            timed_out = bool(getattr(job, "timed_out", False))
            if swarm_trunk and engine is not None:
                outcome = "超时" if timed_out else f"退出码 {job.returncode}"
                target_engine = getattr(session, "branch_engine", None) or engine
                target_engine.enqueue_trunk_envelope(
                    InboxEnvelope(
                        id=target_engine.next_envelope_id(),
                        kind="job_completed",
                        sender="system",
                        text=f"{job.id} {outcome}，共 {job.total} 行。用 command_output 查看结果。",
                    )
                )
            session.record_telemetry(
                "bg_job/completed",
                {
                    "job_id": job.id,
                    "command_preview": " ".join(str(job.command).split())[:160],
                    "exit_code": job.returncode,
                    "duration_ms": ms_since(job.started),
                    "total_lines": job.total,
                    "timed_out": timed_out,
                    "killed_by_user": bool(getattr(job, "killed_by_user", False)),
                },
            )

        executor = self._registry if tool is not None else self._visible_registry
        return await self._tool_runtime.execute_tool_call(
            call,
            session=session,
            mode=mode,
            executor=executor,
            meta=meta,
            escalation=escalation,
            write_grant=write_grant,
            swarm_trunk=swarm_trunk,
            on_bg_exit=on_bg_exit,
            is_in_context=lambda cid: self._has_tool_result(session, cid),
        )

    def _write_todos(self, call: ToolCall, session: Session) -> str:
        """todo_write：校验并整表覆盖会话任务清单，返回渲染后的清单。"""
        try:
            args = TodoWriteArgs.model_validate_json(call.arguments or "{}")
        except ValidationError as exc:
            return f"错误：todo_write 的参数不合法：{exc}"
        session.set_todos(args.todos)
        return render_todos(args.todos)

    async def _run_ask_user_tool(
        self, call: ToolCall, session: Session, *, meta: ToolExecMeta | None = None
    ) -> str:
        """ask_user：向用户提一个 3–4 选项的问题，阻塞等待回答后返回结果文本。"""
        if session.depth > 0:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.ASK_UNAVAILABLE
            return "错误：子代理不能向用户提问"
        if self._ask is None:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.ASK_UNAVAILABLE
            return ASK_UNAVAILABLE_RESULT
        if self._asks_in_turn >= MAX_ASKS_PER_TURN:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.ASK_LIMIT
            return (
                f"错误：本回合提问次数已达上限（{MAX_ASKS_PER_TURN} 次），"
                "请自行决定并说明假设，不要再调用 ask_user。"
            )
        try:
            args = AskUserArgs.model_validate_json(call.arguments or "{}")
        except ValidationError as exc:
            if meta is not None:
                meta.status = ToolStatus.FAILED
                meta.reason_code = ReasonCode.INVALID_ARGS
            return f"错误：ask_user 的参数不合法：{exc}"

        self._asks_in_turn += 1
        request = self._ask.create_request(
            call_id=call.id,
            agent=self._agent_label,
            header=args.header,
            question=args.question,
            options=build_ask_options(args),
        )
        self._emit_status(StatusPhase.AWAITING_USER, ASK_TOOL_NAME)
        settle_ctx = _CURRENT_SETTLEMENT.get()
        if settle_ctx is not None:
            settle_ctx[0].mark_ask_pending(settle_ctx[1])
        if self._active_turn is not None:
            self._active_turn.asks_asked += 1
        started = time.monotonic()
        try:
            response = await self._ask.request(request)
        finally:
            ask_ended = time.monotonic()
            waited = ms_since(started, ask_ended)
            if meta is not None:
                meta.ask_wait_ms += waited
            ask_intervals = _BATCH_ASK_INTERVALS.get()
            if ask_intervals is not None:
                ask_intervals.append((started, ask_ended))
            elif self._active_turn is not None:
                self._active_turn.ask_wait_ms += waited
        if settle_ctx is not None:
            settle_ctx[0].mark_running(settle_ctx[1])
        self._emit_status(StatusPhase.TOOL_RUNNING, ASK_TOOL_NAME)
        self._emit_tool_activity(call)
        if meta is not None:
            if response.outcome in (AskOutcome.ANSWERED, AskOutcome.CUSTOM):
                meta.status = ToolStatus.OK
                meta.reason_code = ReasonCode.OK
            elif response.outcome is AskOutcome.SKIPPED:
                meta.status = ToolStatus.OK
                meta.reason_code = ReasonCode.ASK_SKIPPED
            elif response.outcome is AskOutcome.UNAVAILABLE:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.ASK_UNAVAILABLE
            elif response.outcome is AskOutcome.CANCELLED:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.ASK_CANCELLED
        return format_ask_result(request, response)

    def _record_branch_receipt(self, call: ToolCall, content: str) -> None:
        if self._branch_engine and call.name in (BRANCH_SPAWN_TOOL, BRANCH_WAIT_TOOL):
            self._branch_engine.trace.received(
                self._branch_id,
                self._current_step - self._turn_start_step,
                call.id,
                content,
                wait=call.name == BRANCH_WAIT_TOOL,
            )

    async def _run_branch_tool(
        self, call: ToolCall, session: Session, *, meta: ToolExecMeta | None = None
    ) -> str:
        """执行 9 个统一正交分支协作工具（设计 0017 §5.1 & §4.5）。"""
        engine = self._ensure_branch_engine(session)
        raw = call.arguments or "{}"
        mode = session.permission.sandbox
        caller = self._branch_id
        try:
            if call.name == BRANCH_SPAWN_TOOL:
                if self._branch_role_kind in ("explorer", "verifier"):
                    return "错误：当前分支角色无权调用 branch_spawn"
                args = BranchSpawnArgs.model_validate_json(raw)
                spec_expert: ExpertSpec | None = None
                if args.role:
                    spec_expert = self._features.experts.get(args.role)
                    if spec_expert is None:
                        known = "、".join(self._features.experts) or "（未配置专家）"
                        return f"错误：BRANCH_UNKNOWN_ROLE：没有专家 {args.role}；可用：{known}"
                requested_model = (
                    args.model
                    or (spec_expert.model if spec_expert else None)
                    or self._subagent_model
                )
                current_model = session.model or self._model
                if (
                    requested_model
                    and requested_model != current_model
                    and self._model_pool is None
                ):
                    if meta is not None:
                        meta.status = ToolStatus.FAILED
                        meta.reason_code = ReasonCode.SUBAGENT_MODEL_UNAVAILABLE
                    return (
                        f"错误：BRANCH_MODEL_UNAVAILABLE：当前未配置模型工厂，"
                        f"无法切换到 {requested_model}。"
                    )
                isolation: str = args.isolation or (
                    spec_expert.isolation if spec_expert is not None else "none"
                )
                if args.worktree_id:
                    isolation = "worktree"
                if session.permission.strict_isolation and isolation == "worktree":
                    return "错误：POLICY_UNAVAILABLE：严格隔离暂不支持未隔离的 worktree 创建"
                if mode is SandboxMode.READ_ONLY and isolation == "worktree":
                    if meta is not None:
                        meta.status = ToolStatus.DENIED
                        meta.reason_code = ReasonCode.SUBAGENT_FAILED
                    return (
                        "错误：只读模式禁止 isolation=worktree 或绑定写 worktree；"
                        '请改用 isolation="none" 进行只读排查。'
                    )
                if isolation == "worktree" and self._registry.remote is not None:
                    if meta is not None:
                        meta.status = ToolStatus.FAILED
                        meta.reason_code = ReasonCode.SUBAGENT_FAILED
                    return (
                        "错误：WORKTREE_UNSUPPORTED_REMOTE：远程工作区不支持 worktree 隔离。"
                        ' 建议：改用 isolation="none" 串行修改。'
                    )
                worktree_id = args.worktree_id
                created_worktree_id: str | None = None
                if isolation == "worktree":
                    try:
                        if worktree_id:
                            wt_rec = await asyncio.to_thread(
                                self._worktree_store.reopen, worktree_id
                            )
                        else:
                            wt_label = f"wt-{args.name}" if args.name else "wt-branch"
                            wt_rec = await asyncio.to_thread(
                                self._worktree_store.create,
                                wt_label,
                                session_id=session.id,
                                write_scopes=(
                                    list(args.write_scopes) if args.write_scopes else None
                                ),
                                remote=self._registry.remote,
                            )
                            created_worktree_id = wt_rec.id
                        worktree_id = wt_rec.id
                    except (WorktreeError, OSError) as exc:
                        if isinstance(exc, WorktreeError):
                            return exc.to_tool_message()
                        return f"错误：BRANCH_WORKTREE_FAILED：{exc}；可改用 isolation=none。"
                spec_obj = engine.spec_from_args(
                    args.model_copy(
                        update={
                            "isolation": "worktree" if isolation == "worktree" else "none",
                            "worktree_id": worktree_id,
                        }
                    ),
                    parent_branch_id=caller,
                    depth=session.depth + 1,
                )
                if self._active_turn is not None:
                    self._active_turn.subagents_spawned += 1
                try:
                    result = await engine.spawn(
                        replace(
                            spec_obj,
                            step=self._current_step - self._turn_start_step,
                            batch_id=self._spawn_batches.get(call.id, ""),
                            call_id=call.id,
                            worktree_origin="new"
                            if created_worktree_id
                            else "reuse"
                            if worktree_id
                            else "",
                        )
                    )
                except BranchControlError:
                    if created_worktree_id is not None:
                        with contextlib.suppress(WorktreeError, OSError):
                            await asyncio.to_thread(
                                self._worktree_store.rm, created_worktree_id, force=True
                            )
                    raise
                if isinstance(result, dict):
                    return json.dumps(result, ensure_ascii=False, indent=2)
                return truncate_output(result)

            if call.name == BRANCH_LIST_TOOL:
                args = BranchListArgs.model_validate_json(raw)
                rows = engine.list(state=args.state, caller_branch_id=caller)
                payload = {
                    "active": engine.active_count,
                    "max_active": engine.max_active_branches,
                    "tokens_used": engine.total_tokens_used(),
                    "token_budget": engine.token_budget,
                    "branches": rows,
                }
                return json.dumps(payload, ensure_ascii=False, indent=2)

            if call.name == BRANCH_LOGS_TOOL:
                args = BranchLogsArgs.model_validate_json(raw)
                return json.dumps(
                    engine.logs(
                        args.branch_id,
                        since=args.since,
                        tail=args.tail,
                        caller_branch_id=caller,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )

            if call.name == BRANCH_SEND_TOOL:
                args = BranchSendArgs.model_validate_json(raw)
                return json.dumps(
                    engine.send(
                        args.branch_id,
                        args.text,
                        sender=caller,
                        urgency=args.urgency,
                        wake=args.wake,
                        caller_branch_id=caller,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )

            if call.name == BRANCH_WAIT_TOOL:
                args = BranchWaitArgs.model_validate_json(raw)
                res = await engine.wait(
                    args.branch_ids,
                    until=args.until,
                    timeout_seconds=float(args.timeout_seconds),
                    caller_branch_id=caller,
                    interruptible=True,
                )
                return json.dumps(res, ensure_ascii=False, indent=2)

            if call.name == BRANCH_STOP_TOOL:
                args = BranchStopArgs.model_validate_json(raw)
                res = await engine.stop(
                    args.branch_id,
                    reason=args.reason,
                    close=args.close,
                    pause=args.pause,
                    caller_branch_id=caller,
                )
                return json.dumps(res, ensure_ascii=False, indent=2)

            if call.name == SIGNAL_EMIT_TOOL:
                if self._branch_role_kind == "verifier":
                    v_args = VerifierSignalEmitArgs.model_validate_json(raw)
                    res = engine.emit_signal(
                        caller,
                        kind=v_args.kind,
                        summary=v_args.summary,
                        source=v_args.source,
                        fact_key=v_args.fact_key,
                        confidence=v_args.confidence,
                        route=v_args.route,
                        fork_context=v_args.fork_context,
                        target_hint=v_args.target_hint,
                    )
                else:
                    s_args = SignalEmitArgs.model_validate_json(raw)
                    res = engine.emit_signal(
                        caller,
                        kind=s_args.kind,
                        summary=s_args.summary,
                        source=s_args.source,
                        fact_key=s_args.fact_key,
                        confidence=s_args.confidence,
                        route=s_args.route,
                        fork_context=s_args.fork_context,
                        target_hint=s_args.target_hint,
                    )
                return json.dumps(res, ensure_ascii=False, indent=2)

            if call.name == FACTS_READ_TOOL:
                args = FactsReadArgs.model_validate_json(raw)
                return json.dumps(
                    engine.read_facts(facts_only=args.facts_only, since_signal=args.since_signal),
                    ensure_ascii=False,
                    indent=2,
                )

            if call.name == BRANCH_REVIEW_TOOL:
                if self._branch_role_kind != "verifier":
                    return "错误：仅 verifier 分支可以调用 branch_review"
                args = BranchReviewArgs.model_validate_json(raw)
                review_items = (
                    tuple(
                        ReviewItemVerdict(id=item.id, verdict=item.verdict, evidence=item.evidence)
                        for item in args.items
                    )
                    if args.items
                    else None
                )
                return json.dumps(
                    engine.submit_review(
                        args.branch_id,
                        approve=args.approve,
                        feedback=args.feedback,
                        reviewer=caller,
                        reason_class=args.reason_class,
                        reran_checks=args.reran_checks,
                        items=review_items,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
        except ValidationError as exc:
            if meta is not None:
                meta.status = ToolStatus.FAILED
                meta.reason_code = ReasonCode.INVALID_ARGS
            return f"错误：{call.name} 的参数不合法：{exc}"
        except BranchControlError as exc:
            if meta is not None:
                meta.status = ToolStatus.FAILED
                meta.reason_code = (
                    ReasonCode.SUBAGENT_DEPTH
                    if exc.code == BRANCH_DEPTH_EXCEEDED
                    else ReasonCode.SUBAGENT_FAILED
                )
            return exc.to_tool_message()
        return f"错误：未知分支工具 {call.name}"

    async def _run_worktree_tool(self, call: ToolCall, session: Session) -> str:
        """执行 worktree_list / status / diff / apply / rm 正交小工具。"""
        if session.permission.strict_isolation:
            return "错误：POLICY_UNAVAILABLE：严格隔离暂不支持宿主 worktree 操作"
        raw = call.arguments or "{}"
        mode = session.permission.sandbox
        try:
            if call.name == "worktree_list":
                args = WorktreeListArgs.model_validate_json(raw)
                rows = await asyncio.to_thread(self._worktree_store.list, include_all=args.all)
                return format_worktree_list(rows)
            if call.name == "worktree_status":
                args = WorktreeIdArgs.model_validate_json(raw)
                data = await asyncio.to_thread(self._worktree_store.status, args.worktree_id)
                return json.dumps(data, ensure_ascii=False, indent=2)
            if call.name == "worktree_diff":
                args = WorktreeDiffArgs.model_validate_json(raw)
                data = await asyncio.to_thread(
                    self._worktree_store.diff,
                    args.worktree_id,
                    stat_only=args.stat_only,
                    max_bytes=args.max_bytes,
                )
                parts = [f"worktree {data['id']} ({data['state']}) {data['branch']}"]
                if data["stat"]:
                    parts.append(data["stat"])
                if data["out_of_scope_files"]:
                    parts.append(f"⚠ 越界文件：{', '.join(data['out_of_scope_files'])}")
                if data["diff"]:
                    parts.append(data["diff"])
                if data["truncated"]:
                    parts.append(f"[已截断] {data['next_action']}")
                return "\n\n".join(parts)
            if call.name == "worktree_apply":
                args = WorktreeApplyArgs.model_validate_json(raw)
                if mode is SandboxMode.READ_ONLY and not args.check_only:
                    return "错误：只读模式不能应用 worktree 改动，可先使用 check_only=true"
                try:
                    policy = self._security.build_sandbox_policy(mode=mode, session=session)
                    context = replace(
                        self._registry.context,
                        policy=policy,
                        provider=self._registry.provider,
                        confine=mode is not SandboxMode.DANGER_FULL_ACCESS,
                    )
                    data = await apply_worktree_with_policy(
                        self._worktree_store,
                        args.worktree_id,
                        context,
                        check_only=args.check_only,
                        cleanup=args.cleanup,
                        session_id=session.id,
                        verify_command=args.verify_command or self._worktree_post_apply_cmd,
                    )
                except WorktreeError as exc:
                    conflict_files = (
                        list(exc.data.get("conflicts", [])) if isinstance(exc.data, dict) else []
                    )
                    session.record_telemetry(
                        "worktree/applied",
                        {
                            "worktree_id": args.worktree_id,
                            "check_only": args.check_only,
                            "ok": False,
                            "conflict": exc.code == ERR_CONFLICT,
                            "conflict_files": conflict_files,
                            **self._worktree_trace_fields(args.worktree_id),
                        },
                    )
                    raise
                ok = (
                    bool(data.get("applicable", True))
                    if args.check_only
                    else bool(data.get("applied", True))
                )
                conflict_files = (
                    list(data.get("conflicts", []))
                    if isinstance(data.get("conflicts"), list)
                    else []
                )
                session.record_telemetry(
                    "worktree/applied",
                    {
                        "worktree_id": str(data.get("id", args.worktree_id)),
                        "check_only": args.check_only,
                        "ok": ok,
                        "conflict": bool(conflict_files) or (args.check_only and not ok),
                        "conflict_files": conflict_files,
                        **self._worktree_trace_fields(str(data.get("id", args.worktree_id)), data),
                    },
                )
                composition = data.get("composition_check")
                if isinstance(composition, dict) and composition.get("attempted"):
                    session.record_telemetry(
                        "worktree/composition_verified",
                        {
                            "worktrees": list(
                                composition.get("worktrees") or [str(data.get("id", ""))]
                            ),
                            "command": " ".join(composition.get("command") or []),
                            "ok": composition.get("status") == "passed",
                            "status": composition.get("status"),
                            "exit_code": composition.get("exit_code"),
                            "duration_ms": composition.get("duration_ms", 0),
                            "report_id": composition.get("report_id"),
                            "checkpoint": composition.get("checkpoint"),
                        },
                    )
                return json.dumps(data, ensure_ascii=False, indent=2)
            if call.name == "worktree_rm":
                args = WorktreeRmArgs.model_validate_json(raw)
                if mode is SandboxMode.READ_ONLY:
                    return "错误：只读模式不能删除 worktree"
                data = await asyncio.to_thread(
                    self._worktree_store.rm,
                    args.worktree_id,
                    force=args.force,
                    keep_branch=args.keep_branch,
                )
                return json.dumps(data, ensure_ascii=False, indent=2)
        except ValidationError as exc:
            return f"错误：{call.name} 的参数不合法：{exc}"
        except WorktreeError as exc:
            return exc.to_tool_message()
        return f"错误：未知 worktree 工具 {call.name}"

    async def _run_sleep_tool(self, call: ToolCall, session: Session) -> str:
        """执行内置 sleep 工具：短等待 ≤ 120s，只读免审批，可被用户插话提前唤醒。"""
        try:
            args = SleepToolArgs.model_validate_json(call.arguments or "{}")
        except ValidationError as exc:
            return f"错误：sleep 参数不合法：{exc}"
        return await execute_sleep(
            args,
            allow_schedule_hint=(session.depth == 0),
            should_wake=self._has_pending_user_interjection,
        )

    def _run_schedule_tool(self, call: ToolCall, session: Session) -> str:
        """执行内置 schedule 工具：仅主会话可调用，只读模式下仅允许 list。"""
        if session.depth > 0:
            return "错误：仅主会话可以管理定时任务（子代理无此权限）。"
        try:
            args = ScheduleToolArgs.model_validate_json(call.arguments or "{}")
        except ValidationError as exc:
            return f"错误：schedule 参数不合法：{exc}"
        is_remote = self._registry.remote is not None
        default_workspace = "" if is_remote else str(self._registry.root)
        result, changed = execute_schedule_action(
            args,
            read_only=session.permission.sandbox is SandboxMode.READ_ONLY,
            default_workspace=default_workspace,
            current_session_id=session.id,
            is_remote=is_remote,
        )
        if changed and self._on_schedules_changed is not None:
            try:
                self._on_schedules_changed()
            except Exception as exc:
                _log.warning("通知定时任务变更失败：%s", exc)
        return result

    async def _ensure_ipc_server(self, session: Session) -> None:
        if self._ipc_server is not None or session.path is None:
            return
        from xsgent.agent.ipc import SessionIpcServer, ipc_supported, socket_path_for

        if not ipc_supported():
            _log.debug("会话 IPC 跳过：当前平台不支持本地 IPC 传输")
            return

        async def _dispatch(op: str, args: dict[str, Any]) -> dict[str, Any]:
            engine = self._ensure_branch_engine(session)
            # 统一处理一等 branch.* 与兼容别名 agent.*
            if op in ("branch.list", "agent.list"):
                return {
                    "ok": True,
                    "data": engine.list(state=args.get("state")),
                    "error": None,
                    "next_action": None,
                }
            if op in ("branch.status", "agent.status"):
                ref = str(args.get("branch_id") or args.get("agent_id") or "")
                return {
                    "ok": True,
                    "data": engine.status(ref),
                    "error": None,
                    "next_action": None,
                }
            if op in ("branch.logs", "agent.logs"):
                ref = str(args.get("branch_id") or args.get("agent_id") or "")
                return {
                    "ok": True,
                    "data": engine.logs(
                        ref,
                        since=int(args.get("since", 0)),
                        tail=int(args.get("tail", 15)),
                    ),
                    "error": None,
                    "next_action": None,
                }
            if op == "branch.signals":
                return {
                    "ok": True,
                    "data": engine.read_facts(
                        facts_only=bool(args.get("facts_only", False)),
                        since_signal=int(args.get("since_signal", 0)),
                    ),
                    "error": None,
                    "next_action": None,
                }
            if op == "branch.graph":
                from xsgent.agent.branch import reconstruct_branch_tree, render_graph_ascii

                events = engine.graph.events_since(0)
                return {
                    "ok": True,
                    "data": {
                        **reconstruct_branch_tree(events),
                        "ascii": render_graph_ascii(events),
                    },
                    "error": None,
                    "next_action": None,
                }
            if op in ("branch.send", "agent.send"):
                ref = str(args.get("branch_id") or args.get("agent_id") or "")
                urgency = "hard" if args.get("urgency") == "hard" else "soft"
                return {
                    "ok": True,
                    "data": engine.send(
                        ref,
                        str(args.get("text") or ""),
                        urgency=urgency,
                        wake=bool(args.get("wake", True)),
                    ),
                    "error": None,
                    "next_action": None,
                }
            if op in ("branch.wait", "agent.wait"):
                raw_ids = args.get("branch_ids") or args.get("agent_ids") or None
                ids = [str(x) for x in raw_ids] if raw_ids else None
                raw_until = str(args.get("until") or "done")
                if raw_until == "idle":
                    raw_until = "done"
                data = await engine.wait(
                    ids,
                    until=cast(Any, raw_until),
                    timeout_seconds=float(args.get("timeout_seconds", 300)),
                )
                return {"ok": True, "data": data, "error": None, "next_action": None}
            if op in ("branch.stop", "agent.stop"):
                ref = str(args.get("branch_id") or args.get("agent_id") or "")
                data = await engine.stop(
                    ref,
                    reason=str(args.get("reason") or ""),
                    close=bool(args.get("close", False)),
                    pause=bool(args.get("pause", False)),
                )
                return {"ok": True, "data": data, "error": None, "next_action": None}
            return {
                "ok": False,
                "data": {},
                "error": {"code": "UNKNOWN_OP", "message": f"未知操作 {op}"},
                "next_action": None,
            }

        server = SessionIpcServer(socket_path_for(self._registry.root, session.id), _dispatch)
        try:
            await server.start()
            self._ipc_server = server
        except OSError as exc:
            _log.debug("会话 IPC 启动跳过：%s", exc)
