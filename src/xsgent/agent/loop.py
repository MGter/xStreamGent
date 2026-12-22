"""Agent 主循环：反复调用模型、执行工具，直到模型给出最终文本回答。"""

from __future__ import annotations

import asyncio  # 同一轮的多个一次性子代理并发执行
import contextlib  # 蜂群收尾时忽略记录失败
import json  # 解析模型给的原始参数以校验升权字段
import logging  # 运行日志（见 xsgent/logs.py）
import re  # 解析验收命令的退出码
import time  # 回合、模型请求与工具的耗时
from collections.abc import Callable, Sequence  # 回调函数与提示词片段的类型标注
from dataclasses import replace  # 更新工具上下文（留底目录）
from pathlib import Path  # 工作区根目录
from typing import TYPE_CHECKING, Any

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
    compact_session,
    needs_auto_compaction,
)
from xsgent.agent.context import build_request_messages  # 上下文预算裁剪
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
from xsgent.agent.permissions import (  # 权限状态与模式比较
    SandboxMode,
    is_wider_mode,
)
from xsgent.agent.result_tools import session_spill_dir  # 长命令输出的留底目录
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy  # 逐调用沙箱策略
from xsgent.agent.session import Session, create_child_session  # 会话：历史、用量、持久化
from xsgent.agent.stats import stats_for  # /stats 效率统计
from xsgent.agent.structured import parse_structured_text, repair_message  # 结构化输出校验
from xsgent.agent.subagent import (  # 一次性子代理：参数、容量池与提示词
    SUBAGENT_SYSTEM_NOTE,
    SUBAGENT_TOOL_NAME,
    SubagentArgs,
    SubagentManager,
    subagent_tool_schema,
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
from xsgent.config import (  # 默认上下文预算、压缩保留量、轮数与子代理限制
    DEFAULT_COMPACT_KEEP_TOKENS,
    DEFAULT_MAX_ACTIVE_SUBAGENTS,
    DEFAULT_MAX_CONTEXT_TOKENS,
    DEFAULT_MAX_PARALLEL_TOOLS,
    DEFAULT_MAX_SUBAGENT_DEPTH,
    DEFAULT_MAX_TURNS,
    DEFAULT_STRUCTURED_MAX_ATTEMPTS,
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
from xsgent.status import StatusPhase  # 任务活动阶段（展示派生状态）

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


# 子代理完成事件里保存的最终回答摘要最多多少字符（只用于审计，不进入父上下文）
MAX_SUBAGENT_SUMMARY_CHARS = 200


class ModelPool:
    """委派树内按模型名复用 LLM 客户端；默认模型直接复用根会话的客户端。

    只有通过工厂创建的额外模型客户端归池管理，`aclose()` 时统一关闭；
    根会话自己的客户端仍由创建者（CLI 回合函数）关闭。
    """

    def __init__(
        self,
        factory: Callable[[str], LLM],
        *,
        default_model: str | None,
        default_llm: LLM,
    ) -> None:
        self._factory = factory
        self._default_model = default_model
        self._default_llm = default_llm
        self._clients: dict[str, LLM] = {}

    def client_for(self, model: str | None) -> LLM:
        """取某个模型的客户端：默认模型复用主客户端，其余按需创建并缓存。"""
        if model is None or model == self._default_model:
            return self._default_llm
        client = self._clients.get(model)
        if client is None:
            client = self._factory(model)
            self._clients[model] = client
        return client

    async def aclose(self) -> None:
        """关闭所有由工厂创建的额外模型客户端（不动主客户端）。"""
        clients = list(self._clients.values())
        self._clients.clear()
        for client in clients:
            await client.aclose()


class AgentError(RuntimeError):
    """Agent 循环无法继续时抛出的错误，例如达到最大轮数。"""


# Stop 钩子最多让同一回合续跑几次（防止钩子与模型互相打转）
MAX_STOP_HOOK_ROUNDS = 3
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


ESCALATION_TOOLS = frozenset({"write_file", "edit_file", "run_command"})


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


def _environment_for(registry: ToolRegistry) -> str:
    """环境信息：本地工作区现场采集；远程工作区取远端宿主采集的（会话内缓存）。"""
    if registry.remote is not None:
        try:
            return registry.remote.environment_note()
        except Exception as exc:
            _log.info("远端环境信息采集失败：%s", exc)
            return (
                f"\n\n# Environment\n- Remote workspace via SSH: {registry.remote.target.display()}"
            )
    return environment_note(registry.root)


def compose_system_prompt(
    session: Session,
    registry: ToolRegistry,
    *,
    extension_notes: Sequence[str] = (),
    can_delegate: bool = False,
    environment: str | None = None,
    instruction_cleaning: InstructionCleaning | None = None,
) -> str:
    """按会话当前状态拼出系统提示词。Agent 每轮用它，TUI / ``/prompt`` 预览也用它，保证一致。

    environment 为 None 时现场采集一次环境信息（Agent 会在会话内缓存后传入）。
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
    return build_system_prompt(
        session.permission,
        agent_name=session.agent_name,
        user_name=session.user_name,
        sandbox_backend=sandbox_backend,
        goal_note=goal_note,
        subagent_note=SUBAGENT_SYSTEM_NOTE if can_delegate else None,
        extension_notes=extension_notes,
        persona_note=persona_prompt_note(),  # 每轮重读 SOUL.md / USER.md，改完即生效
        # 每轮重读 AGENTS.md；过长的文件用清洗缓存替代
        project_note=_project_note(registry.root, session.depth, registry, instruction_cleaning),
        environment_note=environment if environment is not None else _environment_for(registry),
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
        max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,  # 上下文预算（估算 Token）
        compact_keep_tokens: int = DEFAULT_COMPACT_KEEP_TOKENS,  # 压缩后保留的最近原文量
        auto_compact: bool = True,  # 接近预算时是否自动压缩历史
        judge_llm: LLM | None = None,  # /goal 评估器用的模型客户端（默认同主循环）
        goal_max_rounds: int = DEFAULT_GOAL_MAX_ROUNDS,  # 单个目标最多自动推进轮数
        max_subagent_depth: int = DEFAULT_MAX_SUBAGENT_DEPTH,  # 子代理最大嵌套深度
        max_active_subagents: int = DEFAULT_MAX_ACTIVE_SUBAGENTS,  # 同时活跃子代理上限
        subagent_timeout_seconds: float = DEFAULT_SUBAGENT_TIMEOUT_SECONDS,  # 单次子代理超时
        max_parallel_tools: int = DEFAULT_MAX_PARALLEL_TOOLS,  # 并发只读工具上限（信号量）
        output_schema: dict[str, Any] | None = None,  # 最终回答的 JSON Schema（可选）
        structured_max_attempts: int = DEFAULT_STRUCTURED_MAX_ATTEMPTS,  # 结构化输出最多尝试次数
        subagent_manager: SubagentManager | None = None,  # 树内共享的容量池（子代理继承）
        agent_label: str = "main",  # 审批等事件里的执行者来源标签
        model: str | None = None,  # 当前执行者使用的模型名（用于子代理继承/切换）
        llm_factory: Callable[[str], LLM] | None = None,  # 按模型名创建客户端的工厂
        model_pool: ModelPool | None = None,  # 树内共享的模型客户端池（子代理继承）
        extra_prompt_notes: Sequence[str] = (),  # 扩展（插件/MCP）追加的系统提示词片段
        take_interjections: Callable[[], list[str]] | None = None,  # 回合中用户插话（H6）
        checkpoints: bool = False,  # 每个用户回合开始前给工作区打 git 检查点（H9）
        features: AgentFeatures | None = None,  # 专家、skill、钩子（扩展层装配，子代理继承）
        instruction_cleaning: InstructionCleaning | None = None,  # 过长项目指令清洗（None 关闭）
        cleaning_llm: LLM | None = None,  # 清洗用的模型客户端（默认同主循环）
        on_text: OnText = _ignore_text,  # 流式文本回调
        on_reasoning: OnReasoning = _ignore_reasoning,  # 推理模型思考过程回调
        on_tool_call: OnToolCall = _ignore_tool_call,  # 工具调用展示回调
        on_tool_result: OnToolResult = _ignore_tool_result,  # 工具结果展示回调
        on_usage: OnUsage = _ignore_usage,  # Token 用量回调
        on_notice: OnNotice = _ignore_notice,  # 提示信息回调
        on_status: OnStatus = _ignore_status,  # 阶段/工具状态回调
    ) -> None:
        # 开头的 * 表示后面的参数都必须按名字传（如 Agent(llm=..., registry=...)）
        self._llm = llm
        self._registry = registry
        self._approval = approval_service
        self._max_turns = max_turns
        self._max_context_tokens = max_context_tokens
        self._compact_keep_tokens = compact_keep_tokens
        self._auto_compact = auto_compact
        self._judge_llm = judge_llm if judge_llm is not None else llm
        self._instruction_cleaning = instruction_cleaning
        self._cleaning_llm = cleaning_llm if cleaning_llm is not None else llm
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
        self._agent_label = agent_label
        self._model = model
        if max_parallel_tools < 1:
            raise ValueError("max_parallel_tools 必须是正整数")
        if structured_max_attempts < 1:
            raise ValueError("structured_max_attempts 必须是正整数")
        self._max_parallel_tools = max_parallel_tools
        self._output_schema = dict(output_schema) if output_schema is not None else None
        self._structured_max_attempts = structured_max_attempts
        self._extra_prompt_notes = tuple(extra_prompt_notes)
        self._take_interjections = take_interjections
        self._checkpoints = checkpoints
        self._features = features if features is not None else AgentFeatures()
        # 重复读取去重（H10.6）：(路径, offset, limit) → (mtime_ns, size, 首次读取的 call id)。
        # 只在本 Agent 回合内有效；压缩或请求裁剪丢过内容后清空，保证“上次结果仍在上下文里”。
        self._read_cache: dict[tuple[str, int, int | None], tuple[int, int, str]] = {}
        if model_pool is not None:
            self._model_pool: ModelPool | None = model_pool
            self._owns_model_pool = False
        elif llm_factory is not None:
            self._model_pool = ModelPool(llm_factory, default_model=model, default_llm=llm)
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
        self._environment_note: str | None = None  # 首次回合时采集一次并缓存

    def _emit_status(self, phase: StatusPhase, detail: str = "") -> None:
        """发状态事件；相邻重复的（阶段, detail）不重复通知。"""
        key = (phase, detail)
        if self._last_status == key:
            return
        self._last_status = key
        self._on_status(phase, detail)

    async def aclose(self) -> None:
        """关闭本 Agent 拥有的额外模型客户端（根会话创建的才会被关闭）。"""
        if self._owns_model_pool and self._model_pool is not None:
            await self._model_pool.aclose()

    async def run_swarm(self, session: Session, goal: str, *, max_workers: int) -> str:
        """/swarm：本 Agent 作为协调者，带一组常驻 worker 围绕任务板完成目标。"""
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
            model = (spec.model if spec is not None else None) or session.model
            if model is not None:
                child.set_model(model)
            llm = self._llm
            if self._model_pool is not None and model is not None:
                llm = self._model_pool.client_for(model)
            session.subagent_sessions[child.id] = child
            session.record_subagent_started(
                child_id=child.id,
                label=label,
                description=f"蜂群成员 @{name}" + (f"（{spec.title}）" if spec else ""),
                model=model or self._model,
            )
            started.append((label, child, model or self._model))
            progress = session.subagents[child.id]

            def status(phase: StatusPhase, detail: str) -> None:
                progress.update(phase=phase, detail=detail)
                if phase is StatusPhase.AWAITING_APPROVAL:
                    self._emit_status(StatusPhase.AWAITING_APPROVAL, detail)

            notes = [*self._extra_prompt_notes, note]
            if spec is not None:
                notes.append(self._expert_prompt(spec))
            agent = Agent(
                llm=llm,
                judge_llm=self._judge_llm,
                registry=registry,
                approval_service=self._approval.child(child),
                max_turns=self._max_turns,
                max_context_tokens=self._max_context_tokens,
                compact_keep_tokens=self._compact_keep_tokens,
                auto_compact=self._auto_compact,
                subagent_manager=self._subagents,
                agent_label=label,
                model=model or self._model,
                model_pool=self._model_pool,
                extra_prompt_notes=notes,
                features=self._features,
                instruction_cleaning=self._instruction_cleaning,
                cleaning_llm=self._cleaning_llm,
                on_notice=lambda message: self._on_notice(f"[@{name}] {message}"),
                on_status=status,
            )
            return agent, child

        runtime = SwarmRuntime(
            board=board,
            registry=self._registry,
            experts=self._features.experts,
            factory=factory,
            max_workers=max_workers,
            on_notice=self._on_notice,
        )
        session.swarm = runtime
        saved_registry, saved_notes = self._registry, self._extra_prompt_notes
        self._registry = self._registry.fork(extra=runtime.coordinator_tools())
        experts = ", ".join(self._features.experts) or "(none configured)"
        self._extra_prompt_notes = (
            *saved_notes,
            COORDINATOR_NOTE
            + f"\nAvailable expert roles for swarm_spawn: {experts}. "
            + f"At most {runtime.max_workers} workers.",
        )
        try:
            answer = await self.run(session, f"[/swarm] 目标：{goal}")
        finally:
            self._registry, self._extra_prompt_notes = saved_registry, saved_notes
            leftover = await runtime.close()
            for label, child, model in started:
                with contextlib.suppress(Exception):
                    session.record_subagent_result(
                        child_id=child.id,
                        label=label,
                        description=f"蜂群成员 {label}",
                        status="completed",
                        usage=child.usage,
                        model=model,
                    )
        return answer + (f"\n\n{leftover}" if leftover else "")

    async def run(self, session: Session, question: str) -> str:
        """运行一个用户任务并记录日志（开始、结束、耗时、失败原因）。"""
        started = time.monotonic()
        _log.info(
            "回合开始 session=%s agent=%s 输入%d字：%s",
            session.id,
            self._agent_label or "main",
            len(question),
            preview(question),
        )
        _log.debug("回合输入全文 session=%s：%s", session.id, question)
        if self._checkpoints and session.depth == 0:
            await self._checkpoint(session, question)
        try:
            text = await self._run(session, question)
        except asyncio.CancelledError:
            _log.info("回合取消 session=%s 耗时%.2fs", session.id, time.monotonic() - started)
            raise
        except Exception as exc:
            _log.warning(
                "回合失败 session=%s 耗时%.2fs：%s",
                session.id,
                time.monotonic() - started,
                exc,
                exc_info=not isinstance(exc, AgentError),
            )
            raise
        _log.info(
            "回合结束 session=%s 耗时%.2fs 回答%d字 累计tokens=%d",
            session.id,
            time.monotonic() - started,
            len(text),
            session.usage.total_tokens,
        )
        return text

    async def _run(self, session: Session, question: str) -> str:
        """在会话里运行一个用户任务，返回模型的最终文本回答。

        如果会话里有 active 的 /goal 目标，每轮（一次完整的工具循环）结束后由独立
        评估器判断目标是否达成；未达成且护栏允许时自动注入续跑消息进入下一轮。
        """
        prompt = question
        self._last_status = None
        hooks = self._features.hooks
        if hooks is not None:
            decision = await hooks.user_prompt(session.id, question)
            if decision.block:
                raise AgentError(f"UserPromptSubmit 钩子拦截了这条输入：{decision.text}")
            if decision.text:
                prompt = f"{question}\n\n[hook 补充上下文]\n{decision.text}"
        stop_rounds = 0
        while True:
            text, tool_call_count = await self._run_round(session, prompt)
            if hooks is not None and stop_rounds < MAX_STOP_HOOK_ROUNDS:
                decision = await hooks.stop(session.id, text)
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

            verdict = evaluation.verdict
            reason_text = evaluation.reason or "（无说明）"
            if verdict is Verdict.MET:
                finished = session.record_goal_evaluation(
                    verdict, evaluation.reason, status=GoalStatus.COMPLETE
                )
                self._on_notice(f"目标达成（第 {finished.rounds} 轮）：{finished.objective}")
                return text
            if verdict is Verdict.IMPOSSIBLE:
                session.record_goal_evaluation(
                    verdict, evaluation.reason, status=GoalStatus.IMPOSSIBLE
                )
                self._on_notice(f"目标被评估为无法达成：{reason_text}；已停止自动推进。")
                return text

            evaluated = session.record_goal_evaluation(verdict, evaluation.reason)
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
            used = session.goal_tokens_used
            if evaluated.token_budget is not None and used >= evaluated.token_budget:
                session.set_goal_status(GoalStatus.BUDGET_LIMITED)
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
            session.record_usage(usage)  # 清洗也是真实模型调用，计入会话用量
            self._on_usage(usage, session.usage)

        def started(path: Path) -> None:
            self._emit_status(StatusPhase.COMPACTING, f"清洗项目指令 {path.name}")

        try:
            outcomes = await ensure_cleaned(
                self._registry.root,
                cleaning,
                self._cleaning_llm,
                on_usage=record,
                on_start=started,
            )
        finally:
            self._emit_status(StatusPhase.THINKING, "")
        for outcome in outcomes:
            message = describe_outcome(outcome)
            if message:
                self._on_notice(message)

    async def _run_round(self, session: Session, question: str) -> tuple[str, int]:
        """运行一轮完整的工具循环，返回 (最终文本, 本轮执行过的工具调用数)。"""
        self._emit_status(StatusPhase.THINKING, "")
        if session.depth == 0 and session.path is not None:
            # 长命令输出留底到主会话目录；子代理共用注册表，ref 在整棵委派树内通用
            self._registry.context = replace(
                self._registry.context, spill_dir=session_spill_dir(session.path)
            )
        # 系统提示词不存进会话文件：每轮按当前权限状态和 active 目标重新生成
        if self._environment_note is None:
            self._environment_note = _environment_for(self._registry)
        await self._prepare_instructions(session)
        expert_note = (
            self._features.expert_note() if self._subagents.can_delegate(session.depth) else None
        )
        system_prompt = compose_system_prompt(
            session,
            self._registry,
            extension_notes=(
                (*self._extra_prompt_notes, expert_note)
                if expert_note
                else self._extra_prompt_notes
            ),
            can_delegate=self._subagents.can_delegate(session.depth),
            environment=self._environment_note,
            instruction_cleaning=self._instruction_cleaning,
        )
        # 把用户这次的问题（或目标/续跑指令）记入会话历史（同时落盘）
        session.append_message({"role": "user", "content": question})
        if self._output_schema is not None:
            system_prompt += (
                "\n\n# Structured output\n"
                "When you give the final answer (no tool calls), return only a JSON value "
                "matching this JSON Schema:\n"
                + json.dumps(self._output_schema, ensure_ascii=False)
            )

        tools: list[ChatCompletionToolParam] = self._registry.schemas(  # 工具描述，发给模型
            include_escalation=(session.permission.sandbox is not SandboxMode.DANGER_FULL_ACCESS)
        )
        tools.append(todo_tool_schema())
        if self._subagents.can_delegate(session.depth):
            tools.append(subagent_tool_schema())
        notified_trim = False  # 上下文裁剪提示只打印一次
        notified_usage_missing = False  # 用量缺失提示只打印一次
        auto_compact_disabled = False  # 本回合自动压缩失败/无进展后不再重试
        tool_call_count = 0  # 本轮实际处理过的工具调用数（无工具回合不自动续跑）
        structured_attempts = 0  # 结构化输出已尝试次数（最终回答校验失败时重试）
        repeats = RepeatGuard()  # 相同调用反复出现时提醒/止损

        self._approval.begin_turn()  # 本轮内才允许发起审批
        try:
            # range(n) 产生 n 个轮次编号；这里最多循环 max_turns 次
            for _ in range(self._max_turns):
                self._inject_interjections(session)
                # 历史接近预算时先把较早对话压成交接摘要（保留最近原文），
                # 避免直接在请求里丢掉较早轮次；失败则退回下面的请求裁剪。
                if (
                    self._auto_compact
                    and not auto_compact_disabled
                    and needs_auto_compaction(session, system_prompt, self._max_context_tokens)
                ):
                    self._emit_status(StatusPhase.COMPACTING, "")
                    try:
                        compacted = await compact_session(
                            self._llm,
                            session,
                            max_context_tokens=self._max_context_tokens,
                            keep_tokens=self._compact_keep_tokens,
                            trigger="auto",
                        )
                    except CompactionError as exc:
                        auto_compact_disabled = True
                        self._on_notice(f"自动压缩上下文失败，继续使用请求裁剪：{exc}")
                    else:
                        if compacted is None:
                            auto_compact_disabled = True
                        else:
                            self._read_cache.clear()
                            self._on_notice(
                                "上下文接近预算：已将较早的 "
                                f"{compacted.summarized_messages} 条消息压缩为交接摘要"
                                f"（{compacted.summary_chars} 字符），"
                                f"保留最近 {compacted.kept_messages} 条消息原文。"
                            )

                # 压缩结束或无需压缩：下一轮模型请求前回到“思考中”
                self._emit_status(StatusPhase.THINKING, "")

                # 按上下文预算构造本次请求的消息；历史完整保留在 session 里，只裁剪请求视图
                trimmed = build_request_messages(
                    system_prompt, session.messages, self._max_context_tokens
                )
                if (
                    trimmed.dropped_turns
                    or trimmed.shortened_tool_messages
                    or trimmed.dropped_messages
                ):
                    self._read_cache.clear()
                if (
                    trimmed.dropped_turns
                    or trimmed.shortened_tool_messages
                    or trimmed.dropped_messages
                ) and not notified_trim:
                    self._on_notice(
                        "上下文接近预算：省略了 "
                        f"{trimmed.dropped_turns} 个较早轮次，缩短了 "
                        f"{trimmed.shortened_tool_messages} 条工具输出，丢弃了 "
                        f"{trimmed.dropped_messages} 条较早消息。"
                    )
                    notified_trim = True

                # 请求模型并收齐这一轮结果（同时拿到这一轮的 Token 用量）
                cache_note = stats_for(session).record_prompt(system_prompt, tools)
                if cache_note is not None:
                    _log.info("前缀缓存变化 session=%s %s", session.id, cache_note)
                turn, usage = await self._collect_turn(trimmed.messages, tools)

                if usage is not None:
                    session.record_usage(usage)  # 累加到会话并写入 usage 事件
                    self._on_usage(usage, session.usage)  # 打印本轮/累计用量
                elif not notified_usage_missing:
                    # 服务端没有返回用量时只提示一次，不猜数字
                    self._on_notice("服务端没有返回 Token 用量。")
                    notified_usage_missing = True

                # 把模型回复记入会话历史（同时落盘）
                session.append_message(assistant_message(turn))

                if not turn.tool_calls:  # 没有工具调用 = 模型给出了最终回答
                    if self._output_schema is None:
                        return turn.content, tool_call_count  # 结束本轮，把最终文本交给调用方
                    structured_attempts += 1
                    _, errors = parse_structured_text(turn.content, self._output_schema)
                    if not errors:
                        return turn.content, tool_call_count
                    if structured_attempts >= self._structured_max_attempts:
                        raise AgentError(
                            f"结构化输出在 {structured_attempts} 次尝试后仍不合法：{errors[0]}"
                        )
                    self._on_notice(
                        f"结构化输出校验失败（第 {structured_attempts} 次）："
                        f"{errors[0]}，让模型修正。"
                    )
                    session.append_message({"role": "user", "content": repair_message(errors)})
                    continue

                calls = turn.tool_calls
                tool_call_count += len(calls)
                results = await self._run_tool_batch(calls, session, repeats)
                for call, result in zip(calls, results, strict=True):
                    # 工具结果作为 role=tool 的消息追加，tool_call_id 用来和上面的调用对应
                    session.append_message(
                        {"role": "tool", "tool_call_id": call.id, "content": result}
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
                        "疑似卡在循环里，已停止本回合。可以补充信息后继续。"
                    )
                # 工具批次结束，下一轮模型请求前回到“思考中”
                self._emit_status(StatusPhase.THINKING, "")

            # 循环跑满 max_turns 仍未得到最终回答：停下来并明确报错
            raise AgentError(
                f"已达到单回合最大模型请求次数 {self._max_turns}，停止执行；"
                "发一条消息（例如“继续”）即可接着做，或在配置里调大 max_turns。"
            )
        finally:
            self._approval.end_turn()  # 本轮结束，关闭审批窗口

    async def _check_goal(self, session: Session, command: str) -> Any:
        """确定性验收（H10.3）：在当前沙箱策略下跑检查命令，退出码 0 = 达成。"""
        from xsgent.agent.goal import GoalEvaluation

        policy = SandboxExecutionPolicy(
            mode=session.permission.sandbox,
            workspace_root=self._registry.root,
            session_id=session.id,
        )
        self._on_notice(f"运行验收命令：{command}")
        try:
            output = await self._registry.execute(
                "run_command", json.dumps({"command": command}), policy=policy
            )
        except ToolError as exc:
            output = f"错误：{exc}"
        match = re.search(r"退出码：(-?\d+)", output)
        code = int(match.group(1)) if match else None
        if code == 0:
            return GoalEvaluation(Verdict.MET, f"验收命令 `{command}` 通过（退出码 0）")
        tail = output[-1500:]
        return GoalEvaluation(
            Verdict.NOT_MET,
            f"验收命令 `{command}` 未通过（退出码 {code}）。输出末尾：\n{tail}",
        )

    def _expert_prompt(self, spec: ExpertSpec) -> str:
        """专家的角色设定 + 默认 skill 正文，追加到子代理系统提示词。"""
        parts = [f"\n\n# Role: {spec.title}\n{spec.persona or spec.description}"]
        loader = self._features.skill_loader
        for name in spec.skills:
            body = loader(name) if loader is not None else None
            if body:
                parts.append(f"\n\n# Skill: {name}\n{body}")
        return "".join(parts)

    async def _close_worktree(self, worktree: Any, label: str, description: str) -> str:
        """子代理结束：把 worktree 里的改动提交到它的分支，返回给父代理的合并说明。"""
        from xsgent.agent.git_state import GitStateError, finish_worktree, remove_worktree

        try:
            stat = await asyncio.to_thread(
                finish_worktree, worktree, f"xsgent {label}: {description}"
            )
        except (GitStateError, OSError) as exc:
            return f"\n\n[worktree] 提交 {worktree.branch} 失败：{exc}；目录保留在 {worktree.path}"
        if not stat:
            await asyncio.to_thread(remove_worktree, worktree, delete_branch=True)
            return "\n\n[worktree] 子代理没有改动文件，已清理 worktree。"
        return (
            f"\n\n[worktree] 改动已提交到分支 {worktree.branch}（未合入当前工作区）：\n{stat}\n"
            f"审阅：git diff {worktree.base[:12]} {worktree.branch}\n"
            "应用到当前工作区："
            f"git diff {worktree.base[:12]} {worktree.branch} | git apply --3way\n"
            f"清理：git worktree remove --force {worktree.path} && git branch -D {worktree.branch}"
        )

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

    def _inject_interjections(self, session: Session) -> None:
        """把回合中用户新输入的消息作为 user 消息插到下一次模型请求之前。

        只能插在“工具结果之后、下一次请求之前”：tool_calls 与 tool 结果必须成对相邻。
        """
        if self._take_interjections is None:
            return
        for text in self._take_interjections():
            session.append_message({"role": "user", "content": f"[用户在你工作时补充] {text}"})
            self._on_notice(f"已把插话交给模型：{preview(text, 60)}")

    def _parallel_safe(self, call: ToolCall) -> bool:
        """只读工具与一次性子代理可以和相邻的同类调用并发执行。"""
        if call.name == SUBAGENT_TOOL_NAME:
            return True
        tool = self._registry.get(call.name)
        return tool is not None and tool.read_only

    async def _run_tool_batch(
        self, calls: list[ToolCall], session: Session, repeats: RepeatGuard
    ) -> list[str]:
        """执行同一条回复里的工具调用，按原顺序返回结果。

        相邻的只读调用（read_file / grep / outline / calculate …）和子代理并发执行，
        其余调用（写文件、命令、MCP、todo）按顺序逐个执行（审批也在其中进行）。
        """
        counts = [repeats.observe(call) for call in calls]
        stuck_from = next(
            (index for index, count in enumerate(counts) if count >= REPEAT_STOP_AT), len(calls)
        )
        semaphore = asyncio.Semaphore(self._max_parallel_tools)

        async def run_one(index: int) -> str:
            call = calls[index]
            self._on_tool_call(call)  # 先展示“要调用什么”
            if index >= stuck_from:
                # 卡死循环：不再执行，但仍要给每个调用补上结果，保持消息成对
                result = (
                    f"{_STUCK_PREFIX}{call.name} 已用相同参数连续调用 {counts[index]} 次，"
                    "xsgent 停止了本回合。"
                )
            else:
                async with semaphore:  # 限流：同时执行的工具不超过 max_parallel_tools
                    try:
                        result = await self._execute_tool(call, session)  # 审批 + 执行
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
                if counts[index] >= REPEAT_WARN_AT:
                    result += RepeatGuard.warning(call, counts[index])
            self._on_tool_result(call, result)  # 展示结果
            return result

        results: list[str] = []
        index = 0
        while index < len(calls):
            end = index + 1
            if self._parallel_safe(calls[index]):
                while end < len(calls) and self._parallel_safe(calls[end]):
                    end += 1
            if end - index > 1:
                results.extend(await asyncio.gather(*(run_one(i) for i in range(index, end))))
            else:
                results.append(await run_one(index))
            index = end
        return results

    async def _collect_turn(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam],
    ) -> tuple[AssistantTurn, TokenUsage | None]:
        """请求一轮模型回复并记录：消息数、首字延迟、总耗时、用量、工具调用。"""
        started = time.monotonic()
        _log.info("模型请求 消息%d条 工具%d个", len(messages), len(tools))
        try:
            turn, usage = await self._collect_turn_inner(messages, tools)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning("模型请求失败 耗时%.2fs：%s", time.monotonic() - started, exc)
            raise
        _log.info(
            "模型回复 耗时%.2fs 文本%d字 工具调用%s tokens=%s",
            time.monotonic() - started,
            len(turn.content),
            [call.name for call in turn.tool_calls] or "无",
            usage.total_tokens if usage is not None else "未知",
        )
        return turn, usage

    async def _collect_turn_inner(
        self,
        messages: list[ChatCompletionMessageParam],
        tools: list[ChatCompletionToolParam],
    ) -> tuple[AssistantTurn, TokenUsage | None]:
        """请求一轮模型回复：文本边收边通过回调输出，最后返回回复和用量。"""
        started = time.monotonic()
        complete: TurnComplete | None = None  # 保存最终事件
        responded = False  # 本轮首个可见文本到达时切到“生成中”
        # stream_turn 产出两种事件：文本增量、轮次完成
        async for event in self._llm.stream_turn(messages, tools=tools):
            if isinstance(event, TextDelta):  # 文本增量
                if not responded:
                    _log.debug("模型首字延迟 %.2fs", time.monotonic() - started)
                    responded = True
                    self._emit_status(StatusPhase.RESPONDING, "")
                self._on_text(event.text)  # 交给回调立即打印
            elif isinstance(event, ReasoningDelta):  # 推理模型的思考过程（不回传模型）
                self._on_reasoning(event.text)
            elif isinstance(event, TurnComplete):  # 这一轮结束
                complete = event
                if event.turn.reasoning:
                    _log.debug(
                        "模型思考过程 %d 字：%s",
                        len(event.turn.reasoning),
                        preview(event.turn.reasoning, 200),
                    )
        if complete is None:  # 正常不应发生：流结束却没有完整结果
            raise AgentError("模型响应意外结束：没有收到完整结果")
        return complete.turn, complete.usage

    async def _execute_tool(self, call: ToolCall, session: Session) -> str:
        """执行工具并记录：名称、参数大小、耗时、结果大小与是否出错。"""
        started = time.monotonic()
        _log.info("工具开始 session=%s %s 参数%d字节", session.id, call.name, len(call.arguments))
        _log.debug("工具参数 %s：%s", call.name, call.arguments)
        hooks = self._features.hooks
        try:
            if hooks is not None:
                decision = await hooks.pre_tool(session.id, call.name, call.arguments)
                if decision.block:
                    result = f"错误：PreToolUse 钩子拦截了 {call.name}：{decision.text or '未说明'}"
                    stats_for(session).record_tool(call.name, result, 0.0)
                    return result
            result = await self._execute_tool_inner(call, session)
            if hooks is not None:
                after = await hooks.post_tool(session.id, call.name, call.arguments, result)
                if after.text:
                    result += f"\n\n[PostToolUse 钩子] {after.text}"
        except asyncio.CancelledError:
            _log.info("工具取消 %s 耗时%.2fs", call.name, time.monotonic() - started)
            raise
        stats_for(session).record_tool(call.name, result, time.monotonic() - started)
        level = logging.WARNING if result.startswith("错误") else logging.INFO
        _log.log(
            level,
            "工具结束 session=%s %s 耗时%.2fs 结果%d字%s",
            session.id,
            call.name,
            time.monotonic() - started,
            len(result),
            f"：{preview(result, 120)}" if level == logging.WARNING else "",
        )
        return result

    async def _execute_tool_inner(self, call: ToolCall, session: Session) -> str:
        """执行一次工具调用，返回要回传给模型的文本；异常都转成错误文本。"""
        self._emit_status(StatusPhase.TOOL_RUNNING, call.name)
        permission = session.permission
        mode = permission.sandbox
        if call.name == SUBAGENT_TOOL_NAME:
            return await self._run_subagent(call, session)
        if call.name == TODO_TOOL_NAME:
            return self._write_todos(call, session)
        try:
            escalation = parse_escalation(call.name, call.arguments, mode)
        except EscalationError as exc:
            return f"错误：{exc}"

        tool = self._registry.get(call.name)
        if (
            tool is not None
            and tool.requires_approval
            and mode is not SandboxMode.DANGER_FULL_ACCESS
        ):
            # 外部工具（MCP）不经过本地沙箱：非 danger 模式下每次调用都要用户放行
            request = self._approval.create_request(
                session_id=session.id,
                tool_name=call.name,
                call_id=call.id,
                reason=tool.approval_reason,
                display_reason=tool.approval_reason,
                agent=self._agent_label,
                rule=approval_rule_for(call.name, call.arguments, None),
            )
            self._emit_status(StatusPhase.AWAITING_APPROVAL, call.name)
            outcome = await self._approval.request(request)
            if not is_allowed(outcome):
                return approval_denied_message(call.name, outcome)
            self._emit_status(StatusPhase.TOOL_RUNNING, call.name)

        if escalation is not None:
            # 只有 allowed-once 才把策略临时放宽到目标模式
            request = self._approval.create_request(
                session_id=session.id,
                tool_name=call.name,
                call_id=call.id,
                reason=escalation.justification,
                display_reason=escalation.justification,
                requested_mode=escalation.target,
                agent=self._agent_label,
                rule=approval_rule_for(call.name, call.arguments, escalation.target),
            )
            self._emit_status(StatusPhase.AWAITING_APPROVAL, call.name)
            outcome = await self._approval.request(request)
            if not is_allowed(outcome):
                return approval_denied_message(call.name, outcome)
            mode = escalation.target
            self._emit_status(StatusPhase.TOOL_RUNNING, call.name)

        read_key = self._read_key(call) if escalation is None else None
        if read_key is not None:
            cached = self._read_cache.get(read_key[0])
            if (
                cached is not None
                and cached[:2] == read_key[1]
                and self._has_tool_result(session, cached[2])
            ):
                return (
                    f"（未重复读取）{json.loads(call.arguments).get('path')} 自上次读取后没有变化，"
                    f"与本回合调用 {cached[2]} 的结果完全相同，内容仍在上下文中，直接引用即可。"
                )
        try:
            policy = SandboxExecutionPolicy(
                mode=mode,
                workspace_root=self._registry.root,
                session_id=session.id,
            )
            result = await self._registry.execute(call.name, call.arguments, policy=policy)
            if read_key is not None and not result.startswith("错误"):
                self._read_cache[read_key[0]] = (*read_key[1], call.id)
            elif call.name in ("write_file", "edit_file"):
                self._read_cache.clear()  # 写过文件：保守起见全部失效
            return result
        except ToolError as exc:  # 工具可预期的失败（路径越界、文件不存在等）
            return f"错误：{exc}"
        except Exception as exc:  # 工具实现里的意外 bug 也不能让整个 Agent 崩掉
            _log.exception("工具 %s 执行时出现异常", call.name)
            return f"错误：工具执行时出现异常（{type(exc).__name__}）：{exc}"

    def _write_todos(self, call: ToolCall, session: Session) -> str:
        """todo_write：校验并整表覆盖会话任务清单，返回渲染后的清单。"""
        try:
            args = TodoWriteArgs.model_validate_json(call.arguments or "{}")
        except ValidationError as exc:
            return f"错误：todo_write 的参数不合法：{exc}"
        session.set_todos(args.todos)
        return render_todos(args.todos)

    async def _run_subagent(self, call: ToolCall, session: Session) -> str:
        """执行一次一次性子代理调用：独立子会话，只把最终回答回传给父级。"""
        if not self._subagents.can_delegate(session.depth):
            return (
                f"错误：SUBAGENT_DEPTH_EXCEEDED：当前深度 {session.depth} 已达上限 "
                f"{self._subagents.max_depth}，不能继续派生；请自己完成任务。"
            )
        try:
            args = SubagentArgs.model_validate_json(call.arguments or "{}")
        except ValidationError as exc:
            return f"错误：subagent 的参数不合法：{exc}"

        spec: ExpertSpec | None = None
        if args.role:
            spec = self._features.experts.get(args.role)
            if spec is None:
                known = "、".join(self._features.experts) or "（未配置专家）"
                return f"错误：SUBAGENT_UNKNOWN_ROLE：没有专家 {args.role}；可用：{known}"
        isolation = args.isolation or (spec.isolation if spec is not None else "none")

        # 模型解析：显式 model 参数 > 专家指定 > 父会话的模型覆盖 > 当前执行者实际模型
        inherited_model = args.model or (spec.model if spec is not None else None) or session.model
        child_model = inherited_model if inherited_model is not None else self._model
        child_llm = self._llm
        if self._model_pool is not None:
            if child_model is not None:
                try:
                    child_llm = self._model_pool.client_for(child_model)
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
        label = self._subagents.next_label()
        if spec is not None:
            label = f"{spec.name}-{label.rsplit('-', 1)[-1]}"
        child_notes = list(self._extra_prompt_notes)
        if spec is not None:
            child_notes.append(self._expert_prompt(spec))
        child_registry = self._registry
        if spec is not None and spec.tools == "read_only":
            child_registry = child_registry.fork(include=lambda tool: tool.read_only)
        worktree = None
        if isolation == "worktree" and self._registry.remote is not None:
            # 远程工作区暂不支持 worktree：降级为共享工作区并告知
            isolation = "none"
            self._on_notice(f"子代理 {label}：远程工作区不支持 worktree 隔离，改为共享工作区")
        if isolation == "worktree":
            from xsgent.agent.git_state import (
                GitStateError,
                create_worktree,
                subpath_in_worktree,
            )

            try:
                worktree = await asyncio.to_thread(create_worktree, self._registry.root, label)
            except (GitStateError, OSError) as exc:
                self._subagents.release()
                return f"错误：SUBAGENT_WORKTREE_FAILED：{exc}；可改用 isolation=none。"
            child_registry = child_registry.fork(
                root=subpath_in_worktree(worktree, self._registry.root)
            )
        model_note = f"（模型：{child_model}）" if child_model else ""
        self._on_notice(f"子代理 {label} 开始：{args.description}{model_note}")

        child: Session | None = None
        answer = ""
        status = "failed"
        error: str | None = None
        try:
            try:
                child = create_child_session(session, label=label)
            except Exception as exc:
                error = f"无法创建子会话（{type(exc).__name__}）：{exc}"
                return f"错误：SUBAGENT_SESSION_ERROR：{error}"
            # 显式参数或父会话覆盖会写进子会话日志，之后继续与该子会话聊天仍用它
            if inherited_model is not None:
                child.set_model(inherited_model)
            session.subagent_sessions[child.id] = child  # TUI 点开子代理时实时看内部调用
            session.record_subagent_started(
                child_id=child.id,
                label=label,
                description=args.description,
                model=child_model,
            )
            # 子代理复用同一个工具注册表、容量池和模型客户端池，但有自己的会话与审批窗口；
            # 权限沿用父会话当前状态（只相同、不更宽），审批请求带来源标签冒泡到父级。
            progress = session.subagents[child.id]

            def child_status(phase: StatusPhase, detail: str) -> None:
                """子代理内部阶段不覆盖父级；只有审批等待需要暂停父级状态行。"""
                progress.update(phase=phase, detail=detail)
                if phase is StatusPhase.AWAITING_APPROVAL:
                    self._emit_status(StatusPhase.AWAITING_APPROVAL, detail)
                else:
                    self._emit_status(StatusPhase.TOOL_RUNNING, SUBAGENT_TOOL_NAME)

            def child_text(chunk: str) -> None:
                """子代理逐字文本只记进内存记录，供 TUI 详情窗实时显示。

                stream=(生成时子会话消息数, 累计文本)：消息数变了说明上一条回复已落入
                子会话，新的增量属于下一条回复，从头累计。
                """
                base = len(child.messages) if child is not None else 0
                current = progress.get("stream")
                text = current[1] if isinstance(current, tuple) and current[0] == base else ""
                progress["stream"] = (base, text + chunk)

            child_agent = Agent(
                llm=child_llm,
                judge_llm=self._judge_llm,
                registry=child_registry,
                approval_service=self._approval.child(child),
                max_turns=self._max_turns,
                max_context_tokens=self._max_context_tokens,
                compact_keep_tokens=self._compact_keep_tokens,
                auto_compact=self._auto_compact,
                goal_max_rounds=self._goal_max_rounds,
                subagent_manager=self._subagents,
                agent_label=label,
                model=child_model,
                model_pool=self._model_pool,
                extra_prompt_notes=child_notes,
                features=self._features,
                instruction_cleaning=self._instruction_cleaning,
                cleaning_llm=self._cleaning_llm,
                on_notice=lambda message: self._on_notice(f"[{label}] {message}"),
                on_status=child_status,
                on_text=child_text,
            )
            try:
                async with asyncio.timeout(self._subagents.timeout_seconds):
                    answer = await child_agent.run(child, args.prompt)
                status = "completed"
            except TimeoutError:
                status = "timeout"
                error = f"超过 {self._subagents.timeout_seconds:g} 秒被取消"
            except asyncio.CancelledError:
                status = "cancelled"
                error = "调用被取消"
                raise
            except Exception as exc:
                status = "failed"
                error = f"{type(exc).__name__}：{exc}"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status = "failed"
            error = f"子代理流程失败（{type(exc).__name__}）：{exc}"
        finally:
            try:
                if child is not None:
                    summary_text = answer.strip()[:MAX_SUBAGENT_SUMMARY_CHARS] or None
                    try:
                        session.record_subagent_result(
                            child_id=child.id,
                            label=label,
                            description=args.description,
                            status=status,
                            usage=child.usage,
                            summary=summary_text,
                            error=error,
                            model=child_model,
                        )
                    except Exception:
                        # 取消/超时路径上记录失败不能掩盖原始取消；完成路径照常上抛
                        if status == "completed":
                            raise
            finally:
                self._subagents.release()

        worktree_note = ""
        if worktree is not None:
            worktree_note = await self._close_worktree(worktree, label, args.description)
        if status == "completed":
            self._on_notice(f"子代理 {label} 完成：{args.description}")
            return truncate_output(answer) + worktree_note
        if status == "timeout":
            self._on_notice(f"子代理 {label} 超时：{args.description}")
            return (
                f"错误：SUBAGENT_TIMEOUT：子代理 {label}（{args.description}）{error}，"
                "本次调用没有结果。可以把任务拆小后重试。"
            ) + worktree_note
        self._on_notice(f"子代理 {label} 失败：{args.description}")
        return (
            f"错误：SUBAGENT_FAILED：子代理 {label}（{args.description}）执行失败："
            f"{error or '未知错误'}；本次调用没有结果。"
        ) + worktree_note
