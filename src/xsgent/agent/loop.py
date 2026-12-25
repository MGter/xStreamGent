"""Agent 主循环：反复调用模型、执行工具，直到模型给出最终文本回答。"""

from __future__ import annotations

import asyncio  # 同一轮的多个一次性子代理并发执行
import contextlib  # 蜂群收尾时忽略记录失败
import contextvars  # 并行工具批内的审批等待墙钟区间跟踪
import hashlib  # 计算提示词与工具 Schema 哈希
import json  # 解析模型给的原始参数以校验升权字段
import logging  # 运行日志（见 xsgent/logs.py）
import re  # 解析验收命令的退出码
import time  # 回合、模型请求与工具的耗时
from collections.abc import Awaitable, Callable, Mapping, Sequence  # 回调函数与提示词片段的类型标注
from dataclasses import replace  # 更新工具上下文（留底目录）
from datetime import datetime
from pathlib import Path  # 工作区根目录
from typing import TYPE_CHECKING, Any, cast

# 消息和工具参数在 OpenAI SDK 里的类型
from pydantic import ValidationError  # 校验 subagent 参数

from xsgent.agent.approval import (  # 审批服务、结果与审批记忆
    ApprovalOutcome,
    ApprovalService,
    approval_rule_for,
    is_allowed,
)
from xsgent.agent.compaction import (  # 上下文自动压缩
    CompactionError,
    auto_compact_threshold,
    compact_session,
    needs_auto_compaction,
)
from xsgent.agent.context import (  # 上下文预算裁剪与 Token 估算
    build_request_messages,
    estimate_messages_tokens,
    estimate_tokens,
)
from xsgent.agent.context_snapshots import default_context_snapshot_store
from xsgent.agent.experts import AgentFeatures, ExpertSpec  # 专家、skill、钩子契约
from xsgent.agent.goal import (  # 长任务目标：评估器与续跑提示词
    DEFAULT_GOAL_MAX_ROUNDS,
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
from xsgent.agent.mcp_discovery import discovery_registry, resolve_mcp_call_with_meta
from xsgent.agent.orchestration import StartSwarmArgs
from xsgent.agent.permissions import (  # 权限状态与模式比较
    ApprovalPolicy,
    PermissionState,
    SandboxMode,
    is_wider_mode,
)
from xsgent.agent.recovery import recover_interrupted_session
from xsgent.agent.result_tools import session_spill_dir  # 长命令输出的留底目录
from xsgent.agent.runtime import (
    AgentControlError,
    AgentSnapshot,
    SubagentRuntime,
)
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy  # 逐调用沙箱策略
from xsgent.agent.scheduler import (  # 定时任务控制面工具
    SCHEDULE_TOOL_NAME,
    ScheduleToolArgs,
    execute_schedule_action,
    schedule_tool_schema,
)
from xsgent.agent.session import Session, create_child_session  # 会话：历史、用量、持久化
from xsgent.agent.settlement import ToolBatchSettlement, ToolCallState
from xsgent.agent.sleep_tool import (  # 回合内短等待工具
    SLEEP_TOOL_NAME,
    SleepToolArgs,
    execute_sleep,
    sleep_tool_schema,
)
from xsgent.agent.stats import prompt_sections, stats_for  # /stats 效率统计
from xsgent.agent.structured import parse_structured_text, repair_message  # 结构化输出校验
from xsgent.agent.subagent import (  # 一次性子代理：参数、容量池与提示词
    AGENT_CONTROL_TOOLS,
    AGENT_LIST_TOOL,
    AGENT_LOGS_TOOL,
    AGENT_SEND_TOOL,
    AGENT_STATUS_TOOL,
    AGENT_STOP_TOOL,
    AGENT_WAIT_TOOL,
    SUBAGENT_SYSTEM_NOTE,
    SUBAGENT_TOOL_NAME,
    AgentIdArgs,
    AgentListArgs,
    AgentLogsArgs,
    AgentSendArgs,
    AgentStopArgs,
    AgentWaitArgs,
    SubagentArgs,
    SubagentManager,
    delegation_schemas,
)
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
    _format_worktree_list,
    worktree_tool_schemas,
)
from xsgent.attachments import (
    Attachment,
    build_user_content,
    replace_images_for_text_model,
)
from xsgent.config import (  # 默认上下文预算、压缩保留量、轮数与子代理限制
    DEFAULT_MAX_ACTIVE_SUBAGENTS,
    DEFAULT_MAX_CONTEXT_TOKENS,
    DEFAULT_MAX_PARALLEL_TOOLS,
    DEFAULT_MAX_SUBAGENT_DEPTH,
    DEFAULT_MAX_TURNS,
    DEFAULT_STRUCTURED_MAX_ATTEMPTS,
    DEFAULT_SUBAGENT_INHERIT_MCP,
    DEFAULT_SUBAGENT_TIMEOUT_SECONDS,
)
from xsgent.errors import classify_error  # 工具异常三分类（可重试/不可重试/需要人工介入)
from xsgent.llm import (  # 模型客户端和流式事件类型
    LLM,
    AssistantTurn,
    ReasoningDelta,
    TextDelta,
    TokenUsage,
    ToolCall,
    ToolCallDelta,
    TurnComplete,
)
from xsgent.logs import get_logger, preview  # 运行日志
from xsgent.persona import persona_prompt_note  # ~/.xsgent/SOUL.md 与 USER.md
from xsgent.project_context import (  # AGENTS.md 项目指令与环境信息
    agents_md_bootstrap_note,
    environment_note,
    project_instructions_note,
)
from xsgent.prompt import build_system_prompt  # 系统提示词（含当前权限状态说明）
from xsgent.status import StatusActivity, StatusPhase, activity_for_tool  # 任务活动
from xsgent.winconsole import hidden_window_kwargs

if TYPE_CHECKING:  # 仅类型检查时导入：openai 导入约 0.45 s，推迟到真正发请求时
    from openai.types.chat import ChatCompletionMessageParam, ChatCompletionToolParam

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
# 当前工具调用所属的批次结算器与下标：用于审批等待期间准确标注 approval_pending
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
        return f"错误：审批被拒绝（rejected），{tool_name} 没有执行，不要绕路重试。"
    if outcome is ApprovalOutcome.CANCELLED:
        return f"错误：审批被取消（cancelled），{tool_name} 没有执行。"
    return f"错误：审批通道不可用（unavailable），{tool_name} 没有执行。"


class EscalationError(ValueError):
    """升权参数不合法：不弹审批，直接作为工具错误回传给模型。"""


class EscalationRequest:
    """一次经过校验的升权申请。"""

    __slots__ = ("justification", "target")

    def __init__(self, target: SandboxMode, justification: str) -> None:
        self.target = target
        self.justification = justification


ESCALATION_TOOLS = frozenset({"write_file", "edit_file", "multi_edit", "run_command", "ssh_exec"})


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
    raw_reason = payload.get("justification")
    has_mode = raw_mode is not None
    has_reason = raw_reason is not None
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


def _project_note(
    root: Path,
    depth: int,
    registry: ToolRegistry | None = None,
    cleaning: InstructionCleaning | None = None,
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


def _session_environment(registry: ToolRegistry, session: Session, *, persist: bool) -> str:
    """预览只读，正式回合首次采集后跨 Agent 和进程复用同一工作区的快照。"""
    workspace = registry.remote.target.display() if registry.remote else str(registry.root)
    snapshot = session.environment_snapshot
    if snapshot is not None and snapshot[0] == workspace:
        return snapshot[1]
    note = _environment_for(registry, session)
    if persist:
        session.environment_snapshot = (workspace, note)
        session.record_telemetry("session/environment", {"workspace": workspace, "note": note})
    return note


def compose_system_prompt(
    session: Session,
    registry: ToolRegistry,
    *,
    extension_notes: Sequence[str] = (),
    can_delegate: bool = False,
    expert_note: str | None = None,
    environment: str | None = None,
    instruction_cleaning: InstructionCleaning | None = None,
) -> str:
    """按会话当前状态拼出系统提示词。Agent 每轮用它，TUI / ``/prompt`` 预览也用它，保证一致。

    environment 为 None 时优先复用会话快照，尚无快照时现场采集。
    instruction_cleaning 只查清洗缓存，不调模型（生成由 Agent 在回合开始时完成）。
    """
    sandbox_backend = (
        registry.provider.describe()
        if registry.provider is not None
        and session.permission.sandbox is not SandboxMode.DANGER_FULL_ACCESS
        else None
    )
    goal = session.goal
    goal_note = (
        goal_prompt_note(goal, session.usage.total_tokens)
        if goal is not None and goal.status is GoalStatus.ACTIVE
        else None
    )
    subagent_note = SUBAGENT_SYSTEM_NOTE + (expert_note or "") if can_delegate else None
    return build_system_prompt(
        session.permission,
        agent_name=session.agent_name,
        user_name=session.user_name,
        sandbox_backend=sandbox_backend,
        goal_note=goal_note,
        subagent_note=subagent_note,
        available_tools=(
            {t.name for t in discovery_registry(registry).list_tools()}
            | {"todo_write", SLEEP_TOOL_NAME}
            | ({SCHEDULE_TOOL_NAME} if session.depth == 0 else set())
            if session.depth or registry.get("run_command") is None
            else None
        ),
        extension_notes=extension_notes,
        persona_note=persona_prompt_note(),  # 每轮重读 SOUL.md / USER.md，改完即生效
        # 每轮重读 AGENTS.md；过长的文件用清洗缓存替代
        project_note=_project_note(registry.root, session.depth, registry, instruction_cleaning),
        environment_note=environment
        if environment is not None
        else _session_environment(registry, session, persist=False),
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

    def __init__(
        self,
        *,
        llm: LLM,  # 模型客户端（测试时可换成假对象）
        registry: ToolRegistry,  # 工具注册表
        approval_service: ApprovalService,  # 审批服务（按会话策略分发）
        max_turns: int = DEFAULT_MAX_TURNS,  # 单个回合最多调用模型多少次，防止无限循环
        subagent_max_turns: int | None = None,  # 一次性子代理单回合上限（None 继承 max_turns）
        max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,  # 上下文预算（估算/真实 Token）
        compact_keep_tokens: int | None = None,  # 压缩后保留原文量；None 按上下文预算比例计算
        auto_compact: bool = True,  # 接近预算时是否自动压缩历史
        compact_llm: LLM | None = None,  # 上下文压缩用的模型客户端（默认同主循环）
        context_budget_for: Callable[[str | None], int] | None = None,  # 按模型名查上下文预算
        judge_llm: LLM | None = None,  # /goal 评估器用的模型客户端（默认同主循环）
        goal_max_rounds: int = DEFAULT_GOAL_MAX_ROUNDS,  # 单个目标最多自动推进轮数
        max_subagent_depth: int = DEFAULT_MAX_SUBAGENT_DEPTH,  # 子代理最大嵌套深度
        max_active_subagents: int = DEFAULT_MAX_ACTIVE_SUBAGENTS,  # 同时活跃子代理上限
        subagent_timeout_seconds: float = DEFAULT_SUBAGENT_TIMEOUT_SECONDS,  # 单次子代理超时
        subagent_model: str | None = None,  # 子代理默认模型（None 继承父会话）
        subagent_reasoning_effort: str | None = None,  # 子代理默认思考强度（None 继承父会话）
        subagent_inherit_mcp: bool = DEFAULT_SUBAGENT_INHERIT_MCP,  # 子代理默认是否继承外部 MCP
        max_parallel_tools: int = DEFAULT_MAX_PARALLEL_TOOLS,  # 并发只读工具上限（信号量）
        defer_builtin_tools: bool = False,  # 按需延迟暴露低频内置工具与空闲控制面工具
        output_schema: dict[str, Any] | None = None,  # 最终回答的 JSON Schema（可选）
        structured_max_attempts: int = DEFAULT_STRUCTURED_MAX_ATTEMPTS,  # 结构化输出最多尝试次数
        subagent_manager: SubagentManager | None = None,  # 树内共享的容量池（子代理继承）
        agent_label: str = "main",  # 审批等事件里的执行者来源标签
        model: str | None = None,  # 当前执行者使用的模型名（用于子代理继承/切换）
        reasoning_effort: str | None = None,  # 当前执行者生效的思考强度（子代理可继承/覆盖）
        llm_factory: Callable[[str], LLM] | None = None,  # 按模型名创建客户端的工厂（向后兼容）
        llm_effort_factory: Callable[[str, str | None], LLM] | None = None,  # 按 (模型, 强度) 创建
        effort_resolver: Callable[[str | None, str | None], tuple[str | None, str | None]]
        | None = None,  # 按模型目录校验思考强度并在不支持时回退
        model_pool: ModelPool | None = None,  # 树内共享的模型客户端池（子代理继承）
        extra_prompt_notes: Sequence[str] = (),  # 扩展（插件/skill）追加的系统提示词片段
        mcp_prompt_notes: Mapping[str, str] | None = None,  # MCP 服务器说明（按服务器名索引）
        take_interjections: Callable[[], list[str]] | None = None,  # 回合中用户插话（H6）
        checkpoints: bool = False,  # 每个用户回合开始前给工作区打 git 检查点（H9）
        features: AgentFeatures | None = None,  # 专家、skill、钩子（扩展层装配，子代理继承）
        instruction_cleaning: InstructionCleaning | None = None,  # 过长项目指令清洗（None 关闭）
        cleaning_llm: LLM | None = None,  # 清洗用的模型客户端（默认同主循环）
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
        # 开头的 * 表示后面的参数都必须按名字传（如 Agent(llm=..., registry=...)）
        self._llm = llm
        self._registry = registry
        self._approval = approval_service
        self._max_turns = max_turns
        self._subagent_max_turns = subagent_max_turns
        self._max_context_tokens = max_context_tokens
        self._compact_keep_tokens = compact_keep_tokens
        self._auto_compact = auto_compact
        self._compact_llm = compact_llm if compact_llm is not None else llm
        self._context_budget_for = context_budget_for
        self._judge_llm = judge_llm if judge_llm is not None else llm
        self._instruction_cleaning = instruction_cleaning
        self._cleaning_llm = cleaning_llm if cleaning_llm is not None else llm
        self._supports_vision = supports_vision
        if goal_max_rounds <= 0:
            raise ValueError("goal_max_rounds 必须大于 0")
        self._goal_max_rounds = goal_max_rounds
        self._subagents = (
            subagent_manager
            if subagent_manager is not None
            else SubagentManager(
                max_depth=max_subagent_depth,
                max_active=max_active_subagents,
                timeout_seconds=subagent_timeout_seconds,
            )
        )
        self._subagent_runtime = SubagentRuntime()
        self._worktree_store = WorktreeStore(registry.root)
        self._ipc_server: Any = None
        self._subagent_model = subagent_model
        self._subagent_reasoning_effort = subagent_reasoning_effort
        self._subagent_inherit_mcp = subagent_inherit_mcp
        self._agent_label = agent_label
        self._model = model
        self._reasoning_effort = reasoning_effort
        self._effort_resolver = effort_resolver
        if max_parallel_tools < 1:
            raise ValueError("max_parallel_tools 必须是正整数")
        if structured_max_attempts < 1:
            raise ValueError("structured_max_attempts 必须是正整数")
        self._max_parallel_tools = max_parallel_tools
        self._defer_builtin_tools = defer_builtin_tools
        self._output_schema = dict(output_schema) if output_schema is not None else None
        self._structured_max_attempts = structured_max_attempts
        self._extra_prompt_notes = tuple(extra_prompt_notes)
        self._mcp_prompt_notes: dict[str, str] = (
            dict(mcp_prompt_notes) if mcp_prompt_notes is not None else {}
        )
        self._take_interjections = take_interjections
        self._buffered_interjections: list[str] = []
        self._checkpoints = checkpoints
        self._features = features if features is not None else AgentFeatures()
        # 重复读取去重（H10.6）：(路径, offset, limit) → (mtime_ns, size, 首次读取的 call id)。
        # 只在本 Agent 回合内有效；压缩或请求裁剪丢过内容后清空，保证“上次结果仍在上下文里”。
        self._read_cache: dict[tuple[str, int, int | None], tuple[int, int, str]] = {}
        if model_pool is not None:
            self._model_pool: ModelPool | None = model_pool
            self._owns_model_pool = False
        elif llm_effort_factory is not None or llm_factory is not None:
            self._model_pool = ModelPool(
                llm_factory,
                default_model=model,
                default_llm=llm,
                default_effort=reasoning_effort,
                effort_factory=llm_effort_factory,
            )
            self._owns_model_pool = True
        else:
            self._model_pool = None
            self._owns_model_pool = False
        self._on_text = on_text
        self._on_reasoning = on_reasoning
        self._on_tool_call = on_tool_call
        self._on_tool_result = on_tool_result
        self._on_usage = on_usage
        self._on_notice = on_notice
        self._on_status = on_status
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
            on_activity if on_activity is not None else (bound_activity or _ignore_activity)
        )
        self._on_step_start: OnStepStart = (
            on_step_start if on_step_start is not None else (bound_start or _ignore_step_start)
        )
        self._on_step_update: OnStepUpdate = (
            on_step_update if on_step_update is not None else (bound_update or _ignore_step_update)
        )
        self._on_step_usage: OnStepUsage = (
            on_step_usage if on_step_usage is not None else (bound_usage or _ignore_step_usage)
        )
        self._on_schedules_changed = on_schedules_changed
        self._visible_registry = registry
        self._swarm_note = ""
        self._close_swarm: Callable[[], Awaitable[str]] | None = None
        # 设计 0010 遥测状态（仅内存，单回合结束后落盘 turn/completed）
        self._turn_seq = 0
        self._active_turn: TurnAccumulator | None = None
        self._current_step = 0
        self._last_context_sig: tuple[str, str] | None = None
        self._turn_context_sig: tuple[str, str] | None = None
        self._last_turn_summary: dict[str, Any] | None = None
        self._last_goal_masked_failure: str | None = None
        # 工具 Schema 序列化与哈希缓存（按 tools 集合版本复用）
        self._tools_cache_key: tuple[Any, ...] | None = None
        self._cached_tools_list: list[ChatCompletionToolParam] | None = None
        self._cached_tools_json: str = ""
        self._cached_tools_hash: str = ""
        self._cached_tools_tokens: int = 0
        # 设计 0013 遥测状态（仅内存）
        self._last_llm_done_mono: dict[str, float] = {}
        self._pending_discovery: dict[str, dict[str, Any]] = {}
        self._turn_did_edit = False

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

    async def aclose(self) -> None:
        """关闭本 Agent 拥有的额外模型客户端、子代理运行时与会话 IPC。"""
        if self._ipc_server is not None:
            server, self._ipc_server = self._ipc_server, None
            with contextlib.suppress(Exception):
                await server.aclose()
        with contextlib.suppress(Exception):
            await self._subagent_runtime.aclose()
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
    ) -> Agent:
        """两类成员共用权限、模型池、压缩预算及扩展配置。"""
        same_model = model == self._model and effort == self._reasoning_effort
        return Agent(
            llm=llm,
            compact_llm=self._compact_llm if same_model else llm,
            context_budget_for=self._context_budget_for,
            judge_llm=self._judge_llm,
            registry=registry,
            approval_service=self._approval.child(child),
            max_turns=max_turns,
            subagent_max_turns=self._subagent_max_turns,
            max_context_tokens=self._context_budget_for_model(model),
            compact_keep_tokens=self._compact_keep_tokens,
            auto_compact=self._auto_compact,
            goal_max_rounds=self._goal_max_rounds,
            subagent_manager=self._subagents,
            subagent_model=self._subagent_model,
            subagent_reasoning_effort=self._subagent_reasoning_effort,
            subagent_inherit_mcp=self._subagent_inherit_mcp,
            agent_label=label,
            model=model,
            reasoning_effort=effort,
            effort_resolver=self._effort_resolver,
            model_pool=self._model_pool,
            extra_prompt_notes=notes,
            mcp_prompt_notes=mcp_notes,
            defer_builtin_tools=self._defer_builtin_tools,
            features=self._features,
            instruction_cleaning=self._instruction_cleaning,
            cleaning_llm=self._cleaning_llm,
            on_notice=lambda message: self._on_notice(f"[{notice_label or label}] {message}"),
            on_status=on_status,
            on_text=on_text,
        )

    async def run_swarm(self, session: Session, goal: str, *, max_workers: int) -> str:
        """/swarm：本 Agent 作为协调者，带一组常驻 worker 围绕任务板完成目标。"""
        return await self.run(
            session,
            f"[/swarm] 目标：{goal}",
            trigger="swarm_coordinator",
            swarm_workers=max_workers,
        )

    async def _shutdown_swarm(self) -> str:
        close, self._close_swarm = self._close_swarm, None
        return await close() if close else ""

    def _open_swarm(
        self,
        session: Session,
        max_workers: int,
        *,
        token_budget: int | None = None,
    ) -> None:
        from xsgent.agent.board import TaskBoard
        from xsgent.agent.swarm import COORDINATOR_NOTE, SwarmRuntime

        board_path = None
        if session.path is not None:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            board_path = session.path.with_suffix("") / "swarm" / f"{stamp}.jsonl"
        board = TaskBoard(board_path)
        started: list[tuple[str, Session, str | None]] = []

        async def factory(
            name: str, spec: ExpertSpec | None, registry: ToolRegistry, note: str
        ) -> tuple[Agent, Session]:
            label = f"swarm-{name}"
            child = create_child_session(session, label=label)
            model, worker_model, worker_effort, effort_notice = self._child_model_settings(
                session, spec
            )
            if effort_notice:
                self._on_notice(f"[@{name}] {effort_notice}")
            if model is not None:
                child.set_model(model)
            if spec is not None and spec.tools == "inspect":
                child.set_permission_state(
                    PermissionState(
                        sandbox=SandboxMode.READ_ONLY, approval=child.permission.approval
                    )
                )
            if worker_effort is not None and worker_effort != self._reasoning_effort:
                child.set_reasoning_effort(worker_effort)
            llm = self._llm
            if self._model_pool is not None and (
                worker_model is not None or worker_effort != self._reasoning_effort
            ):
                llm = self._model_pool.client_for(worker_model, reasoning_effort=worker_effort)
            session.subagent_sessions[child.id] = child
            session.record_subagent_started(
                child_id=child.id,
                label=label,
                description=f"蜂群成员 @{name}" + (f"（{spec.title}）" if spec else ""),
                model=worker_model,
            )
            started.append((label, child, worker_model))
            progress = session.subagents[child.id]
            progress["started_mono"] = time.monotonic()
            if worker_effort is not None:
                progress["reasoning_effort"] = worker_effort

            def status(phase: StatusPhase, detail: str) -> None:
                progress.update(phase=phase, detail=detail)
                if phase is StatusPhase.AWAITING_APPROVAL:
                    self._emit_status(StatusPhase.AWAITING_APPROVAL, detail)

            allowed_mcp = self._allowed_mcp_servers(spec)
            # spawn 已先裁剪专家工具再加入任务板，重复裁剪会丢失 task_complete 等工具。
            worker_registry = self._filter_child_registry(
                registry, spec=None, allowed_mcp=allowed_mcp
            )
            notes, child_mcp_notes = self._filter_child_notes(allowed_mcp, spec=spec)
            notes.append(note)
            if spec is not None:
                notes.append(self._expert_prompt(spec, session=session))
            agent = self._make_child_agent(
                child,
                label=label,
                llm=llm,
                model=worker_model,
                effort=worker_effort,
                registry=worker_registry,
                notes=notes,
                mcp_notes=child_mcp_notes,
                max_turns=self._max_turns,
                on_status=status,
                notice_label=f"@{name}",
            )
            return agent, child

        runtime = SwarmRuntime(
            board=board,
            registry=self._registry,
            experts=self._features.experts,
            factory=factory,
            max_workers=max_workers,
            on_notice=self._on_notice,
            on_event=session.record_telemetry,
            token_budget=token_budget,
        )
        session.swarm = runtime
        saved_registry = self._registry
        self._registry = self._registry.fork(extra=runtime.coordinator_tools())
        experts = ", ".join(self._features.experts) or "(none configured)"
        self._swarm_note = (
            COORDINATOR_NOTE
            + f"\nAvailable expert roles for swarm_spawn: {experts}. "
            + f"At most {runtime.max_workers} workers."
        )

        async def close() -> str:
            self._registry = saved_registry
            self._swarm_note = ""
            self._visible_registry = discovery_registry(
                saved_registry, defer_builtin=self._defer_builtin_tools
            )
            leftover = await runtime.close()
            for label, child, model in started:
                worker_name = label.removeprefix("swarm-")
                worker = runtime.workers.get(worker_name)
                if worker is not None and worker.state == "failed":
                    w_status = "failed"
                elif worker is not None and worker.state == "stopped" and worker.completed == 0:
                    w_status = "cancelled"
                else:
                    w_status = "completed"
                extra: dict[str, Any] = {"kind": "swarm_worker"}
                if worker is not None:
                    if worker.spec is not None:
                        extra["role"] = worker.spec.name
                    extra["isolation"] = "worktree" if worker.worktree is not None else "none"
                    extra["active_ms"] = worker.active_ms
                    extra["asleep_ms"] = worker.asleep_ms
                    extra["tasks_completed"] = worker.completed
                    if worker.worktree is not None:
                        extra["worktree"] = {"branch": worker.worktree.branch}
                with contextlib.suppress(Exception):
                    session.record_subagent_result(
                        child_id=child.id,
                        label=label,
                        description=f"蜂群成员 {label}",
                        status=w_status,
                        usage=child.usage,
                        model=model,
                        extra=extra,
                    )
            session.record_telemetry("swarm/completed", runtime.summary_metrics())
            return leftover

        self._close_swarm = close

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

    def _tools_meta(
        self, tools: list[ChatCompletionToolParam]
    ) -> tuple[str, str, int]:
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
        if isinstance(exc, AgentError) and exc.status is not None:
            return exc.status, exc.error_code or exc.status.value.upper()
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
        try:
            proc = await asyncio.create_subprocess_exec(
                "git",
                "diff",
                "--numstat",
                commit,
                cwd=self._registry.root,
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
    ) -> str:
        """运行一个用户任务并记录日志与结构化回合遥测（开始、结束、耗时分布、失败原因）。"""
        started = time.monotonic()
        self._turn_seq += 1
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
        self._active_turn = acc
        self._turn_did_edit = False
        self._turn_context_sig = None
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
        if self._checkpoints and session.depth == 0:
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
        try:
            try:
                if swarm_workers is not None:
                    self._open_swarm(session, swarm_workers)
                text = await self._run(session, question, attachments=attachments)
            finally:
                leftover = await self._shutdown_swarm()
            if leftover:
                text += f"\n\n{leftover}"
        except asyncio.CancelledError:
            turn_status = TurnStatus.CANCELLED
            error_code = "CANCELLED"
            _log.info("回合取消 session=%s 耗时%.2fs", session.id, time.monotonic() - started)
            raise
        except Exception as exc:
            turn_status, error_code = self._turn_error_status(exc)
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
            self._last_turn_summary = summary
            session.record_telemetry("turn/completed", summary)
            self._active_turn = prev_acc
            self._turn_did_edit = prev_did_edit
            self._turn_context_sig = prev_turn_ctx_sig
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
            self._registry, defer_builtin=self._defer_builtin_tools
        )
        is_read_only_agent = session.permission.sandbox is SandboxMode.READ_ONLY
        include_mutating = not is_read_only_agent
        can_delegate = not self._close_swarm and self._subagents.can_delegate(session.depth)
        has_runs = bool(self._subagent_runtime.list()) if can_delegate else False
        include_worktrees = False
        if (
            self._registry.remote is None
            and (
                session.depth == 0
                or (self._subagents.can_delegate(session.depth) and not is_read_only_agent)
            )
        ):
            include_worktrees = not self._defer_builtin_tools
            if not include_worktrees:
                with contextlib.suppress(Exception):
                    include_worktrees = bool(self._worktree_store.list())
        include_schedule = session.depth == 0
        tool_names = tuple(t.name for t in self._visible_registry.list_tools())
        cache_key = (
            id(self._visible_registry),
            tool_names,
            session.permission.sandbox,
            can_delegate,
            has_runs,
            session.depth,
            include_mutating,
            include_worktrees,
            include_schedule,
        )
        if cache_key == self._tools_cache_key and self._cached_tools_list is not None:
            return self._cached_tools_list
        tools = self._visible_registry.schemas(
            include_escalation=session.permission.sandbox is not SandboxMode.DANGER_FULL_ACCESS
        )
        tools.append(todo_tool_schema())
        tools.append(sleep_tool_schema())
        if include_schedule:
            tools.append(schedule_tool_schema())
        if can_delegate:
            tools.extend(
                delegation_schemas(
                    session.depth,
                    include_control=(not self._defer_builtin_tools) or has_runs,
                    include_mutating=include_mutating,
                )
            )
        if include_worktrees:
            tools.extend(worktree_tool_schemas(include_mutating=include_mutating))  # type: ignore[arg-type]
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
    ) -> str:
        """在会话里运行一个用户任务，返回模型的最终文本回答。

        如果会话里有 active 的 /goal 目标，每轮（一次完整的工具循环）结束后由独立
        评估器判断目标是否达成；未达成且护栏允许时自动注入续跑消息进入下一轮。
        """
        prompt = question
        self._last_status = None
        self._last_activity = None
        hooks = self._features.hooks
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
        pending_attachments: Sequence[Attachment] = attachments
        while True:
            text, tool_call_count = await self._run_round(
                session, prompt, attachments=pending_attachments
            )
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
            goal = session.goal
            if goal is None or goal.status is not GoalStatus.ACTIVE:
                return text

            self._emit_status(StatusPhase.EVALUATING, "")
            self._emit_activity(StatusActivity.VERIFYING, "")
            self._last_goal_masked_failure = None
            eval_started = time.monotonic()
            try:
                if goal.check_command:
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
            if evaluated.rounds >= self._goal_max_rounds:
                self._on_notice(
                    f"已达到目标轮数上限 {self._goal_max_rounds}，停止自动续跑；"
                    "目标保持 active，可继续发消息推进或 /goal clear 清除。"
                )
                return text
            if budget_hit:
                self._on_notice(
                    f"目标 token 预算已用尽（{used}/{evaluated.token_budget}），"
                    "停止自动续跑并标记为 budget_limited。"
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

    async def _run_round(
        self,
        session: Session,
        question: str,
        *,
        attachments: Sequence[Attachment] = (),
    ) -> tuple[str, int]:
        """运行一轮完整的工具循环，返回 (最终文本, 本轮执行过的工具调用数)。"""
        self._emit_status(StatusPhase.THINKING, "")
        self._emit_activity(StatusActivity.THINKING, "")
        if session.depth == 0 and session.path is not None:
            # 长命令输出留底到主会话目录；子代理共用注册表，ref 在整棵委派树内通用
            self._registry.context = replace(
                self._registry.context, spill_dir=session_spill_dir(session.path)
            )
        # 系统提示词不存进会话文件：每轮按当前权限状态和 active 目标重新生成
        environment = _session_environment(self._registry, session, persist=True)
        await self._prepare_instructions(session)
        can_delegate = self._subagents.can_delegate(session.depth)
        expert_note = self._features.expert_note() if can_delegate else None
        system_prompt = compose_system_prompt(
            session,
            self._registry,
            extension_notes=self._effective_prompt_notes(),
            can_delegate=can_delegate,
            expert_note=expert_note,
            environment=environment,
            instruction_cleaning=self._instruction_cleaning,
        )
        # 在追加新 user 消息前自动补齐上次中断遗留的悬空 tool_calls（调用方已持会话租约）
        recovery = recover_interrupted_session(session, persist=True, check_lease=False)
        if recovery.had_dangling:
            unknown_note = (
                f"（其中 {len(recovery.unknown_call_ids)} 项可能已产生副作用，结果未知）"
                if recovery.unknown_call_ids
                else ""
            )
            self._on_notice(
                f"已自动补齐上次中断遗留的 {len(recovery.repaired_call_ids)} 条工具调用记录"
                f"{unknown_note}。"
            )
        # 把用户这次的问题（或目标/续跑指令）记入会话历史（同时落盘）；有附件时按多模态结构保存
        session.append_message(
            cast(
                "ChatCompletionMessageParam",
                {"role": "user", "content": build_user_content(question, attachments)},
            )
        )
        if self._output_schema is not None:
            system_prompt += (
                "\n\n# Structured output\n"
                "When you give the final answer (no tool calls), return only a JSON value "
                "matching this JSON Schema:\n" + json.dumps(self._output_schema, ensure_ascii=False)
            )

        coordinating = self._close_swarm is not None
        system_prompt += self._swarm_note
        tools = self._turn_tools(session)
        self._emit_context_snapshot(session, system_prompt, tools)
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
        calibration_ratio = 1.0  # 实测 prompt_tokens / 本地估算比值，用于校准自动压缩保留预算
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
        try:
            # range(n) 产生 n 个轮次编号；这里最多循环 max_turns 次
            for _ in range(self._max_turns):
                self._inject_interjections(session)
                if not coordinating and self._close_swarm is not None:
                    coordinating = True
                    system_prompt += self._swarm_note
                    tools = self._turn_tools(session)
                    self._emit_context_snapshot(session, system_prompt, tools)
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
                                calibration_ratio=calibration_ratio,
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
                                self._read_cache.clear()
                                last_prompt_tokens = None
                                last_prompt_msg_count = 0
                                auto_compact_count += 1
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
                trimmed = build_request_messages(
                    system_prompt, session.messages, self._max_context_tokens
                )
                request_messages = trimmed.messages
                if self._supports_vision is False:
                    degraded: list[ChatCompletionMessageParam] = []
                    dropped_images = 0
                    for msg in request_messages:
                        content = cast(dict[str, Any], msg).get("content")
                        new_content, count = replace_images_for_text_model(
                            content, model=self._model or session.model or ""
                        )
                        if count:
                            dropped_images += count
                            copied = dict(cast(dict[str, Any], msg))
                            copied["content"] = new_content
                            degraded.append(cast("ChatCompletionMessageParam", copied))
                        else:
                            degraded.append(msg)
                    if dropped_images:
                        request_messages = degraded
                        if not notified_vision_drop:
                            target = self._model or session.model or "当前模型"
                            self._on_notice(
                                f"模型 {target} 不支持识图，本次请求已将 {dropped_images} 张图片"
                                "降级为文字占位（可用 /model 切换到支持识图的模型）。"
                            )
                            notified_vision_drop = True
                if self._active_turn is not None:
                    self._active_turn.add_harness("context_assembly", ms_since(ctx_started))
                was_trimmed = bool(
                    trimmed.dropped_turns
                    or trimmed.shortened_tool_messages
                    or trimmed.dropped_messages
                )
                if was_trimmed:
                    self._read_cache.clear()
                if was_trimmed and not notified_trim:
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
                    if not was_trimmed and usage.prompt_tokens > 0:
                        last_prompt_tokens = usage.prompt_tokens
                        last_prompt_msg_count = sent_msg_count
                        est_up = call_timings.get("estimated_prompt_tokens")
                        if est_up and est_up > 0:
                            calibration_ratio = usage.prompt_tokens / est_up
                    else:
                        last_prompt_tokens = None
                        last_prompt_msg_count = 0
                elif not notified_usage_missing:
                    # 服务端没有返回用量时只提示一次，不猜数字
                    self._on_notice("服务端没有返回 Token 用量。")
                    notified_usage_missing = True

                # 把模型回复记入会话历史（同时落盘）
                session.append_message(assistant_message(turn))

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
                results = await self._run_tool_batch(calls, session, repeats)
                if any(call.name in (SUBAGENT_TOOL_NAME, "swarm_start") for call in calls):
                    delegated_in_turn = True
                nudge = ""
                if (
                    can_delegate
                    and not coordinating
                    and not delegated_in_turn
                    and not parallel_nudge_sent
                ):
                    for call, result in zip(calls, results, strict=True):
                        if call.name == "ssh_exec" and not result.startswith("错误"):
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
                            "互不重叠的修改可同轮并发调用 `subagent`（选对应 `role`）；"
                            "≥3 项且存在依赖/共享事实时可调用 `swarm_start`。"
                        )
                        if len(calls) == 1:
                            nudge += "（请把 `todo_write` 与实际工具调用同批发出，勿单独占一轮。）"
                            todo_only_nudge_sent = True
                    elif len(ssh_hosts_in_turn) >= 2 or ssh_calls_in_turn >= 3:
                        nudge = (
                            "\n\n[并行提示] 本回合已多次执行远端 `ssh_exec`：若涉及多台主机或"
                            '多条独立排查假设，请同轮并发派发 `subagent(role="sys-triage")` '
                            "隔离采样并汇总结论。"
                        )
                todo_only_nudge = ""
                if (
                    not nudge
                    and not todo_only_nudge_sent
                    and len(calls) == 1
                    and calls[0].name == "todo_write"
                    and not results[0].startswith("错误")
                ):
                    todo_only_nudge = (
                        "\n\n[效率提示] 下次创建或更新 `todo_write` 时，请与首批/下一步实际"
                        "读取、搜索、编辑或验证工具同批发出，避免单独占一轮往返。"
                    )
                    todo_only_nudge_sent = True
                for idx, (call, result) in enumerate(zip(calls, results, strict=True)):
                    if call.name in (
                        "write_file",
                        "edit_file",
                        "multi_edit",
                    ) and not result.startswith("错误"):
                        did_write = True
                    content = result
                    if nudge and idx == len(results) - 1:
                        content += nudge
                        parallel_nudge_sent = True
                    elif todo_only_nudge and idx == len(results) - 1:
                        content += todo_only_nudge
                    # 工具结果作为 role=tool 的消息追加，tool_call_id 用来和上面的调用对应
                    session.append_message(
                        {"role": "tool", "tool_call_id": call.id, "content": content}
                    )
                stuck = next(
                    (
                        call
                        for call, result in zip(calls, results, strict=True)
                        if result.startswith(_STUCK_PREFIX)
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
            self._approval.end_turn()  # 本轮结束，关闭审批窗口

    async def _check_goal(self, session: Session, command: str) -> Any:
        """确定性验收（H10.3）：在当前沙箱策略下跑检查命令，退出码 0 且无掩盖失败才达成。"""
        from xsgent.agent.goal import GoalEvaluation
        from xsgent.agent.tools import _CURRENT_TELEMETRY

        policy = SandboxExecutionPolicy(
            mode=session.permission.sandbox,
            workspace_root=self._registry.root,
            additional_writable_roots=self._registry.additional_roots,
            session_id=session.id,
        )
        args_json = json.dumps({"command": command})
        meta = ToolExecMeta()
        cmd = meta.ensure_cmd(command)
        cmd.is_verify = True
        self._on_notice(f"运行验收命令：{command}")
        started = time.monotonic()
        tok = _CURRENT_TELEMETRY.set(meta)
        try:
            output = await self._registry.execute("run_command", args_json, policy=policy)
        except ToolError as exc:
            output = f"错误：{exc}"
            if meta.status is ToolStatus.OK:
                meta.status, meta.reason_code = classify_tool_error_text("run_command", output)
                meta.error_kind = classify_error(exc).value
        finally:
            _CURRENT_TELEMETRY.reset(tok)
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

    def _read_key(
        self, call: ToolCall
    ) -> tuple[tuple[str, int, int | None], tuple[int, int]] | None:
        """read_file 调用的去重键与文件当前 (mtime_ns, size)；不适用时返回 None。"""
        if call.name != "read_file":
            return None
        try:
            args = json.loads(call.arguments or "{}")
            path = (self._registry.root / str(args["path"])).resolve()
            remote = self._registry.remote
            if remote is not None:
                stamp = remote.call_sync("stat", {"path": str(path)})
                if not isinstance(stamp, list):
                    return None
                mtime_ns, size = int(stamp[0]), int(stamp[1])
            else:
                stat = path.stat()
                mtime_ns, size = stat.st_mtime_ns, stat.st_size
        except Exception:
            return None
        offset = args.get("offset") or 1
        limit = args.get("limit")
        if not isinstance(offset, int) or not (limit is None or isinstance(limit, int)):
            return None
        return (str(path), offset, limit), (mtime_ns, size)

    @staticmethod
    def _has_tool_result(session: Session, call_id: str) -> bool:
        return any(
            message.get("role") == "tool" and message.get("tool_call_id") == call_id
            for message in reversed(session.messages)
        )

    @staticmethod
    def _is_system_permission_interjection(text: str) -> bool:
        return text.startswith("[系统权限变更]") or text.startswith("我已把本会话权限切换为 ")

    def _drain_new_interjections(self) -> None:
        if self._take_interjections is None:
            return
        items = self._take_interjections()
        if items:
            self._buffered_interjections.extend(items)

    def _has_pending_user_interjection(self) -> bool:
        self._drain_new_interjections()
        return any(
            not self._is_system_permission_interjection(text)
            for text in self._buffered_interjections
        )

    def _inject_interjections(self, session: Session) -> None:
        """把回合中用户新输入的消息作为 user 消息插到下一次模型请求之前。

        只能插在“工具结果之后、下一次请求之前”：tool_calls 与 tool 结果必须成对相邻。
        """
        self._drain_new_interjections()
        if not self._buffered_interjections:
            return
        pending = self._buffered_interjections
        self._buffered_interjections = []
        for text in pending:
            is_sys_perm = self._is_system_permission_interjection(text)
            source = "system_permission" if is_sys_perm else "user"
            prefix = "[系统通知]" if is_sys_perm else "[用户在你工作时补充]"
            session.append_message({"role": "user", "content": f"{prefix} {text}"})
            if not is_sys_perm and self._active_turn is not None:
                self._active_turn.interjections += 1
            session.record_telemetry(
                "turn/interjection",
                {"step": self._current_step, "chars": len(text), "source": source},
            )
            self._on_notice(f"已把插话交给模型：{preview(text, 60)}")

    def _parallel_safe(self, call: ToolCall) -> bool:
        """只读工具、纯只读 shell 命令与一次性子代理可以和相邻同类调用并发执行。"""
        if call.name == SLEEP_TOOL_NAME:
            return False
        if call.name in (
            SUBAGENT_TOOL_NAME,
            AGENT_LIST_TOOL,
            AGENT_STATUS_TOOL,
            AGENT_LOGS_TOOL,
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
            if call.name != SUBAGENT_TOOL_NAME:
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
    ) -> list[str]:
        """执行同一条回复里的工具调用，按原顺序返回结果。

        相邻的只读调用（read_file / grep / outline / calculate …）和子代理并发执行，
        其余调用（写文件、命令、MCP、todo）按顺序逐个执行（审批也在其中进行）。
        """
        sigs = [RepeatGuard._signature(call) for call in calls]
        counts = [repeats.observe(call) for call in calls]
        stuck_sigs = {
            sig for sig, count in zip(sigs, counts, strict=True) if count >= REPEAT_STOP_AT
        }
        semaphore = asyncio.Semaphore(self._max_parallel_tools)
        settlement = ToolBatchSettlement(calls, registry=self._registry)
        notified_results: set[int] = set()

        async def run_one(index: int, batch_id: str, batch_size: int) -> tuple[str, str, int]:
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
                settlement.mark_finished(index, result, state=ToolCallState.DENIED)
            else:
                async with semaphore:  # 限流：同时执行的工具不超过 max_parallel_tools
                    tok_settle = _CURRENT_SETTLEMENT.set((settlement, index))
                    settlement.mark_running(index)
                    try:
                        result, exec_ms = await self._execute_tool_with_meta(
                            call,
                            session,
                            batch_id=batch_id,
                            batch_size=batch_size,
                            repeat_count=counts[index],
                        )  # 审批 + 执行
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
                        exec_ms = ms_since(item_started)
                    finally:
                        _CURRENT_SETTLEMENT.reset(tok_settle)
                if counts[index] >= REPEAT_WARN_AT:
                    result += RepeatGuard.warning(call, counts[index])
                settlement.mark_finished(index, result)
            self._on_tool_result(call, result)  # 展示结果
            notified_results.add(index)
            return result, activity_key, exec_ms

        results: list[str] = []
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
                batch_intervals: list[tuple[float, float]] = []
                tok_appr = _BATCH_APPROVAL_INTERVALS.set(batch_intervals)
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
                    approval_delta = merge_intervals_ms(batch_intervals)
                    if self._active_turn is not None and approval_delta:
                        self._active_turn.approval_wait_ms += approval_delta
                raw_wall = ms_since(batch_started)
                active_wall = max(0, raw_wall - approval_delta)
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
        gap_key = session.id if session is not None else (session_id or "__default__")
        prev_done_mono = self._last_llm_done_mono.get(gap_key)
        gap_ms = (
            None
            if prev_done_mono is None
            else max(0, round((started - prev_done_mono) * 1000))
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
        try:
            turn, usage = await self._collect_turn_inner(
                messages, tools, timings=timings, meta=call_meta
            )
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
                        "reasoning_effort": self._reasoning_effort,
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
                        "reasoning_effort": self._reasoning_effort,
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
                    "reasoning_effort": self._reasoning_effort,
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
                    "message_count": len(messages),
                    "tool_schema_count": len(tools),
                    "tool_calls_emitted": [call.name for call in turn.tool_calls],
                    "tool_call_ids": [call.id for call in turn.tool_calls],
                    "context_trimmed": trimmed_info
                    or {"dropped_turns": 0, "shortened_tools": 0, "dropped_messages": 0},
                    "prefix_changed": prefix_changed,
                    "prefix_changed_sections": list(prefix_changed_sections),
                },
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
        if usage is not None:
            self._on_step_usage(usage, elapsed)
        return turn, usage

    async def _collect_turn_inner(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam],
        *,
        timings: dict[str, int | None] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> tuple[AssistantTurn, TokenUsage | None]:
        """请求一轮模型回复：文本边收边通过回调输出，最后返回回复和用量。"""
        started = time.monotonic()
        complete: TurnComplete | None = None  # 保存最终事件
        responded = False  # 本轮首个可见文本到达时切到“生成中”
        first_token_at: float | None = None
        first_reasoning_at: float | None = None
        first_text_at: float | None = None
        first_tool_at: float | None = None
        down_chars = 0  # 已收到的正文 + 思考过程的字符总数
        down_ascii = 0  # 其中 ASCII 字符数（下行 token 估算用）
        last_down_tokens = 0  # 上次通知渲染器的下行估算值

        def update_down(chunk: str) -> None:
            """按累计字符更新下行估算（公式同 estimate_tokens），值变化时才回调。"""
            nonlocal down_chars, down_ascii, last_down_tokens
            down_chars += len(chunk)
            down_ascii += len(chunk.encode("ascii", "ignore"))
            estimated = (down_ascii // 3 + (down_chars - down_ascii) + 1) if down_chars else 0
            if estimated != last_down_tokens:
                last_down_tokens = estimated
                self._on_step_update(estimated, True)

        # stream_turn 产出两种事件：文本增量、轮次完成
        async for event in self._llm.stream_turn(messages, tools=tools):
            if isinstance(event, TextDelta):  # 文本增量
                now = time.monotonic()
                if first_token_at is None:
                    first_token_at = now
                if not responded:
                    first_text_at = now
                    _log.debug("模型首字延迟 %.2fs", now - started)
                    responded = True
                    self._emit_status(StatusPhase.RESPONDING, "")
                    self._emit_activity(StatusActivity.RESPONDING, "")
                update_down(event.text)
                self._on_text(event.text)  # 交给回调立即打印
            elif isinstance(event, ReasoningDelta):  # 推理模型的思考过程（不回传模型）
                now = time.monotonic()
                if first_token_at is None:
                    first_token_at = now
                if first_reasoning_at is None:
                    first_reasoning_at = now
                update_down(event.text)
                self._on_reasoning(event.text)
            elif isinstance(event, ToolCallDelta):  # 纯工具调用时也要切分思考与生成耗时
                now = time.monotonic()
                if first_token_at is None:
                    first_token_at = now
                if first_tool_at is None:
                    first_tool_at = now
            elif isinstance(event, TurnComplete):  # 这一轮结束
                complete = event
                if event.turn.reasoning:
                    _log.debug(
                        "模型思考过程 %d 字：%s",
                        len(event.turn.reasoning),
                        preview(event.turn.reasoning, 200),
                    )
        if timings is not None:
            finished = time.monotonic()
            output_candidates = [t for t in (first_text_at, first_tool_at) if t is not None]
            first_output_at = min(output_candidates) if output_candidates else None
            if first_token_at is not None:
                timings["ttft_ms"] = max(0, round((first_token_at - started) * 1000))
                timings["stream_gen_ms"] = max(0, round((finished - first_token_at) * 1000))
            if first_reasoning_at is not None:
                r_end = first_output_at if first_output_at is not None else finished
                timings["reasoning_ms"] = max(0, round((r_end - first_reasoning_at) * 1000))
            if first_output_at is not None:
                timings["generation_ms"] = max(0, round((finished - first_output_at) * 1000))
            elif first_token_at is None:
                # 无任何流式增量时，总耗时归入 ttft 尾段以避免空洞
                total_ms = max(0, round((finished - started) * 1000))
                timings["ttft_ms"] = total_ms
                timings["generation_ms"] = 0
        if complete is None:  # 正常不应发生：流结束却没有完整结果
            raise AgentError("模型响应意外结束：没有收到完整结果")
        if meta is not None:
            meta["finish_reason"] = getattr(complete, "finish_reason", None)
            meta["retry_count"] = int(getattr(complete, "retry_count", 0) or 0)
            meta["retry_backoff_ms"] = int(getattr(complete, "retry_backoff_ms", 0) or 0)
            meta["param_fallback_count"] = int(getattr(complete, "param_fallback_count", 0) or 0)
            raw_reasons = getattr(complete, "retry_reasons", ())
            meta["retry_reasons"] = [str(r) for r in raw_reasons] if raw_reasons else []
        return complete.turn, complete.usage

    async def _execute_tool(self, call: ToolCall, session: Session) -> str:
        """执行工具并记录遥测与日志（向后兼容入口）。"""
        result, _ = await self._execute_tool_with_meta(call, session)
        return result

    async def _execute_tool_with_meta(
        self,
        call: ToolCall,
        session: Session,
        *,
        batch_id: str = "",
        batch_size: int = 1,
        repeat_count: int = 1,
    ) -> tuple[str, int]:
        """执行工具并写入结构化 ``tool/executed`` 遥测（精确剥离审批等待与钩子耗时）。"""
        started = time.monotonic()
        _log.info("工具开始 session=%s %s 参数%d字节", session.id, call.name, len(call.arguments))
        _log.debug("工具参数 %s：%s", call.name, call.arguments)
        hooks = self._features.hooks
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
                    stats_for(session).record_tool(call.name, result, 0.0)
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
                    )
                    return result, 0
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
                exec_ms=max(0, ms_since(started) - meta.approval_wait_ms - pre_hook_ms),
                pre_hook_ms=pre_hook_ms,
                post_hook_ms=post_hook_ms,
            )
            _log.info("工具取消 %s 耗时%.2fs", call.name, time.monotonic() - started)
            raise
        duration_ms = ms_since(started)
        exec_ms = max(0, duration_ms - meta.approval_wait_ms - pre_hook_ms - post_hook_ms)
        if meta.status is ToolStatus.OK and result.startswith("错误"):
            meta.status, meta.reason_code = classify_tool_error_text(call.name, result)
        stats_for(session).record_tool(call.name, result, exec_ms / 1000)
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
        return result, exec_ms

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
            if meta.cmd is not None:
                acc.command_calls += 1
                if meta.status is ToolStatus.TIMEOUT:
                    acc.command_timeouts += 1
                elif meta.status not in (ToolStatus.OK, ToolStatus.CANCELLED):
                    acc.command_failures += 1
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
            "pre_hook_ms": pre_hook_ms,
            "post_hook_ms": post_hook_ms,
            "args_bytes": len(call.arguments),
            "output_chars": len(result),
            "repeat_count": repeat_count,
            "dedup_hit": meta.dedup_hit,
            "syntax_error_detected": meta.syntax_error_detected,
        }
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
        if meta.spill_ref is not None:
            payload["spill_ref"] = meta.spill_ref
        session.record_telemetry("tool/executed", payload)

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
        if call.name == "swarm_start":
            if (
                session.depth
                or not self._subagents.can_delegate(session.depth)
                or self._close_swarm
            ):
                return "错误：当前回合不能启动蜂群"
            try:
                args = StartSwarmArgs.model_validate_json(call.arguments or "{}")
            except ValidationError as exc:
                return f"错误：swarm_start 参数不合法：{exc}"
            limit = min(args.max_workers, self._subagents.max_active)
            self._open_swarm(session, limit, token_budget=args.token_budget)
            return f"已启用任务板，最多 {limit} 名成员。请创建任务并派遣成员。"
        if call.name == SUBAGENT_TOOL_NAME:
            if self._close_swarm:
                return "错误：蜂群运行中，请通过任务板派遣成员"
            return await self._run_subagent(call, session, meta=meta)
        if call.name in AGENT_CONTROL_TOOLS:
            return await self._run_agent_control_tool(call, session)
        if call.name in (
            "worktree_list",
            "worktree_status",
            "worktree_diff",
            "worktree_apply",
            "worktree_rm",
        ):
            return await self._run_worktree_tool(call, session)
        if call.name == TODO_TOOL_NAME:
            return self._write_todos(call, session)
        if call.name == SLEEP_TOOL_NAME:
            return await self._run_sleep_tool(call, session)
        if call.name == SCHEDULE_TOOL_NAME:
            return self._run_schedule_tool(call, session)
        try:
            escalation = parse_escalation(call.name, call.arguments, mode)
        except EscalationError as exc:
            if meta is not None:
                meta.status = ToolStatus.DENIED
                meta.reason_code = ReasonCode.ESCALATION_INVALID
            return f"错误：{exc}"

        tool = self._registry.get(call.name)
        if (
            tool is not None
            and tool.requires_approval
            and mode is not SandboxMode.DANGER_FULL_ACCESS
        ):
            # 外部工具（MCP）不经过本地沙箱：非 danger 模式下每次调用都要用户放行
            rule = approval_rule_for(call.name, call.arguments, None)
            was_remembered = (
                rule is not None
                and rule in session.approval_rules
                and session.permission.approval is not ApprovalPolicy.NEVER
            )
            request = self._approval.create_request(
                session_id=session.id,
                tool_name=call.name,
                call_id=call.id,
                reason=tool.approval_reason,
                display_reason=tool.approval_reason,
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
                outcome = await self._approval.request(request)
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
                return approval_denied_message(call.name, outcome)
            if settle_ctx is not None:
                settle_ctx[0].mark_running(settle_ctx[1])
            self._emit_status(StatusPhase.TOOL_RUNNING, call.name)
            self._emit_tool_activity(call)

        if escalation is not None:
            # 只有 allowed-once 才把策略临时放宽到目标模式
            rule = approval_rule_for(call.name, call.arguments, escalation.target)
            was_remembered = (
                rule is not None
                and rule in session.approval_rules
                and session.permission.approval is not ApprovalPolicy.NEVER
            )
            request = self._approval.create_request(
                session_id=session.id,
                tool_name=call.name,
                call_id=call.id,
                reason=escalation.justification,
                display_reason=escalation.justification,
                requested_mode=escalation.target,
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
                outcome = await self._approval.request(request)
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
                return approval_denied_message(call.name, outcome)
            if settle_ctx is not None:
                settle_ctx[0].mark_running(settle_ctx[1])
            mode = escalation.target
            self._emit_status(StatusPhase.TOOL_RUNNING, call.name)
            self._emit_tool_activity(call)

        read_key = self._read_key(call) if escalation is None else None
        if read_key is not None:
            cached = self._read_cache.get(read_key[0])
            if (
                cached is not None
                and cached[:2] == read_key[1]
                and self._has_tool_result(session, cached[2])
            ):
                if meta is not None:
                    meta.status = ToolStatus.DEDUP_HIT
                    meta.reason_code = ReasonCode.READ_DEDUP_HIT
                    meta.dedup_hit = True
                return (
                    f"（未重复读取）{json.loads(call.arguments).get('path')} "
                    f"自上次读取后没有变化，与本回合调用 {cached[2]} 的结果完全相同，"
                    "内容仍在上下文中，直接引用即可。"
                )

        def on_bg_exit(job: Any) -> None:
            session.record_telemetry(
                "bg_job/completed",
                {
                    "job_id": job.id,
                    "command_preview": " ".join(str(job.command).split())[:160],
                    "exit_code": job.returncode,
                    "duration_ms": ms_since(job.started),
                    "total_lines": job.total,
                    "killed_by_user": bool(getattr(job, "killed_by_user", False)),
                },
            )

        from xsgent.agent.tools import _CURRENT_BG_EXIT, _CURRENT_TELEMETRY

        tok_meta = _CURRENT_TELEMETRY.set(meta)
        tok_bg = _CURRENT_BG_EXIT.set(on_bg_exit if call.name == "run_command" else None)
        try:
            policy = SandboxExecutionPolicy(
                mode=mode,
                workspace_root=self._registry.root,
                additional_writable_roots=self._registry.additional_roots,
                session_id=session.id,
            )
            executor = self._registry if tool is not None else self._visible_registry
            result = await executor.execute(
                call.name,
                call.arguments,
                policy=policy,
            )
            if read_key is not None and not result.startswith("错误"):
                self._read_cache[read_key[0]] = (*read_key[1], call.id)
            elif call.name in ("write_file", "edit_file", "multi_edit"):
                self._read_cache.clear()  # 写过文件：保守起见全部失效
            return result
        except ToolError as exc:  # 工具可预期的失败（路径越界、文件不存在等）
            msg = f"错误：{exc}"
            if meta is not None and meta.status is ToolStatus.OK:
                meta.status, meta.reason_code = classify_tool_error_text(call.name, msg)
                meta.error_kind = classify_error(exc).value
            return msg
        except Exception as exc:  # 工具实现里的意外 bug 也不能让整个 Agent 崩掉
            _log.exception("工具 %s 执行时出现异常", call.name)
            if meta is not None:
                meta.status = ToolStatus.FAILED
                meta.reason_code = ReasonCode.TOOL_EXCEPTION
                meta.error_kind = classify_error(exc).value
            return f"错误：工具执行时出现异常（{type(exc).__name__}）：{exc}"
        finally:
            _CURRENT_TELEMETRY.reset(tok_meta)
            _CURRENT_BG_EXIT.reset(tok_bg)

    def _write_todos(self, call: ToolCall, session: Session) -> str:
        """todo_write：校验并整表覆盖会话任务清单，返回渲染后的清单。"""
        try:
            args = TodoWriteArgs.model_validate_json(call.arguments or "{}")
        except ValidationError as exc:
            return f"错误：todo_write 的参数不合法：{exc}"
        session.set_todos(args.todos)
        return render_todos(args.todos)

    async def _run_subagent(
        self, call: ToolCall, session: Session, *, meta: ToolExecMeta | None = None
    ) -> str:
        """执行一次一次性子代理调用：独立子会话，只把最终回答回传给父级。"""
        if not self._subagents.can_delegate(session.depth):
            if meta is not None:
                meta.status = ToolStatus.FAILED
                meta.reason_code = ReasonCode.SUBAGENT_DEPTH
            return (
                f"错误：SUBAGENT_DEPTH_EXCEEDED：当前深度 {session.depth} 已达上限 "
                f"{self._subagents.max_depth}，不能继续派生；请自己完成任务。"
            )
        try:
            args = SubagentArgs.model_validate_json(call.arguments or "{}")
        except ValidationError as exc:
            if meta is not None:
                meta.status = ToolStatus.FAILED
                meta.reason_code = ReasonCode.INVALID_ARGS
            return f"错误：subagent 的参数不合法：{exc}"

        spec: ExpertSpec | None = None
        if args.role:
            spec = self._features.experts.get(args.role)
            if spec is None:
                known = "、".join(self._features.experts) or "（未配置专家）"
                return f"错误：SUBAGENT_UNKNOWN_ROLE：没有专家 {args.role}；可用：{known}"
        isolation = args.isolation or (spec.isolation if spec is not None else "none")
        if args.worktree_id:
            isolation = "worktree"

        if isolation == "worktree" and self._registry.remote is not None:
            if meta is not None:
                meta.status = ToolStatus.FAILED
                meta.reason_code = ReasonCode.SUBAGENT_FAILED
            return (
                "错误：WORKTREE_UNSUPPORTED_REMOTE：远程工作区不支持 worktree 隔离。"
                ' 建议：改用 isolation="none" 串行修改。'
            )

        inherited_model, child_model, child_effort, effort_notice = self._child_model_settings(
            session, spec, model=args.model, effort=args.reasoning_effort
        )
        child_llm = self._llm
        if self._model_pool is not None:
            if child_model is not None or child_effort != self._reasoning_effort:
                try:
                    child_llm = self._model_pool.client_for(
                        child_model, reasoning_effort=child_effort
                    )
                except Exception as exc:
                    return (
                        f"错误：SUBAGENT_MODEL_UNAVAILABLE：无法为模型 {child_model} "
                        f"创建客户端（{type(exc).__name__}）：{exc}"
                    )
        elif child_model is not None and child_model != self._model:
            return (
                f"错误：SUBAGENT_MODEL_UNAVAILABLE：当前运行没有配置模型工厂，"
                f"不能为子代理使用模型 {child_model}；请省略 model 继承父级模型。"
            )

        if not self._subagents.try_acquire():
            return self._subagents.limit_error()
        slot_transferred = False
        try:
            label = self._subagents.next_label()
            if spec is not None:
                label = f"{spec.name}-{label.rsplit('-', 1)[-1]}"
            if effort_notice:
                self._on_notice(f"[{label}] {effort_notice}")
            allowed_mcp = self._allowed_mcp_servers(spec, args.mcp_servers)
            child_notes, child_mcp_notes = self._filter_child_notes(allowed_mcp, spec=spec)
            if spec is not None:
                child_notes.append(self._expert_prompt(spec, session=session))
            if args.write_scopes:
                scope_lines = "\n".join(f"- `{scope}`" for scope in args.write_scopes)
                child_notes.append(
                    "\n\n# Write Scope\n"
                    "Stay strictly within these assigned file/directory paths when editing or "
                    "creating files (read-only inspection outside them is fine):\n" + scope_lines
                )
            child_registry = self._filter_child_registry(
                self._registry, spec=spec, allowed_mcp=allowed_mcp
            )
            worktree_rec: WorktreeRecord | None = None
            if isolation == "worktree":
                from xsgent.agent.git_state import subpath_in_worktree

                try:
                    if args.worktree_id:
                        worktree_rec = await asyncio.to_thread(
                            self._worktree_store.reopen, args.worktree_id
                        )
                    else:
                        wt_label = f"wt-{args.task_id}" if args.task_id else f"wt-{label}"
                        worktree_rec = await asyncio.to_thread(
                            self._worktree_store.create,
                            wt_label,
                            session_id=session.id,
                            task_id=args.task_id,
                            write_scopes=list(args.write_scopes) if args.write_scopes else None,
                            remote=self._registry.remote,
                        )
                except (WorktreeError, OSError) as exc:
                    if isinstance(exc, WorktreeError):
                        return exc.to_tool_message()
                    return f"错误：SUBAGENT_WORKTREE_FAILED：{exc}；可改用 isolation=none。"
                child_registry = child_registry.fork(
                    root=subpath_in_worktree(worktree_rec.to_worktree(), self._registry.root)
                )
            model_parts: list[str] = []
            if child_model:
                model_parts.append(f"模型：{child_model}")
            if child_effort:
                model_parts.append(f"思考：{child_effort}")
            model_note = f"（{' · '.join(model_parts)}）" if model_parts else ""
            self._on_notice(f"子代理 {label} 开始：{args.description}{model_note}")

            try:
                child = create_child_session(session, label=label)
            except Exception as exc:
                return (
                    f"错误：SUBAGENT_SESSION_ERROR：无法创建子会话（{type(exc).__name__}）：{exc}"
                )
            if worktree_rec is not None:
                with contextlib.suppress(WorktreeError):
                    await asyncio.to_thread(
                        self._worktree_store.bind_owner,
                        worktree_rec.id,
                        child_id=child.id,
                        task_id=args.task_id,
                        label=label,
                    )
            # 显式参数、专家、全局子代理默认或父会话覆盖会写进子会话日志
            if inherited_model is not None:
                child.set_model(inherited_model)
            if spec is not None and spec.tools == "inspect":
                child.set_permission_state(
                    PermissionState(
                        sandbox=SandboxMode.READ_ONLY, approval=child.permission.approval
                    )
                )
            if args.reasoning_effort is not None or child_effort != self._reasoning_effort:
                child.set_reasoning_effort(child_effort if child_effort is not None else "auto")
            session.subagent_sessions[child.id] = child  # TUI 点开子代理时实时看内部调用
            started_extra: dict[str, Any] = {
                "parent_call_id": call.id,
                "kind": "subagent",
                "isolation": isolation,
                "depth": child.depth,
                "reasoning_effort": child_effort,
                "write_scopes": list(args.write_scopes or ()),
                "allowed_mcp": sorted(allowed_mcp) if allowed_mcp is not None else None,
                "keep_alive": args.keep_alive,
            }
            if worktree_rec is not None:
                started_extra["worktree_id"] = worktree_rec.id
                started_extra["worktree"] = {"id": worktree_rec.id, "branch": worktree_rec.branch}
            if args.task_id:
                started_extra["task_id"] = args.task_id
            if spec is not None:
                started_extra["role"] = spec.name
                started_extra["injected_skills"] = list(spec.skills)
            session.record_subagent_started(
                child_id=child.id,
                label=label,
                description=args.description,
                model=child_model,
                extra=started_extra,
            )
            if self._active_turn is not None:
                self._active_turn.subagents_spawned += 1
            progress = session.subagents[child.id]
            progress["started_mono"] = time.monotonic()
            if child_effort is not None:
                progress["reasoning_effort"] = child_effort
            if args.write_scopes:
                progress["write_scopes"] = list(args.write_scopes)
            if worktree_rec is not None:
                progress["worktree_id"] = worktree_rec.id

            child_max_turns = (
                min(self._max_turns, self._subagent_max_turns)
                if self._subagent_max_turns is not None
                else self._max_turns
            )
            requested_timeout = (
                args.timeout_seconds
                if args.timeout_seconds is not None
                else (spec.timeout_seconds if spec is not None else None)
            )
            effective_timeout = (
                min(float(requested_timeout), self._subagents.timeout_seconds)
                if requested_timeout is not None
                else self._subagents.timeout_seconds
            )

            snapshot_dir = (
                session.path.with_suffix("") / "agents" if session.path is not None else None
            )
            snapshot = AgentSnapshot(
                agent_id=label,
                child_id=child.id,
                parent_session_id=session.id,
                role=spec.name if spec is not None else None,
                description=args.description,
                model=child_model,
                reasoning_effort=child_effort,
                state="starting",
                phase="starting",
                keep_alive=args.keep_alive,
                worktree_id=worktree_rec.id if worktree_rec is not None else None,
                worktree_state=worktree_rec.state if worktree_rec is not None else None,
                task_id=args.task_id,
                child_session_path=str(child.path) if child.path is not None else None,
            )

            handle_ref: list[Any] = []
            last_answer_ref: list[str] = [""]
            last_error_ref: list[str | None] = [None]
            last_status_ref: list[str] = ["failed"]
            last_wt_note_ref: list[str] = [""]

            def child_status(phase: StatusPhase, detail: str) -> None:
                progress.update(phase=phase, detail=detail)
                if handle_ref:
                    h = handle_ref[0]
                    h.snapshot.phase = phase.value if hasattr(phase, "value") else str(phase)
                    h.snapshot.detail = detail
                    if phase is StatusPhase.AWAITING_APPROVAL:
                        h.snapshot.state = "awaiting_approval"
                    elif h.snapshot.state == "awaiting_approval":
                        h.snapshot.state = "running"
                if phase is StatusPhase.AWAITING_APPROVAL:
                    self._emit_status(StatusPhase.AWAITING_APPROVAL, detail)
                else:
                    self._emit_status(StatusPhase.TOOL_RUNNING, SUBAGENT_TOOL_NAME)

            def child_text(chunk: str) -> None:
                base = len(child.messages)
                current = progress.get("stream")
                text = current[1] if isinstance(current, tuple) and current[0] == base else ""
                progress["stream"] = (base, text + chunk)

            child_agent = self._make_child_agent(
                child,
                label=label,
                llm=child_llm,
                model=child_model,
                effort=child_effort,
                registry=child_registry,
                notes=child_notes,
                mcp_notes=child_mcp_notes,
                max_turns=child_max_turns,
                on_status=child_status,
                on_text=child_text,
            )

            def collect_partial_progress() -> tuple[str, int]:
                last_assistant = ""
                tool_steps = 0
                for msg in child.messages:
                    if msg.get("role") == "assistant":
                        tcs = msg.get("tool_calls")
                        if isinstance(tcs, list):
                            tool_steps += len(tcs)
                        c = msg.get("content")
                        if isinstance(c, str) and c.strip():
                            last_assistant = c.strip()
                if not last_assistant:
                    streamed = progress.get("stream")
                    if (
                        isinstance(streamed, tuple)
                        and len(streamed) == 2
                        and isinstance(streamed[1], str)
                    ):
                        last_assistant = streamed[1].strip()
                return last_assistant, tool_steps

            async def run_one_turn(
                prompt_text: str,
            ) -> tuple[Any, str, str | None, dict[str, int]]:
                sub_started_mono = time.monotonic()
                answer = ""
                t_status = "failed"
                t_error: str | None = None
                wt_note = ""
                wt_summary: dict[str, Any] | None = None
                if worktree_rec is not None and handle_ref and handle_ref[0].snapshot.turns > 1:
                    with contextlib.suppress(WorktreeError):
                        await asyncio.to_thread(self._worktree_store.reopen, worktree_rec.id)
                try:
                    async with asyncio.timeout(effective_timeout):
                        answer = await child_agent.run(child, prompt_text, trigger="subagent")
                    t_status = "completed"
                except TimeoutError:
                    t_status = "timeout"
                    t_error = f"超过 {effective_timeout:g} 秒被取消"
                except asyncio.CancelledError:
                    t_status = "cancelled"
                    t_error = "调用被取消"
                    raise
                except Exception as exc:
                    t_status = "failed"
                    t_error = f"{type(exc).__name__}：{exc}"
                finally:
                    if worktree_rec is not None:
                        wt_note, wt_summary = await self._close_worktree(
                            worktree_rec, label, args.description
                        )
                        with contextlib.suppress(WorktreeError):
                            cur = self._worktree_store.resolve(worktree_rec.id)
                            if handle_ref:
                                handle_ref[0].snapshot.worktree_state = cur.state
                            progress["worktree_state"] = cur.state
                    last_wt_note_ref[0] = wt_note
                    last_answer_ref[0] = answer
                    last_error_ref[0] = t_error
                    last_status_ref[0] = t_status
                    summary_text = answer.strip()[:MAX_SUBAGENT_SUMMARY_CHARS] or None
                    wall_ms = ms_since(sub_started_mono)
                    child_summary = child_agent._last_turn_summary
                    done_extra: dict[str, Any] = {
                        "parent_call_id": call.id,
                        "kind": "subagent",
                        "isolation": isolation,
                        "reasoning_effort": child_effort,
                        "wall_ms": wall_ms,
                    }
                    if spec is not None:
                        done_extra["role"] = spec.name
                    if isinstance(child_summary, dict):
                        t_info = child_summary.get("timing_ms")
                        if isinstance(t_info, dict):
                            done_extra["active_ms"] = t_info.get("active", wall_ms)
                            done_extra["approval_wait_ms"] = t_info.get("approval_wait", 0)
                            done_extra["llm_ms"] = t_info.get("llm_total", 0)
                            done_extra["tool_wall_ms"] = t_info.get("tool_wall", 0)
                        c_info = child_summary.get("counts")
                        if isinstance(c_info, dict):
                            done_extra["counts"] = c_info
                        if child_summary.get("error_code"):
                            done_extra["failure_code"] = child_summary["error_code"]
                    if t_status == "timeout":
                        done_extra["failure_code"] = ReasonCode.SUBAGENT_TIMEOUT.value
                        partial_text, partial_steps = collect_partial_progress()
                        has_wt_changes = bool(
                            wt_summary and int(wt_summary.get("changed_files", 0) or 0) > 0
                        )
                        done_extra["partial_result_preserved"] = bool(
                            partial_text or partial_steps or has_wt_changes
                        )
                        if not summary_text and partial_text:
                            summary_text = partial_text[:MAX_SUBAGENT_SUMMARY_CHARS]
                    elif t_status == "failed" and "failure_code" not in done_extra:
                        done_extra["failure_code"] = ReasonCode.SUBAGENT_FAILED.value
                    if worktree_rec is not None:
                        done_extra["worktree_id"] = worktree_rec.id
                        done_extra["worktree"] = wt_summary or {
                            "id": worktree_rec.id,
                            "branch": worktree_rec.branch,
                            "state": worktree_rec.state,
                            "changed_files": len(worktree_rec.changed_files),
                            "out_of_scope_files": list(worktree_rec.out_of_scope_files),
                            "merged": worktree_rec.state == "merged",
                            "conflict": worktree_rec.state == "conflict",
                            "empty_discarded": worktree_rec.state == "discarded",
                        }
                    if args.task_id:
                        done_extra["task_id"] = args.task_id
                    with contextlib.suppress(Exception):
                        session.record_subagent_result(
                            child_id=child.id,
                            label=label,
                            description=args.description,
                            status=t_status,
                            usage=child.usage,
                            summary=summary_text,
                            error=t_error,
                            model=child_model,
                            extra=done_extra,
                        )
                usage_dict = {
                    "prompt_tokens": child.usage.prompt_tokens,
                    "completion_tokens": child.usage.completion_tokens,
                    "total_tokens": child.usage.total_tokens,
                }
                return t_status, answer, t_error, usage_dict

            handle = self._subagent_runtime.register(
                snapshot,
                run_one_turn,
                on_close=child_agent.aclose,
                acquire_slot=self._subagents.try_acquire,
                release_slot=self._subagents.release,
                slot_held=True,
                snapshot_dir=snapshot_dir,
            )
            slot_transferred = True
        finally:
            if not slot_transferred:
                self._subagents.release()
        handle_ref.append(handle)
        task = self._subagent_runtime.start_turn(handle, args.instructions(args.prompt))

        if not args.wait:
            return json.dumps(
                {
                    "agent_id": label,
                    "child_id": child.id,
                    "worktree_id": worktree_rec.id if worktree_rec is not None else None,
                    "state": "running",
                    "keep_alive": args.keep_alive,
                    "next_action": (
                        f'可用 agent_wait(agent_ids=["{label}"]) 等待完成，'
                        f'或用 agent_logs(agent_id="{label}") 查看增量进展'
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )

        try:
            await task
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            raise
        status = last_status_ref[0]
        answer = last_answer_ref[0]
        error = last_error_ref[0]
        worktree_note = last_wt_note_ref[0]
        idle_note = (
            f"\n\n[agent] 句柄 {label} 已进入 idle 驻留（keep_alive=true），"
            f'可用 agent_send(agent_id="{label}", text=...) 继续追问。'
            if args.keep_alive and status == "completed"
            else ""
        )
        if status == "completed":
            self._on_notice(f"子代理 {label} 完成：{args.description}")
            return truncate_output(answer) + worktree_note + idle_note
        if status == "timeout":
            if meta is not None:
                meta.status = ToolStatus.TIMEOUT
                meta.reason_code = ReasonCode.SUBAGENT_TIMEOUT
            self._on_notice(f"子代理 {label} 超时：{args.description}")
            partial_note = ""
            last_assistant, tool_steps = collect_partial_progress()
            if last_assistant or tool_steps:
                excerpt = (
                    last_assistant[-1200:] if len(last_assistant) > 1200 else last_assistant
                )
                partial_note = (
                    f"\n[阶段性成果] 超时前已执行 {tool_steps} 次工具调用。"
                    + (f"\n最后输出摘要：\n{excerpt}" if excerpt else "")
                )
            return (
                f"错误：SUBAGENT_TIMEOUT：子代理 {label}（{args.description}）{error}，"
                "本次调用未完整结束。可以把任务拆小或参考下方阶段性成果继续。"
                + partial_note
            ) + worktree_note
        if meta is not None:
            meta.status = ToolStatus.FAILED
            meta.reason_code = ReasonCode.SUBAGENT_FAILED
        self._on_notice(f"子代理 {label} 失败：{args.description}")
        return (
            f"错误：SUBAGENT_FAILED：子代理 {label}（{args.description}）执行失败："
            f"{error or '未知错误'}；本次调用没有结果。"
        ) + worktree_note

    async def _run_agent_control_tool(self, call: ToolCall, session: Session) -> str:
        """执行 agent_list / status / logs / send / wait / stop 正交小工具。"""
        del session
        raw = call.arguments or "{}"
        try:
            if call.name == AGENT_LIST_TOOL:
                args = AgentListArgs.model_validate_json(raw)
                rows = self._subagent_runtime.list(state=args.state)
                if not rows:
                    return "当前会话没有子代理句柄。"
                return json.dumps(rows, ensure_ascii=False, indent=2)
            if call.name == AGENT_STATUS_TOOL:
                args = AgentIdArgs.model_validate_json(raw)
                return json.dumps(
                    self._subagent_runtime.status(args.agent_id), ensure_ascii=False, indent=2
                )
            if call.name == AGENT_LOGS_TOOL:
                args = AgentLogsArgs.model_validate_json(raw)
                return json.dumps(
                    self._subagent_runtime.logs(args.agent_id, since=args.since, tail=args.tail),
                    ensure_ascii=False,
                    indent=2,
                )
            if call.name == AGENT_SEND_TOOL:
                args = AgentSendArgs.model_validate_json(raw)
                return json.dumps(
                    self._subagent_runtime.send(args.agent_id, args.text, wake=args.wake),
                    ensure_ascii=False,
                    indent=2,
                )
            if call.name == AGENT_WAIT_TOOL:
                args = AgentWaitArgs.model_validate_json(raw)
                res = await self._subagent_runtime.wait(
                    args.agent_ids, until=args.until, timeout_seconds=float(args.timeout_seconds)
                )
                return json.dumps(res, ensure_ascii=False, indent=2)
            if call.name == AGENT_STOP_TOOL:
                args = AgentStopArgs.model_validate_json(raw)
                res = await self._subagent_runtime.stop(args.agent_id, close=args.close)
                return json.dumps(res, ensure_ascii=False, indent=2)
        except ValidationError as exc:
            return f"错误：{call.name} 的参数不合法：{exc}"
        except AgentControlError as exc:
            return exc.to_tool_message()
        return f"错误：未知子代理控制工具 {call.name}"

    async def _run_worktree_tool(self, call: ToolCall, session: Session) -> str:
        """执行 worktree_list / status / diff / apply / rm 正交小工具。"""
        raw = call.arguments or "{}"
        mode = session.permission.sandbox
        try:
            if call.name == "worktree_list":
                args = WorktreeListArgs.model_validate_json(raw)
                rows = await asyncio.to_thread(self._worktree_store.list, include_all=args.all)
                return _format_worktree_list(rows)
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
                    data = await asyncio.to_thread(
                        self._worktree_store.apply,
                        args.worktree_id,
                        check_only=args.check_only,
                        cleanup=args.cleanup,
                        session_id=session.id,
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
            if op == "agent.list":
                return {
                    "ok": True,
                    "data": self._subagent_runtime.list(state=args.get("state")),
                    "error": None,
                    "next_action": None,
                }
            if op == "agent.status":
                return {
                    "ok": True,
                    "data": self._subagent_runtime.status(str(args["agent_id"])),
                    "error": None,
                    "next_action": None,
                }
            if op == "agent.logs":
                return {
                    "ok": True,
                    "data": self._subagent_runtime.logs(
                        str(args["agent_id"]),
                        since=int(args.get("since", 0)),
                        tail=int(args.get("tail", 15)),
                    ),
                    "error": None,
                    "next_action": None,
                }
            if op == "agent.send":
                return {
                    "ok": True,
                    "data": self._subagent_runtime.send(
                        str(args["agent_id"]),
                        str(args["text"]),
                        wake=bool(args.get("wake", True)),
                    ),
                    "error": None,
                    "next_action": None,
                }
            if op == "agent.wait":
                raw_ids = args.get("agent_ids") or []
                data = await self._subagent_runtime.wait(
                    [str(x) for x in raw_ids],
                    until=args.get("until", "done"),
                    timeout_seconds=float(args.get("timeout_seconds", 300)),
                )
                return {"ok": True, "data": data, "error": None, "next_action": None}
            if op == "agent.stop":
                data = await self._subagent_runtime.stop(
                    str(args["agent_id"]), close=bool(args.get("close", False))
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
