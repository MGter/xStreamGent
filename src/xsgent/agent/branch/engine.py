"""统一分支协作引擎运行时（设计 0017 Phase 1，不含 SignalRouter 路由实现）。

核心职责：
- 统一槽位池（max_active_branches / max_branch_depth / max_idle_branches LRU / token_budget）
- 上下文切枝策略：resolve_context_mode、sanitize_fork_messages、clean/summary 确定性组装
- 步间热注入与硬转向信箱（Trunk 与每个 Branch 独立 InboxEnvelope + hard_steer_event）
- depends_on DAG 依赖排队、上游交接注入与级联阻塞上报
- verify=True 自动验收闭环（拒绝自然语言放行，失败复用原上下文与原 worktree 续修）
- signal_emit（none / trunk / 预留 router_hook）/ facts_read / branch_wait / branch_stop
- 离线快照读取辅助函数（供后续 CLI / IPC 直接复用）
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import os
import secrets
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from xsgent.agent.branch.ledger import (
    EventGraph,
    EvidenceLedger,
    EvidenceRecord,
    FactLedger,
    describe_task_boundary,
)
from xsgent.agent.branch.models import (
    ACTIVE_STATES,
    BRANCH_AMBIGUOUS,
    BRANCH_BUDGET_EXCEEDED,
    BRANCH_DEPENDENCY_INVALID,
    BRANCH_DEPTH_EXCEEDED,
    BRANCH_LIMIT_REACHED,
    BRANCH_NAME_CONFLICT,
    BRANCH_NOT_FOUND,
    BRANCH_NOT_RESUMABLE,
    DEP_FAILED_STATES,
    DEP_READY_STATES,
    MAX_LEDGER_SUMMARY_CHARS,
    MAX_SIGNAL_SUMMARY_CHARS,
    SIGNAL_INVALID,
    STEADY_STATES,
    TERMINAL_STATES,
    VALID_REVIEW_REASON_CLASSES,
    AcceptanceItem,
    BranchControlError,
    BranchEvent,
    BranchSnapshot,
    BranchSpec,
    BranchState,
    Confidence,
    ContextMode,
    InboxEnvelope,
    PrunePolicy,
    ReviewItemVerdict,
    ReviewReasonClass,
    ReviewRoundRecord,
    RouteMode,
    Signal,
    SignalKind,
    Urgency,
    WaitUntil,
    normalize_usage,
    now_iso,
)
from xsgent.agent.branch.models import DEFAULT_MAX_REVIEW_ROUNDS as DEFAULT_MAX_REVIEW_ROUNDS
from xsgent.agent.branch.review_facts import (
    collect_review_facts,
    evaluate_review_convergence,
    format_convergence_hint,
    format_review_facts,
)
from xsgent.agent.branch.run_trace import (
    RunTrace,
    new_run_id,
    normalize_cancel_reason,
    normalize_cancel_source,
)
from xsgent.agent.branch.schemas import (
    BRANCH_NAME_PATTERN,
    RESERVED_BRANCH_NAMES,
    BranchSpawnArgs,
)
from xsgent.agent.branch.trace import BranchTrace
from xsgent.agent.context import estimate_message_tokens, estimate_messages_tokens
from xsgent.agent.recovery import ensure_messages_paired
from xsgent.agent.session import default_sessions_dir
from xsgent.agent.verification.facts import guard_candidate_from_review
from xsgent.config import DEFAULT_MAX_CONTEXT_TOKENS
from xsgent.status import StatusPhase

if TYPE_CHECKING:
    from openai.types.chat import ChatCompletionMessageParam

    from xsgent.agent.runtime_config import (
        BranchEngineLimits,
        BranchReviewPolicy,
        BranchRuntimeBindings,
    )

_DEFAULT_FORK_MAX_RATIO = 0.5
_TOOL_HEAD_CHARS = 400
_TOOL_TAIL_CHARS = 200
_TOOL_PLACEHOLDER = "[分支快照截断：较早的工具输出已省略，以控制分叉上下文预算]"
_VALID_SIGNAL_KINDS: frozenset[str] = frozenset(
    {"evidence", "fact", "falsified", "blocker", "pivot"}
)
_VALID_CONFIDENCES: frozenset[str] = frozenset({"low", "medium", "high"})
_VALID_ROUTES: frozenset[str] = frozenset({"auto", "trunk", "none"})
_VALID_CONTEXT_MODES: frozenset[str] = frozenset({"clean", "summary", "fork"})


# ---- 上下文切枝策略与确定性辅助函数（§4.2） ----------------------------------------


def resolve_context_mode(
    requested: ContextMode | None,
    *,
    default_context: ContextMode = "summary",
    mode_default: ContextMode | None = None,
) -> ContextMode:
    """解析分支记忆起点：显式传入 > 模式预设（如 /swarm 默认 fork） > 配置默认值。"""
    if requested is not None:
        if requested not in _VALID_CONTEXT_MODES:
            raise ValueError(f"不支持的 context 模式：{requested!r}")
        return requested
    if mode_default is not None:
        if mode_default not in _VALID_CONTEXT_MODES:
            raise ValueError(f"不支持的模式默认 context：{mode_default!r}")
        return mode_default
    if default_context not in _VALID_CONTEXT_MODES:
        raise ValueError(f"不支持的默认 context：{default_context!r}")
    return default_context


def _is_assistant_with_tool_calls(msg: dict[str, Any]) -> bool:
    if msg.get("role") != "assistant":
        return False
    calls = msg.get("tool_calls")
    return isinstance(calls, list) and len(calls) > 0


def _tool_call_ids(msg: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for item in msg.get("tool_calls") or []:
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]:
            ids.append(item["id"])
    return ids


def _strip_trailing_unclosed_turn(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """剥离末尾未闭合的 assistant(tool_calls) 及同批部分 tool 消息，回到上一个完整闭合边界。"""
    end = len(messages)
    while end > 0:
        # 情况 1：末尾直接是带 tool_calls 的 assistant（尚未有任何 tool 结果）
        if _is_assistant_with_tool_calls(messages[end - 1]):
            end -= 1
            continue
        # 情况 2：末尾是一段连续的 tool 消息，检查对应的 assistant 是否已完整闭合
        if messages[end - 1].get("role") == "tool":
            tool_start = end - 1
            while tool_start > 0 and messages[tool_start - 1].get("role") == "tool":
                tool_start -= 1
            if tool_start > 0 and _is_assistant_with_tool_calls(messages[tool_start - 1]):
                expected = set(_tool_call_ids(messages[tool_start - 1]))
                answered = {
                    str(m.get("tool_call_id") or "")
                    for m in messages[tool_start:end]
                    if isinstance(m.get("tool_call_id"), str)
                }
                if expected and not expected.issubset(answered):
                    # 未闭合（例如正触发 branch_spawn 的这批 tool_calls）：整批剥离
                    end = tool_start - 1
                    continue
                break
            # 孤立的末尾 tool 消息：直接剥离
            end = tool_start
            continue
        break
    return messages[:end]


def _head_tail_truncate(text: str, *, head: int, tail: int) -> str:
    if len(text) <= head + tail + 40:
        return text
    return f"{text[:head]}\n...[已截断，原长 {len(text)} 字符]...\n{text[-tail:]}"


def sanitize_fork_messages(
    messages: Sequence[dict[str, Any] | Any],
    *,
    max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,
    max_ratio: float = _DEFAULT_FORK_MAX_RATIO,
    instruction: str | None = None,
) -> list[dict[str, Any]]:
    """安全清洗父会话消息前缀，生成只读独立的 fork 快照（绝不修改父会话）。

    步骤：
    1. 深拷贝父消息列表，绝不污染父会话；
    2. 剥离末尾未闭合的 ``assistant(tool_calls)`` 及同批部分 ``tool`` 消息，避免 400 和自我等待；
    3. 对更早段落调用 ``ensure_messages_paired`` 保证严格成对；
    4. 若估算 token 超过 ``max_context_tokens * max_ratio``，从最早的超长 ``tool`` 输出开始确定性
       头尾截断，必要时替换为占位符；
    5. 若给出 ``instruction``，末尾追加一条 ``[分支起点]`` user 指令。
    """
    copied: list[dict[str, Any]] = [copy.deepcopy(dict(m)) for m in messages]
    trimmed = _strip_trailing_unclosed_turn(copied)
    paired_raw, _ = ensure_messages_paired(cast("list[ChatCompletionMessageParam]", trimmed))
    result: list[dict[str, Any]] = [dict(cast(dict[str, Any], m)) for m in paired_raw]

    budget = max(1, int(max_context_tokens * max_ratio))
    msg_tokens = [estimate_message_tokens(cast("ChatCompletionMessageParam", m)) for m in result]
    total = sum(msg_tokens)

    if total > budget:
        # 第一轮：从最早的 tool 消息开始做确定性头尾截断
        for idx, msg in enumerate(result):
            if total <= budget:
                break
            if msg.get("role") != "tool":
                continue
            content = msg.get("content")
            if (
                not isinstance(content, str)
                or len(content) <= _TOOL_HEAD_CHARS + _TOOL_TAIL_CHARS + 40
            ):
                continue
            shortened = _head_tail_truncate(content, head=_TOOL_HEAD_CHARS, tail=_TOOL_TAIL_CHARS)
            new_msg = {**msg, "content": shortened}
            new_tok = estimate_message_tokens(cast("ChatCompletionMessageParam", new_msg))
            total += new_tok - msg_tokens[idx]
            result[idx] = new_msg
            msg_tokens[idx] = new_tok

    if total > budget:
        # 第二轮：仍超预算则从最早的 tool 消息开始替换为紧凑占位符
        placeholder_tok_cache: int | None = None
        for idx, msg in enumerate(result):
            if total <= budget:
                break
            if msg.get("role") != "tool":
                continue
            content = msg.get("content")
            if not isinstance(content, str) or len(content) <= len(_TOOL_PLACEHOLDER):
                continue
            new_msg = {**msg, "content": _TOOL_PLACEHOLDER}
            if placeholder_tok_cache is None:
                placeholder_tok_cache = estimate_message_tokens(
                    cast("ChatCompletionMessageParam", new_msg)
                )
            total += placeholder_tok_cache - msg_tokens[idx]
            result[idx] = new_msg
            msg_tokens[idx] = placeholder_tok_cache

    if total > budget and instruction:
        # 保留指令本身空间；仅截断工具输出，不随意切断 user/assistant 协议边界
        _ = estimate_messages_tokens(cast("list[ChatCompletionMessageParam]", result))

    if instruction is not None and instruction.strip():
        result.append({"role": "user", "content": f"[分支起点]\n{instruction.strip()}"})
    return result


def _format_dependency_handoffs(handoffs: Sequence[dict[str, str]]) -> str:
    if not handoffs:
        return ""
    lines = ["## 前置依赖分支结论"]
    for item in handoffs:
        bid = item.get("branch_id", "")
        wt = item.get("worktree_id")
        wt_tag = f" (worktree_id={wt})" if wt else ""
        summary = (item.get("summary") or "（无摘要）").strip()
        lines.append(f"- @{bid}{wt_tag}: {summary}")
    return "\n".join(lines)


def _format_common_meta(
    *,
    hypothesis: str,
    write_scopes: Sequence[str],
    acceptance: str,
    worktree_info: str,
) -> list[str]:
    parts: list[str] = []
    if hypothesis.strip():
        parts.append(f"## 本分支核心假设\n{hypothesis.strip()}")
    if write_scopes:
        parts.append("## 预期修改范围\n" + "\n".join(f"- `{s}`" for s in write_scopes))
    if acceptance.strip():
        parts.append(f"## 验收标准\n{acceptance.strip()}")
    if worktree_info.strip():
        parts.append(f"## 工作树现场\n{worktree_info.strip()}")
    return parts


def assemble_summary_prompt(
    *,
    trunk_goal: str,
    dependency_handoffs: Sequence[dict[str, str]],
    facts_summary: str,
    hypothesis: str,
    prompt: str,
    acceptance: str = "",
    write_scopes: Sequence[str] = (),
    worktree_info: str = "",
) -> str:
    """确定性组装 ``summary`` 上下文模式的起点指令。"""
    sections: list[str] = []
    if trunk_goal.strip():
        sections.append(f"## 主干核心目标\n{trunk_goal.strip()}")
    handoff_block = _format_dependency_handoffs(dependency_handoffs)
    if handoff_block:
        sections.append(handoff_block)
    if facts_summary.strip():
        sections.append(f"## 共享事实账本（仅供核验）\n{facts_summary.strip()}")
    sections.extend(
        _format_common_meta(
            hypothesis=hypothesis,
            write_scopes=write_scopes,
            acceptance=acceptance,
            worktree_info=worktree_info,
        )
    )
    sections.append(f"## 任务指令\n{prompt.strip()}")
    return "\n\n".join(sections)


def assemble_clean_prompt(
    *,
    facts_summary: str,
    dependency_handoffs: Sequence[dict[str, str]],
    hypothesis: str,
    prompt: str,
    acceptance: str = "",
    write_scopes: Sequence[str] = (),
    worktree_info: str = "",
) -> str:
    """确定性组装 ``clean`` 上下文模式的起点指令（不含主干目标与历史）。"""
    sections: list[str] = []
    handoff_block = _format_dependency_handoffs(dependency_handoffs)
    if handoff_block:
        sections.append(handoff_block)
    if facts_summary.strip():
        sections.append(f"## 共享事实账本（仅供核验）\n{facts_summary.strip()}")
    sections.extend(
        _format_common_meta(
            hypothesis=hypothesis,
            write_scopes=write_scopes,
            acceptance=acceptance,
            worktree_info=worktree_info,
        )
    )
    sections.append(f"## 任务指令\n{prompt.strip()}")
    return "\n\n".join(sections)


def format_action_summary(step: int, tool_name: str, arguments: str, result: str) -> str:
    """确定性压缩单步工具动作摘要（≤120 字符），供 SignalRouter 快速感知分支进展。"""
    arg_text = ""
    try:
        parsed = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and parsed:
        for key in ("command", "path", "host", "pattern", "query", "branch_id", "kind"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                arg_text = " ".join(val.split())[:42]
                break
        if not arg_text:
            first_key = next(iter(parsed))
            arg_text = f"{first_key}={str(parsed[first_key])[:32]}"
    res_compact = " ".join((result or "").split())
    if len(res_compact) > 48:
        res_compact = res_compact[:47] + "…"
    call_sig = f"{tool_name}({arg_text})" if arg_text else f"{tool_name}()"
    line = f"step {step}: {call_sig} -> {res_compact or 'ok'}"
    if len(line) > 120:
        return line[:119] + "…"
    return line


def _new_child_id(parent_session_id: str) -> str:
    del parent_session_id
    stamp = time.strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{secrets.token_hex(3)}"


def _merge_usage(old: dict[str, int], new: dict[str, Any] | None) -> dict[str, int]:
    if not new:
        return normalize_usage(old)
    norm = normalize_usage(new)
    # runner 返回累计用量或单轮用量：若新值 total_tokens 小于旧值，视为增量累加
    if norm["total_tokens"] < old.get("total_tokens", 0):
        return {k: old.get(k, 0) + norm.get(k, 0) for k in norm}
    return norm


# ---- Runner 协议与句柄 --------------------------------------------------------------


@dataclass
class BranchTurnResult:
    """分支单轮执行结果（由 runner 回调返回）。"""

    status: Literal["completed", "failed", "timeout", "cancelled"]
    answer: str = ""
    error: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    partial_result_preserved: bool = False


BranchRunner = Callable[
    ["BranchHandle", str, list[dict[str, Any]]],
    Awaitable[BranchTurnResult],
]
CleanupCallback = Callable[[], Awaitable[None]]
RouterHook = Callable[[Signal], Awaitable[Any] | None]


@dataclass
class BranchHandle:
    """统一分支运行时句柄（唯一子代理执行实体）。"""

    snapshot: BranchSnapshot
    snapshot_path: Path | None = None
    inbox: deque[InboxEnvelope] = field(default_factory=deque)
    hard_steer_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    events: list[BranchEvent] = field(default_factory=list)
    initial_prompt: str = ""
    acceptance: str = ""
    acceptance_items: tuple[AcceptanceItem, ...] = ()
    review_facts: dict[str, Any] = field(default_factory=dict)
    spawn_spec: BranchSpec | None = None
    session_obj: Any = None  # 跨 keep_alive / awaiting_review 复用的子会话对象
    context_messages: list[dict[str, Any]] = field(default_factory=list)
    last_answer: str = ""  # 保存本轮完整回答（避免 wait=True 被 result_preview[:800] 截断）
    pending_resume_prompt: str | None = None  # 退回重修排队等待槽位时保留的续修指令
    reviewer_of: str | None = None
    verifier_branch_id: str | None = None
    review_submitted: bool = False
    last_review_approved: bool | None = None
    last_review_reason_class: ReviewReasonClass | None = None
    last_review_reran_checks: bool | None = None
    # Transient: incomplete verifier transactions must re-submit after restore.
    last_review_revision: str | None = None
    last_review_items: tuple[ReviewItemVerdict, ...] = ()
    last_review_diff_lines: int | None = None
    last_review_feedback: str = ""
    review_retry_count: int = 0
    on_close: CleanupCallback | None = None
    current_task: asyncio.Task[None] | None = None
    started_mono: float = field(default_factory=time.monotonic)
    last_active_mono: float = field(default_factory=time.monotonic)
    _seq: int = 0
    _slot_held: bool = False
    _engine: BranchEngine | None = field(default=None, repr=False)
    # 设计 0030：本次激活的 run_id 与首个终止控制事件（仅运行时，不写快照）
    current_run_id: str = ""
    writer_generation: int | None = None
    cancel_reason: str = ""
    cancel_source: str = ""
    @property
    def stopping(self) -> bool:
        return self.snapshot.stopping

    @property
    def handoff_id(self) -> str | None:
        return self.snapshot.handoff_id

    @property
    def worktree_id(self) -> str | None:
        return self.snapshot.worktree_id

    @worktree_id.setter
    def worktree_id(self, value: str | None) -> None:
        self.snapshot.worktree_id = value

    def drain_inbox(self) -> list[InboxEnvelope]:
        """原子取出并清空当前分支全部待消费信封。"""
        if not self.inbox:
            return []
        items = list(self.inbox)
        self.inbox.clear()
        self.snapshot.pending_inbox = 0
        self.persist()
        return items

    def has_pending_inbox(self) -> bool:
        """是否存在待消费信封（供 sleep_tool 的 should_wake 直接复用）。"""
        return any(env.kind != "system_permission" for env in self.inbox)

    def record_action(self, step: int, tool_name: str, arguments: str, result: str) -> None:
        """确定性记录一步工具动作摘要到 recent_actions 并更新 step。"""
        if step > self.snapshot.step:
            self.snapshot.step = step
        self.snapshot.append_action(format_action_summary(step, tool_name, arguments, result))
        self.persist()

    def record_envelope_injected(self, env: InboxEnvelope, step: int) -> None:
        """记录步间热注入事件到分支事件流与 graph.jsonl。"""
        self.snapshot.signals_received += 1
        self.add_event(
            "injected",
            f"步 {step} 注入 {env.kind}（来自 @{env.sender}，urgency={env.urgency}）",
            {"signal_id": env.signal_id, "kind": env.kind, "urgency": env.urgency, "step": step},
        )
        self.persist()
        if self._engine is not None:
            self._engine.record_envelope_injected(self.snapshot.branch_id, env, step)

    def add_event(
        self, kind: str, summary: str, detail: dict[str, Any] | None = None
    ) -> BranchEvent:
        self._seq += 1
        evt = BranchEvent(
            seq=self._seq,
            at=now_iso(),
            kind=kind,
            summary=summary[:500],
            detail=detail or {},
        )
        self.events.append(evt)
        if len(self.events) > 500:
            del self.events[:-500]
        return evt

    def persist(self) -> None:
        self.snapshot.pending_inbox = len(self.inbox)
        if self.snapshot_path is not None:
            self.snapshot.save_atomic(self.snapshot_path)
        if self._engine is not None:
            self._engine.save_state()

    def compact_row(self) -> dict[str, Any]:
        elapsed = (
            round(max(0.0, time.monotonic() - self.started_mono), 1)
            if self.snapshot.state in ACTIVE_STATES
            else None
        )
        self.snapshot.pending_inbox = len(self.inbox)
        return self.snapshot.compact_row(elapsed=elapsed)


# ---- BranchEngine（单一真相源运行时） ----------------------------------------------


@dataclass(frozen=True)
class BranchTokenReservation:
    """Unique reservation for an externally accounted, verified request bound."""

    reservation_id: str
    upper_tokens: int


class BranchEngine:
    """统一分支协作引擎：承载一次性委派、长线分支、DAG 依赖、验收闭环与信箱热注入。"""

    def _init_from_runtime(
        self,
        *,
        limits: BranchEngineLimits,
        review_policy: BranchReviewPolicy,
        bindings: BranchRuntimeBindings,
    ) -> None:
        """0038 38-A3 单一权威初始化体：直接消费强类型值对象，不再经 23 参数旧构造器展开。"""
        if limits.max_active_branches < 1:
            raise ValueError("max_active_branches 必须是正整数")
        if limits.max_branch_depth < 0:
            raise ValueError("max_branch_depth 必须是非负整数")
        if limits.max_idle_branches < 1:
            raise ValueError("max_idle_branches 必须是正整数")
        if limits.max_review_rounds < 1:
            raise ValueError("max_review_rounds 必须是正整数")

        self.parent_session_id = bindings.parent_session_id
        self.trunk_goal = bindings.trunk_goal
        self._trunk_messages_provider = bindings.trunk_messages_provider
        self.snapshot_dir = bindings.snapshot_dir
        effective_graph = bindings.graph_path or (
            bindings.snapshot_dir / "graph.jsonl"
            if bindings.snapshot_dir is not None
            else None
        )
        self.graph = EventGraph(effective_graph)
        self.ledger = FactLedger()
        self.evidence = EvidenceLedger()

        self.max_active_branches = limits.max_active_branches
        self.max_branch_depth = limits.max_branch_depth
        self.max_idle_branches = limits.max_idle_branches
        self.max_review_rounds = limits.max_review_rounds
        self.branch_default_context: ContextMode = review_policy.branch_default_context
        self.mode_default_context: ContextMode | None = review_policy.mode_default_context
        self.max_context_tokens = limits.max_context_tokens
        self.token_budget = (
            limits.token_budget
            if (limits.token_budget is None or limits.token_budget > 0)
            else None
        )
        self.prune_policy: PrunePolicy = review_policy.prune_policy
        self.require_review_items = review_policy.require_review_items
        self.require_verifier_checks = bool(review_policy.require_verifier_checks)
        self._root = bindings.root
        self.budget_exceeded = False
        self._external_tokens = 0
        self._token_usage_unknown = False
        self._token_reservations: dict[str, tuple[BranchTokenReservation, bool]] = {}
        self._closing = False
        self._closed = False

        self._worktree_store = bindings.worktree_store
        self._runner = bindings.runner
        self._router_hook = bindings.router_hook
        self._router: Any = None
        self._on_event = bindings.on_event
        self._on_notice = bindings.on_notice or (lambda _msg: None)
        self._parent_turn_provider = bindings.parent_turn_provider
        self._budget_resolver = bindings.budget_resolver
        self._runs: dict[str, RunTrace] = {}
        self._base_commit_cache: str | None = None
        self._base_commit_resolved = False

        self.trace = BranchTrace(self.emit_event)
        self._handles: dict[str, BranchHandle] = {}  # key = child_id
        self._by_branch_id: dict[str, BranchHandle] = {}  # key = branch_id
        self._order: list[str] = []  # 创建 FIFO 顺序（branch_id）
        self._auto_seq = 0
        self._env_seq = 0
        self._review_seq = 0
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._changed = asyncio.Condition()

        # Trunk 步间热注入信箱与硬转向事件
        self.trunk_inbox: deque[InboxEnvelope] = deque()
        self._user_input_pending = False
        self.trunk_hard_steer_event: asyncio.Event = asyncio.Event()

    def __init__(
        self,
        *,
        limits: BranchEngineLimits | None = None,
        review_policy: BranchReviewPolicy | None = None,
        bindings: BranchRuntimeBindings | None = None,
    ) -> None:
        """0038 38-A4b 单一强类型构造器（已彻底删除 23 参旧 __init__）。"""
        from xsgent.agent.runtime_config import (
            BranchEngineLimits,
            BranchReviewPolicy,
            BranchRuntimeBindings,
        )

        self._init_from_runtime(
            limits=limits if limits is not None else BranchEngineLimits(),
            review_policy=review_policy if review_policy is not None else BranchReviewPolicy(),
            bindings=bindings if bindings is not None else BranchRuntimeBindings(),
        )

    @classmethod
    def from_runtime(
        cls,
        *,
        limits: BranchEngineLimits | None = None,
        review_policy: BranchReviewPolicy | None = None,
        bindings: BranchRuntimeBindings | None = None,
    ) -> BranchEngine:
        """canonical 强类型运行时工厂：唯一生产装配入口。"""
        return cls(
            limits=limits,
            review_policy=review_policy,
            bindings=bindings,
        )

    # ---- 只读属性与公共辅助 -------------------------------------------------------

    @property
    def handles(self) -> dict[str, BranchHandle]:
        return self._handles

    @property
    def active_count(self) -> int:
        return sum(
            1 for h in self._handles.values() if h._slot_held or h.snapshot.state in ACTIVE_STATES
        )

    def set_runner(self, runner: BranchRunner) -> None:
        self._runner = runner

    def set_router_hook(self, hook: RouterHook | None) -> None:
        self._router_hook = hook

    def attach_router(self, router: Any) -> None:
        """挂载 SignalRouter（供 Phase 2 异步决策分叉与 aclose 联动清理）。"""
        self._router = router
        self._router_hook = router.enqueue

    @property
    def router(self) -> Any:
        return self._router

    def set_trunk_goal(self, goal: str) -> None:
        self.trunk_goal = goal

    def trunk_messages(self) -> Sequence[dict[str, Any] | Any]:
        """读取主干消息快照（供 Snapshot Fork 只读消费）。"""
        if self._trunk_messages_provider is None:
            return ()
        return self._trunk_messages_provider()

    def next_envelope_id(self) -> str:
        """分配单调递增的信封 ID（供 SignalRouter 等同层模块复用）。"""
        return self._next_env_id()

    def emit_event(self, event_type: str, payload: dict[str, Any]) -> None:
        """向外部遥测回调安全发送事件（供 SignalRouter 等同层模块复用）。"""
        self._emit_telemetry(event_type, payload)

    def add_external_tokens(self, tokens: int) -> None:
        """记入路由分叉等非 Branch 句柄的 token 消耗（计入全局 token_budget）。"""
        if tokens > 0:
            self._external_tokens += tokens

    @property
    def reserved_tokens(self) -> int:
        return sum(ticket.upper_tokens for ticket, _sent in self._token_reservations.values())

    @property
    def token_usage_unknown(self) -> bool:
        return self._token_usage_unknown

    @contextlib.contextmanager
    def verified_token_reservation(self, upper_tokens: int) -> Iterator[BranchTokenReservation]:
        """Candidate for external (router) calls only with a verified all-attempt bound.

        No estimated chars/token or arbitrary output allowance is a verified bound.
        Callers must not separately add_external_tokens() for the same usage.
        The existing live router/worker paths remain unchanged until C0 proves
        all attempts and budgets can be reconciled without duplication.
        """
        if isinstance(upper_tokens, bool) or not isinstance(upper_tokens, int) or upper_tokens < 0:
            raise ValueError("Token 预留必须为已验证的非负整数上限")
        if self._token_usage_unknown or (
            self.token_budget is not None
            and self.total_tokens_used() + self.reserved_tokens + upper_tokens > self.token_budget
        ):
            raise BranchControlError(BRANCH_BUDGET_EXCEEDED, "Token 预算不足或使用量未知")
        ticket = BranchTokenReservation(secrets.token_hex(16), upper_tokens)
        self._token_reservations[ticket.reservation_id] = (ticket, False)
        try:
            yield ticket
        finally:
            self.reconcile_token_reservation(ticket, actual_tokens=None)

    def mark_token_reservation_sent(self, ticket: BranchTokenReservation) -> None:
        current = self._token_reservations.get(ticket.reservation_id)
        if current is None or current[0] is not ticket or current[1]:
            raise ValueError("Token 预留不存在、已发送或已结算")
        if self._token_usage_unknown or (
            self.token_budget is not None
            and self.total_tokens_used() + self.reserved_tokens > self.token_budget
        ):
            raise BranchControlError(BRANCH_BUDGET_EXCEEDED, "Token 预算不足或使用量未知")
        self._token_reservations[ticket.reservation_id] = (ticket, True)
        # A possibly sent request survives a crash as unknown, never zero.
        # If a durable snapshot is expected but the write fails, do not send.
        if self.snapshot_dir is not None and not self.save_state():
            self._token_reservations[ticket.reservation_id] = (ticket, False)
            raise BranchControlError(BRANCH_BUDGET_EXCEEDED, "无法持久化在途 Token 预留，未发送")

    def reconcile_token_reservation(
        self, ticket: BranchTokenReservation, *, actual_tokens: int | None
    ) -> bool:
        current = self._token_reservations.get(ticket.reservation_id)
        if current is None or current[0] is not ticket:
            return False
        _, sent = current
        if not sent and actual_tokens is not None:
            raise ValueError("未发送请求不得提交真实 Token 使用量")
        del self._token_reservations[ticket.reservation_id]
        if sent:
            if (
                actual_tokens is None or isinstance(actual_tokens, bool)
                or not isinstance(actual_tokens, int) or actual_tokens < 0
            ):
                self._token_usage_unknown = True
            else:
                self.add_external_tokens(actual_tokens)
                if actual_tokens > ticket.upper_tokens:
                    self._token_usage_unknown = True
            # If this fails, the pre-send unknown flag remains durable.
            self.save_state()
        return True

    def _state_path(self) -> Path | None:
        return self.snapshot_dir / "state.json" if self.snapshot_dir is not None else None

    def save_state(self) -> bool:
        """原子保存可跨回合恢复的分支状态；渲染与旧 Agent 绑定不落盘。"""
        path = self._state_path()
        if path is None or self._closed:
            return False
        from xsgent.agent.branch.continuation import Continuation, SavedBranch

        try:
            state = Continuation(
                session_id=self.parent_session_id,
                branches=[SavedBranch.capture(h) for h in self._handles.values()],
                signals=self.ledger.signals_since(0),
                messages=list(self.trunk_inbox),
                goal=self.trunk_goal,
                external_tokens=self._external_tokens,
                token_usage_unknown=self._token_usage_unknown or any(
                    sent for _ticket, sent in self._token_reservations.values()
                ),
                budget=self.token_budget,
                workers=self.max_active_branches,
                mode_default_context=self.mode_default_context,
                interrupted=self._closing,
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            from xsgent.agent.worktrees import atomic_write_json

            # Ordinary existing snapshots remain byte-schema compatible.
            exclude = None if state.token_usage_unknown else {"token_usage_unknown"}
            atomic_write_json(path, state.model_dump(mode="json", exclude=exclude))
            return True
        except (OSError, ValueError, TypeError):
            return False

    def restore_state(self) -> bool:
        """从本会话快照恢复分支身份、上下文和验收关系；执行器由新 Agent 重新绑定。"""
        path = self._state_path()
        if path is None or not path.is_file():
            return False
        from xsgent.agent.branch.continuation import Continuation

        try:
            state = Continuation.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if state.session_id != self.parent_session_id:
            return False
        self.trunk_goal = state.goal
        self._external_tokens = state.external_tokens
        self._token_usage_unknown = state.token_usage_unknown
        self.token_budget = state.budget
        self.max_active_branches = state.workers
        self.mode_default_context = state.mode_default_context
        for signal in state.signals:
            self.ledger.record_signal(signal)
        self.trunk_inbox = deque(state.messages)
        active = {"starting", "running", "awaiting_approval"}
        for saved in state.branches:
            snap = saved.snapshot
            if snap.stopping:
                # A crashed stop has no trustworthy writer-exit acknowledgement.
                snap.stopping = False
                snap.pending_settlement = True
                snap.auto_resume = False
                snap.detail = "上次停止事务中断，需人工核对写者后恢复"
                if snap.worktree_id and self._worktree_store is not None:
                    try:
                        record = self._worktree_store.mark_pending_settlement(snap.worktree_id)
                        snap.worktree_state = record.state
                    except Exception as exc:
                        self._on_notice(
                            f"[{snap.branch_id}] 恢复时无法隔离待结算工作树：{type(exc).__name__}"
                        )
            if snap.state in active and snap.worktree_id and self._worktree_store is not None:
                try:
                    lease = self._worktree_store.writer_lease(snap.worktree_id)
                    # Legacy interrupted writers have no trustworthy exit evidence.
                    # Never change another process's active generation on restore.
                    if lease is None or self._worktree_store._lease_blocked(lease):
                        snap.pending_settlement = True
                        snap.detail = "上次工作树写者未可靠结算，需人工核对"
                except Exception:
                    snap.pending_settlement = True
                    snap.detail = "工作树写者租约无法核对"
            if snap.state in active:
                snap.state = "paused"
                snap.phase = "paused"
                if not snap.pending_settlement:
                    snap.detail = "回合中断，等待恢复"
                snap.auto_resume = not snap.pending_settlement
            handle = BranchHandle(
                snapshot=snap,
                snapshot_path=path.parent / f"{snap.child_id}.json",
                initial_prompt=saved.spec.prompt,
                acceptance=saved.spec.acceptance,
                spawn_spec=saved.spec,
                inbox=deque(saved.inbox),  # type: ignore[arg-type]
                pending_resume_prompt=saved.pending_resume_prompt,
                reviewer_of=saved.reviewer_of,
                verifier_branch_id=saved.verifier_branch_id,
                review_submitted=saved.review_submitted,
                last_review_approved=saved.last_review_approved,
                last_review_reason_class=saved.last_review_reason_class,
                last_review_reran_checks=saved.last_review_reran_checks,
                last_review_items=saved.last_review_items,
                last_review_diff_lines=saved.last_review_diff_lines,
                review_facts=saved.review_facts,
                last_review_feedback=saved.last_review_feedback,
                review_retry_count=saved.review_retry_count,
                acceptance_items=saved.spec.acceptance_items,
                _engine=self,
            )
            if handle.reviewer_of is not None and snap.state not in TERMINAL_STATES:
                # A verdict recorded before a restart was not a completed review
                # transaction. The new run must inspect and submit afresh.
                handle.review_submitted = False
                handle.last_review_approved = None
                handle.last_review_reason_class = None
                handle.last_review_reran_checks = None
                handle.last_review_items = ()
                handle.last_review_diff_lines = None
                handle.last_review_feedback = ""
                handle.review_retry_count = 0
                if snap.auto_resume:
                    handle.pending_resume_prompt = (
                        "上次验收执行未完整结算；请重新核对当前候选与结构化验收条目，"
                        "重新调用 branch_review，不使用旧运行的通过结论。"
                    )
            self._handles[snap.child_id] = handle
            self._by_branch_id[snap.branch_id] = handle
            self._order.append(snap.branch_id)
            if snap.branch_id.startswith("branch-") and snap.branch_id[7:].isdigit():
                self._auto_seq = max(self._auto_seq, int(snap.branch_id[7:]))
        for handle in self._handles.values():
            if handle.snapshot.state != "awaiting_review":
                continue
            verifier = self._by_branch_id.get(handle.verifier_branch_id or "")
            if (
                verifier is None or verifier.snapshot.state in TERMINAL_STATES
                or verifier.snapshot.pending_settlement
                or verifier.reviewer_of != handle.snapshot.branch_id
            ):
                handle.snapshot.state = "blocked"
                handle.snapshot.phase = "blocked"
                handle.snapshot.detail = "恢复时验收事务不完整或已失效，需重新验收"
                handle.snapshot.last_error = handle.snapshot.detail
                handle.persist()
        return True

    def resume_after_restore(self) -> None:
        """自动续跑上次回合中断的活跃分支；用户显式暂停的分支保留 paused。"""
        if self._token_usage_unknown and self.token_budget is not None:
            self._check_budget()
            return
        changed = False
        for handle in self._handles.values():
            snap = handle.snapshot
            if snap.state != "paused" or not snap.auto_resume or snap.pending_settlement:
                continue
            snap.state = "queued"
            snap.phase = "queued"
            snap.auto_resume = False
            snap.detail = "等待恢复执行"
            if snap.turns == 0:
                # 尚未真正执行过：按原首轮任务启动，不能把恢复提示当成任务提示。
                handle.pending_resume_prompt = None
            elif handle.pending_resume_prompt is None:
                handle.pending_resume_prompt = (
                    f"继续分支 @{snap.branch_id} 之前未完成的任务；复用同一子会话、"
                    "worktree 与已确认结论，从断点继续，不要重复已完成的工作。"
                )
            handle.add_event("resumed", "回合恢复，排队等待执行槽位")
            handle.persist()
            self.graph.append("branch/resumed", branch_id=snap.branch_id, state="queued")
            changed = True
        if self._handles:
            self._schedule_queued_branches()
        if changed:
            self._notify()

    def _is_current_run(self, handle: BranchHandle, run_id: str | None) -> bool:
        return (
            run_id is not None
            and self._handles.get(handle.snapshot.child_id) is handle
            and handle.current_run_id == run_id
        )

    def _can_accept_run_callback(self, handle: BranchHandle, run_id: str | None) -> bool:
        return (
            self._is_current_run(handle, run_id)
            and handle.snapshot.state in ACTIVE_STATES
            and not handle.cancel_reason
            and not handle.stopping
            and not self._closing
            and not handle.snapshot.pending_settlement
        )

    def drain_run_inbox(self, handle: BranchHandle, run_id: str | None) -> list[InboxEnvelope]:
        if not self._can_accept_run_callback(handle, run_id):
            return []
        return handle.drain_inbox()

    def record_run_action(
        self, handle: BranchHandle, run_id: str | None, step: int,
        tool_name: str, arguments: str, result: str,
    ) -> None:
        if self._can_accept_run_callback(handle, run_id):
            handle.record_action(step, tool_name, arguments, result)

    def record_run_injected(
        self, handle: BranchHandle, run_id: str | None, env: InboxEnvelope, step: int
    ) -> None:
        if self._can_accept_run_callback(handle, run_id):
            handle.record_envelope_injected(env, step)

    def enqueue_run_notice(
        self, handle: BranchHandle, run_id: str | None, text: str
    ) -> bool:
        if not self._can_accept_run_callback(handle, run_id):
            return False
        self.deliver_envelope(handle.snapshot.branch_id, InboxEnvelope(
            id=self._next_env_id(), kind="branch_steer",
            sender=handle.snapshot.parent_branch_id, text=text, wake=False,
        ))
        return True

    def bind_run_handoff(
        self, handle: BranchHandle, run_id: str | None, handoff_id: str
    ) -> bool:
        if not self._is_current_run(handle, run_id):
            return False
        if handle.handoff_id not in (None, handoff_id):
            return False
        handle.snapshot.handoff_id = handoff_id
        handle.persist()
        return True

    def writer_session_ids(self, handle: BranchHandle) -> set[str]:
        """The branch and descendants, never unrelated parent/sibling sessions."""
        return {handle.snapshot.child_id} | {
            other.snapshot.child_id for other in self._handles.values()
            if self._is_descendant_of(other, handle.snapshot.branch_id)
        }

    def has_unsettled_descendants(self, handle: BranchHandle) -> bool:
        return any(
            self._is_descendant_of(other, handle.snapshot.branch_id)
            and (other.snapshot.pending_settlement or other.stopping
                 or other.snapshot.state in ACTIVE_STATES | {"queued", "awaiting_review"})
            for other in self._handles.values()
        )

    def mark_pending_settlement(self, handle: BranchHandle, run_id: str | None) -> bool:
        if not self._is_current_run(handle, run_id):
            return False
        handle.snapshot.pending_settlement = True
        handle.snapshot.auto_resume = False
        handle.snapshot.detail = "后台写者或清理尚未结算，禁止自动续跑或交付"
        handle.persist()
        self._notify()
        return True

    async def persist_pending_settlement(
        self, handle: BranchHandle, run_id: str | None
    ) -> None:
        """Mark the branch first, then quarantine the known local worktree."""
        if not self.mark_pending_settlement(handle, run_id):
            return
        if handle.worktree_id and self._worktree_store is not None:
            try:
                record = await asyncio.shield(asyncio.to_thread(
                    self._worktree_store.mark_pending_settlement, handle.worktree_id,
                    writer_generation=handle.writer_generation,
                ))
                self.record_worktree_state(handle, run_id, record.state, persist=True)
            except Exception as exc:
                self._on_notice(
                    f"[{handle.snapshot.branch_id}] 无法写入工作树待结算标记：{type(exc).__name__}"
                )

    def record_run_model(
        self, handle: BranchHandle, run_id: str | None, model: str | None
    ) -> bool:
        """Bind a resolved model only for the current live branch run."""
        if not self._can_accept_run_callback(handle, run_id):
            return False
        snap = handle.snapshot
        if isinstance(model, str) and model.strip() and not snap.model:
            snap.model = model.strip()
        self.trace.model(snap, model)
        return True

    def record_phase(
        self, handle: BranchHandle, run_id: str | None, phase: StatusPhase, detail: str
    ) -> bool:
        """Only the active run may advance its UI phase and approval state."""
        snap = handle.snapshot
        if not self._can_accept_run_callback(handle, run_id):
            return False
        snap.phase = str(phase)
        snap.detail = detail
        if phase is StatusPhase.AWAITING_APPROVAL:
            snap.state = "awaiting_approval"
        elif snap.state == "awaiting_approval":
            snap.state = "running"
        # Retain existing snapshot write cadence; phase is a live projection.
        return True

    def record_worktree_state(
        self, handle: BranchHandle, run_id: str | None, state: str, *, persist: bool = False
    ) -> bool:
        """Project the worktree store's state into the matching branch run."""
        if not self._is_current_run(handle, run_id):
            return False
        handle.snapshot.worktree_state = state
        if persist:
            handle.persist()
        return True

    def reconcile_usage(
        self, handle: BranchHandle, run_id: str | None, usage: dict[str, int]
    ) -> bool:
        """Set cumulative usage before settlement; never mutate a superseded run."""
        if not self._is_current_run(handle, run_id):
            return False
        handle.snapshot.usage = normalize_usage(usage)
        return True

    def record_usage(
        self, handle: BranchHandle, usage: dict[str, int], *, run_id: str | None
    ) -> bool:
        """以子会话累计值更新快照与审计，含压缩用量，结算时不会再次累加。"""
        if handle.snapshot.state not in ACTIVE_STATES:
            return False
        if not self.reconcile_usage(handle, run_id, usage):
            return False
        snap = handle.snapshot
        handle.persist()
        self._emit_telemetry(
            "branch/usage",
            {
                "branch_id": snap.branch_id,
                "child_id": snap.child_id,
                "model": snap.model,
                "role": snap.role,
                "is_verifier": handle.reviewer_of is not None,
                "turns": snap.turns,
                "usage": dict(snap.usage),
            },
        )
        self._check_budget()
        return True

    def total_tokens_used(self) -> int:
        """汇总所有分支与已记账路由分叉的累计 token 消耗。"""
        return (
            sum(int(h.snapshot.usage.get("total_tokens", 0) or 0) for h in self._handles.values())
            + self._external_tokens
        )

    def _emit_telemetry(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            with contextlib.suppress(Exception):
                self._on_event(event_type, payload)

    # ---- 设计 0030：run 身份与单次终止记录 ----------------------------------------

    def _resolve_base_commit(self) -> str | None:
        """只读解析工作区 HEAD 作为 base_commit；非 git 目录返回 None。"""
        if self._base_commit_resolved:
            return self._base_commit_cache
        self._base_commit_resolved = True
        if self._root is None or not (self._root / ".git").exists():
            return None
        import subprocess

        from xsgent.agent.git_state import run_internal_git

        try:
            proc = run_internal_git(
                self._root,
                "rev-parse",
                "--verify",
                "-q",
                "HEAD",
                purpose="internal_query",
                timeout=2,
                disable_filters=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        self._base_commit_cache = proc.stdout.strip() or None
        return self._base_commit_cache

    def begin_run(
        self,
        handle: BranchHandle,
        *,
        effective_budget_ms: int | None = None,
        hard_cap_ms: int | None = None,
    ) -> RunTrace:
        """开始一次分支激活（spawn 或驻留唤醒）：生成新 run_id 并写 branch/run_started。"""
        if self._budget_resolver is not None and effective_budget_ms is None:
            with contextlib.suppress(Exception):
                effective_budget_ms, hard_cap_ms = self._budget_resolver(handle)
        parent_run_id = handle.current_run_id or None
        handle.writer_generation = None
        parent_turn_id = None
        if self._parent_turn_provider is not None:
            with contextlib.suppress(Exception):
                parent_turn_id = self._parent_turn_provider()
        trace = RunTrace(
            run_id=new_run_id(),
            branch_id=handle.snapshot.branch_id,
            parent_turn_id=parent_turn_id,
            child_id=handle.snapshot.child_id,
            worktree_id=handle.snapshot.worktree_id,
            base_commit=self._resolve_base_commit(),
            effective_budget_ms=effective_budget_ms,
            hard_cap_ms=hard_cap_ms if hard_cap_ms is not None else effective_budget_ms,
            parent_run_id=parent_run_id,
        )
        self._runs[trace.run_id] = trace
        handle.current_run_id = trace.run_id
        handle.cancel_reason = ""
        handle.cancel_source = ""
        self._emit_telemetry("branch/run_started", trace.started_payload())
        return trace

    def trace_for(self, run_id: str | None) -> RunTrace | None:
        """按 run_id 查询 run 追踪记录。"""
        return self._runs.get(run_id) if run_id else None

    def share_evidence(
        self,
        handle: BranchHandle,
        *,
        path: str,
        ref: str = "",
        line_range: tuple[int, int] | None = None,
        version_digest: str | None = None,
        permission_scope: str = "workspace_write",
    ) -> EvidenceRecord:
        """登记一条可跨分支复用的证据引用（不存源码正文，只存引用与版本摘要）。"""
        workspace = str((self._root or Path.cwd()).resolve())
        return self.evidence.record(
            workspace=workspace,
            path=path,
            version_digest=version_digest,
            line_range=line_range,
            ref=ref,
            permission_scope=permission_scope,
            source_run=handle.current_run_id,
        )

    def reuse_evidence(
        self,
        evidence_id: str,
        *,
        permission_scope: str,
        root: Path | None = None,
    ) -> dict[str, Any]:
        """重验后复用证据引用；版本漂移、脏树、越界或权限不足都拒绝。"""
        workspace = str((self._root or Path.cwd()).resolve())
        return self.evidence.reuse(
            evidence_id,
            workspace=workspace,
            root=root or self._root or Path.cwd(),
            permission_scope=permission_scope,
        )

    def mark_cancel(self, handle: BranchHandle, reason: str, source: str) -> tuple[str, str]:
        """在发出取消前记录终止原因；同一条 run 首个控制事件胜出。"""
        trace = self._runs.get(handle.current_run_id) if handle.current_run_id else None
        if trace is not None:
            final = trace.claim_terminal(reason, source)
        else:
            final = (normalize_cancel_reason(reason), normalize_cancel_source(source))
        handle.cancel_reason, handle.cancel_source = final
        return final

    def _next_env_id(self) -> str:
        self._env_seq += 1
        return f"env-{self._env_seq}"

    def _spawn_bg(self, coro: Awaitable[Any], *, name: str | None = None) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)  # type: ignore[arg-type]
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _notify(self) -> None:
        async def _pulse() -> None:
            async with self._changed:
                self._changed.notify_all()

        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop()
            self._spawn_bg(_pulse())

    async def _notify_async(self) -> None:
        async with self._changed:
            self._changed.notify_all()

    def _check_budget(self) -> bool:
        if self.token_budget is None:
            return False
        used = self.total_tokens_used()
        if used < self.token_budget and not self._token_usage_unknown:
            self.budget_exceeded = False
            return False
        if self.budget_exceeded:
            return True
        self.budget_exceeded = True
        payload: dict[str, Any] = {"budget": self.token_budget, "used": used}
        if self._token_usage_unknown:
            payload["usage_unknown"] = True
        self.graph.append("branch/budget_exceeded", **payload)
        self._emit_telemetry("branch/budget_exceeded", payload)
        self._on_notice(
            "分支 Token 使用量未知，停止派发新分支，需核对账目。"
            if self._token_usage_unknown else
            f"分支全局 token 预算已用尽（{used}/{self.token_budget}），停止派发新分支。"
        )
        return True

    def _require_budget(self) -> None:
        if self._check_budget():
            raise BranchControlError(
                BRANCH_BUDGET_EXCEEDED,
                "会话全局 Token 使用量未知"
                if self._token_usage_unknown else
                f"达到会话全局 token_budget 上限（{self.total_tokens_used()}/{self.token_budget}）",
                next_action="停止派发新分支，基于现有结果收敛总结",
                data={"used": self.total_tokens_used(), "budget": self.token_budget},
            )

    # ---- Trunk 信箱 ---------------------------------------------------------------

    def notify_user_input(self) -> None:
        """用户插话仍由界面队列持有；这里只唤醒显式的主干等待。"""
        self._user_input_pending = True
        self._notify()

    def acknowledge_user_input(self) -> None:
        self._user_input_pending = False

    def enqueue_trunk_envelope(self, env: InboxEnvelope) -> None:
        """向 Trunk 步间信箱投递信封；hard 级别同时拉起硬转向事件。"""
        self.trunk_inbox.append(env)
        if env.urgency == "hard":
            self.trunk_hard_steer_event.set()
        self.save_state()
        self._notify()

    def drain_trunk_inbox(self) -> list[InboxEnvelope]:
        """原子取出并清空 Trunk 步间信箱。"""
        if not self.trunk_inbox:
            return []
        items = list(self.trunk_inbox)
        self.trunk_inbox.clear()
        return items

    def has_pending_trunk_inbox(self) -> bool:
        return any(env.kind != "system_permission" for env in self.trunk_inbox)

    def record_envelope_injected(self, branch_id: str, env: InboxEnvelope, step: int) -> None:
        """统一向 graph.jsonl 与遥测写入 branch/injected 事件。"""
        payload = {
            "branch_id": branch_id,
            "step": step,
            "signal_id": env.signal_id,
            "kind": env.kind,
            "sender": env.sender,
            "urgency": env.urgency,
        }
        self.graph.append("branch/injected", **payload)
        self._emit_telemetry("branch/injected", payload)

    # ---- 命名与解析 ---------------------------------------------------------------

    def _allocate_branch_id(self, requested: str | None) -> str:
        if requested is not None and requested.strip():
            cleaned = requested.strip().lstrip("@").lower()
            if not BRANCH_NAME_PATTERN.fullmatch(cleaned) or cleaned in RESERVED_BRANCH_NAMES:
                raise BranchControlError(
                    BRANCH_NAME_CONFLICT,
                    f"分支名 {requested!r} 不合法或为保留名",
                    next_action="更换合法短名（小写字母/数字/-/_）",
                )
            if cleaned in self._by_branch_id:
                raise BranchControlError(
                    BRANCH_NAME_CONFLICT,
                    f"分支名 {cleaned!r} 在当前会话已存在",
                    next_action="更换唯一短名，或用 branch_send 复用已有分支",
                    data={"branch_id": cleaned},
                )
            return cleaned
        while True:
            self._auto_seq += 1
            candidate = f"branch-{self._auto_seq}"
            if candidate not in self._by_branch_id:
                return candidate

    def _is_descendant_of(self, target: BranchHandle, ancestor_id: str) -> bool:
        """判断 target 是否沿 parent_branch_id 可达 ancestor_id（严格不含自身）。"""
        if ancestor_id == "trunk":
            return True
        cur = target.snapshot.parent_branch_id
        visited: set[str] = set()
        while cur and cur != "trunk" and cur not in visited:
            if cur == ancestor_id:
                return True
            visited.add(cur)
            parent = self._by_branch_id.get(cur)
            if parent is None:
                return False
            cur = parent.snapshot.parent_branch_id
        return False

    def resolve(self, ref: str, *, caller_branch_id: str = "trunk") -> BranchHandle:
        """按 branch_id / child_id / worktree_id 解析唯一分支句柄；普通分支仅可访问后代。"""
        needle = ref.strip().lstrip("@")
        if not needle:
            raise BranchControlError(
                BRANCH_NOT_FOUND,
                "未提供 branch_id",
                next_action="用 branch_list 查询可用分支",
            )
        direct: BranchHandle | None = None
        if needle in self._by_branch_id:
            direct = self._by_branch_id[needle]
        elif needle in self._handles:
            direct = self._handles[needle]
        if direct is not None:
            if caller_branch_id != "trunk" and not self._is_descendant_of(direct, caller_branch_id):
                raise BranchControlError(
                    BRANCH_NOT_FOUND,
                    f"找不到分支或无权访问：{needle}",
                    next_action="普通分支只能操作自身派生出的后代分支",
                )
            return direct
        matches = [
            h
            for h in self._handles.values()
            if needle in (h.snapshot.branch_id, h.snapshot.child_id, h.snapshot.worktree_id)
            and (caller_branch_id == "trunk" or self._is_descendant_of(h, caller_branch_id))
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise BranchControlError(
                BRANCH_AMBIGUOUS,
                f"标识符 {needle!r} 匹配到 {len(matches)} 个分支",
                next_action="传入唯一 branch_id 或完整 child_id",
                data={
                    "candidates": [
                        {
                            "branch_id": h.snapshot.branch_id,
                            "child_id": h.snapshot.child_id,
                            "state": h.snapshot.state,
                        }
                        for h in matches
                    ]
                },
            )
        raise BranchControlError(
            BRANCH_NOT_FOUND,
            f"找不到分支：{needle}",
            next_action="用 branch_list 查询可用分支",
        )

    # ---- 上下文构造 ---------------------------------------------------------------

    def _build_dependency_handoffs(self, dep_ids: Sequence[str]) -> list[dict[str, str]]:
        handoffs: list[dict[str, str]] = []
        for dep_id in dep_ids:
            dep = self._by_branch_id.get(dep_id)
            if dep is None:
                continue
            item: dict[str, str] = {
                "branch_id": dep.snapshot.branch_id,
                "state": dep.snapshot.state,
                "summary": dep.snapshot.result_preview or "（已完成，无文本摘要）",
            }
            if dep.snapshot.worktree_id:
                item["worktree_id"] = dep.snapshot.worktree_id
            handoffs.append(item)
        return handoffs

    def _build_known_read_summary(self, *, exclude_branch_id: str) -> str:
        """汇总父级与已结束兄弟分支已读文件路径，避免子代理重复探索（上限 800 字符）。"""
        seen_paths: list[str] = []
        seen_set: set[str] = set()

        def _collect_from_messages(msgs: Sequence[Any]) -> None:
            for msg in msgs:
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                for call in msg.get("tool_calls") or ():
                    if not isinstance(call, dict):
                        continue
                    fn = call.get("function") or {}
                    if fn.get("name") not in ("read_file", "read_symbol", "outline"):
                        continue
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
                    if isinstance(path, str) and path and path not in seen_set:
                        seen_set.add(path)
                        seen_paths.append(path)

        if self._trunk_messages_provider is not None:
            with contextlib.suppress(Exception):
                _collect_from_messages(self._trunk_messages_provider())
        for bid, other in self._by_branch_id.items():
            if bid == exclude_branch_id:
                continue
            if other.session_obj is not None:
                msgs = getattr(other.session_obj, "messages", None)
                if isinstance(msgs, Sequence) and not isinstance(msgs, (str, bytes)):
                    _collect_from_messages(msgs)

        if not seen_paths:
            return ""
        header = (
            "<known_workspace_facts>\n"
            "以下文件已由父级或兄弟分支读取过；除非你要编辑该文件或需要核对未给出的细节，否则不必整文件重读：\n"
        )
        lines: list[str] = []
        used = len(header) + 32
        for p in seen_paths:
            entry = f"- {p}\n"
            if used + len(entry) > 760:
                lines.append(f"- ...（其余 {len(seen_paths) - len(lines)} 个已读文件省略）\n")
                break
            lines.append(entry)
            used += len(entry)
        return header + "".join(lines) + "</known_workspace_facts>"

    def _prepare_context(
        self,
        handle: BranchHandle,
        *,
        prompt: str,
    ) -> tuple[list[dict[str, Any]], str]:
        """按 context_mode 构造 ``(历史前缀消息副本, 首轮 user 指令)``。"""
        spec = handle.spawn_spec
        mode = handle.snapshot.context_mode
        handoffs = self._build_dependency_handoffs(handle.snapshot.depends_on)
        facts_summary = self.ledger.render_summary(MAX_LEDGER_SUMMARY_CHARS)
        known_reads = self._build_known_read_summary(exclude_branch_id=handle.snapshot.branch_id)
        if known_reads:
            facts_summary = f"{facts_summary}\n\n{known_reads}" if facts_summary else known_reads
        hypothesis = handle.snapshot.hypothesis
        acceptance = handle.acceptance
        write_scopes = handle.snapshot.write_scopes
        wt_info = f"worktree_id={handle.worktree_id}" if handle.worktree_id else ""
        boundary = describe_task_boundary(
            deliverables=write_scopes,
            acceptance_items=getattr(handle, "acceptance_items", ()),
            acceptance=acceptance,
            description=handle.snapshot.description,
        )

        if mode == "fork":
            parent_branch_id = handle.snapshot.parent_branch_id
            raw_parent: Sequence[dict[str, Any] | Any] = ()
            if parent_branch_id != "trunk":
                parent_handle = self._by_branch_id.get(parent_branch_id)
                if parent_handle is not None and parent_handle.session_obj is not None:
                    parent_msgs = getattr(parent_handle.session_obj, "messages", None)
                    if isinstance(parent_msgs, Sequence) and not isinstance(
                        parent_msgs, (str, bytes)
                    ):
                        raw_parent = parent_msgs
            if not raw_parent and self._trunk_messages_provider is not None:
                raw_parent = self._trunk_messages_provider()
            prefix = sanitize_fork_messages(
                raw_parent,
                max_context_tokens=min(self.max_context_tokens, spec.context_soft_limit)
                if spec is not None
                else self.max_context_tokens,
                instruction=None,
            )
            tail_prompt = assemble_clean_prompt(
                facts_summary=facts_summary,
                dependency_handoffs=handoffs,
                hypothesis=hypothesis,
                prompt=prompt,
                acceptance=acceptance,
                write_scopes=write_scopes,
                worktree_info=wt_info,
            )
            first_user = f"[分支起点]\n{tail_prompt}\n\n{boundary}"
            return prefix, first_user

        if mode == "clean":
            first_user = assemble_clean_prompt(
                facts_summary=facts_summary,
                dependency_handoffs=handoffs,
                hypothesis=hypothesis,
                prompt=prompt,
                acceptance=acceptance,
                write_scopes=write_scopes,
                worktree_info=wt_info,
            )
            return [], f"{first_user}\n\n{boundary}"

        # summary（默认）
        first_user = assemble_summary_prompt(
            trunk_goal=self.trunk_goal,
            dependency_handoffs=handoffs,
            facts_summary=facts_summary,
            hypothesis=hypothesis,
            prompt=prompt,
            acceptance=acceptance,
            write_scopes=write_scopes,
            worktree_info=wt_info,
        )
        return [], f"{first_user}\n\n{boundary}"

    # ---- 分支创建与调度 -----------------------------------------------------------

    def spec_from_args(
        self,
        args: BranchSpawnArgs,
        *,
        parent_branch_id: str = "trunk",
        depth: int = 1,
    ) -> BranchSpec:
        """把工具参数 BranchSpawnArgs 规范化为 BranchSpec。"""
        isolation: Literal["none", "worktree"] = (
            "worktree" if (args.isolation == "worktree" or args.worktree_id) else "none"
        )
        spec = BranchSpec(
            name=args.name,
            description=args.description,
            prompt=args.prompt,
            role=args.role,
            hypothesis=args.hypothesis,
            context=args.context,
            wait=args.wait,
            queue_if_full=(
                args.queue_if_full
                if "queue_if_full" in args.model_fields_set
                else self.mode_default_context is not None and not args.wait
            ),
            context_soft_limit=args.context_soft_limit,
            keep_alive=args.keep_alive,
            depends_on=tuple(args.depends_on or ()),
            write_scopes=tuple(args.write_scopes or ()),
            acceptance=args.acceptance,
            acceptance_items=tuple(
                AcceptanceItem(
                    id=item.id,
                    statement=item.statement,
                    kind=item.kind,
                    evidence=item.evidence,
                )
                for item in (args.acceptance_items or ())
            ),
            isolation=isolation,
            worktree_id=args.worktree_id,
            verify=args.verify,
            model=args.model,
            reasoning_effort=args.reasoning_effort,
            timeout_seconds=args.timeout_seconds,
            mcp_servers=tuple(args.mcp_servers) if args.mcp_servers is not None else None,
            parent_branch_id=parent_branch_id,
            depth=depth,
        )
        self._require_acceptance_when_verify(spec)
        return spec

    @staticmethod
    def _require_acceptance_when_verify(spec: BranchSpec) -> None:
        if spec.verify and not spec.acceptance.strip() and not spec.acceptance_items:
            raise BranchControlError(
                SIGNAL_INVALID,
                "verify=True 时必须提供非空 acceptance 或至少一条 acceptance_items",
                next_action="补充具体验收标准后重试，或改用 verify=false",
            )

    def _validate_dependencies(self, dep_ids: Sequence[str], *, self_id: str) -> list[str]:
        """校验 depends_on 全部存在且未进入失败态；返回尚未就绪的依赖列表。"""
        pending: list[str] = []
        for dep_id in dep_ids:
            if dep_id == self_id:
                raise BranchControlError(
                    BRANCH_DEPENDENCY_INVALID,
                    f"分支 {self_id} 不能依赖自身",
                    next_action="移除自依赖后重试",
                )
            dep = self._by_branch_id.get(dep_id)
            if dep is None:
                raise BranchControlError(
                    BRANCH_DEPENDENCY_INVALID,
                    f"前置依赖分支不存在：{dep_id}",
                    next_action="用 branch_list 核对有效 branch_id",
                    data={"dependency": dep_id},
                )
            state = dep.snapshot.state
            if state in DEP_FAILED_STATES:
                raise BranchControlError(
                    BRANCH_DEPENDENCY_INVALID,
                    f"前置依赖分支 {dep_id} 已处于不可用状态：{state}",
                    next_action="用 branch_list 核对依赖状态，或重派前置分支",
                    data={"dependency": dep_id, "state": state},
                )
            if state not in DEP_READY_STATES:
                pending.append(dep_id)
        return pending

    def _register_handle(
        self,
        *,
        branch_id: str,
        spec: BranchSpec,
        context_mode: ContextMode,
        initial_state: BranchState,
        slot_held: bool,
        reviewer_of: str | None = None,
    ) -> BranchHandle:
        child_id = _new_child_id(self.parent_session_id)
        snap_path = (
            self.snapshot_dir / f"{child_id}.json" if self.snapshot_dir is not None else None
        )
        snapshot = BranchSnapshot(
            branch_id=branch_id,
            child_id=child_id,
            parent_session_id=self.parent_session_id,
            parent_branch_id=spec.parent_branch_id,
            depth=spec.depth,
            role=spec.role,
            description=spec.description,
            hypothesis=spec.hypothesis,
            context_mode=context_mode,
            depends_on=list(spec.depends_on),
            write_scopes=list(spec.write_scopes),
            isolation=spec.isolation,
            worktree_id=spec.worktree_id,
            verify=spec.verify,
            keep_alive=spec.keep_alive,
            model=spec.model,
            reasoning_effort=spec.reasoning_effort,
            state=initial_state,
            phase=initial_state,
        )
        handle = BranchHandle(
            snapshot=snapshot,
            snapshot_path=snap_path,
            initial_prompt=spec.prompt,
            acceptance=spec.acceptance,
            acceptance_items=spec.acceptance_items,
            spawn_spec=spec,
            reviewer_of=reviewer_of,
            _slot_held=slot_held,
            _engine=self,
        )
        self._handles[child_id] = handle
        self._by_branch_id[branch_id] = handle
        self._order.append(branch_id)
        handle.add_event(
            "spawned",
            f"分支 {branch_id} 创建（state={initial_state}，ctx={context_mode}）",
        )
        handle.persist()
        dispatch = {
            "step": spec.step,
            "batch_id": spec.batch_id,
            "call_id": spec.call_id,
            "worktree_origin": spec.worktree_origin,
            "reviewer_of": reviewer_of,
        }
        self.graph.append(
            "branch/spawned",
            **dispatch,
            branch_id=branch_id,
            child_id=child_id,
            parent=spec.parent_branch_id,
            context_mode=context_mode,
            depends_on=list(spec.depends_on),
            role=spec.role,
            worktree_id=spec.worktree_id,
            state=initial_state,
            description=spec.description,
            hypothesis=spec.hypothesis,
            model=spec.model,
        )
        self._emit_telemetry(
            "branch/spawned",
            {
                **dispatch,
                "branch_id": branch_id,
                "child_id": child_id,
                "parent": spec.parent_branch_id,
                "context_mode": context_mode,
                "depends_on": list(spec.depends_on),
                "role": spec.role,
                "worktree_id": spec.worktree_id,
                "state": initial_state,
                "description": spec.description,
                "hypothesis": spec.hypothesis,
                "model": spec.model,
            },
        )
        return handle

    def _write_conflict(self, spec: BranchSpec) -> str | None:
        """按路径组件比较在途写入范围，包括独立 worktree，避免同名文件前缀误判。"""

        def parts(path: str) -> tuple[str, ...]:
            return Path(os.path.normcase(os.path.normpath(path.strip().replace("\\", "/")))).parts

        wanted = [parts(scope) for scope in spec.write_scopes]
        for other in self._handles.values():
            snap = other.snapshot
            if (
                snap.state not in ACTIVE_STATES and snap.state != "awaiting_review"
                and not other.stopping and not snap.pending_settlement and not other._slot_held
            ):
                continue
            if spec.worktree_id and spec.worktree_id == snap.worktree_id:
                return f"与 @{snap.branch_id} 共用 {spec.worktree_id}"
            if (
                (snap.pending_settlement or other.stopping)
                and not spec.worktree_id and not snap.worktree_id
                and (not spec.write_scopes or not snap.write_scopes)
            ):
                return f"共享工作区 @{snap.branch_id} 存在未结算写者且范围不明"

            for scope in snap.write_scopes:
                current = parts(scope)
                for path in wanted:
                    length = min(len(current), len(path))
                    if path[:length] == current[:length]:
                        return f"与 @{snap.branch_id} 的 write_scopes 重叠（{scope}）"
        return None

    def spawn_handle(self, spec: BranchSpec) -> BranchHandle:
        """同步注册并启动（或排队）一个分支句柄。"""
        if self._closing or self._closed:
            raise BranchControlError(BRANCH_NOT_RESUMABLE, "引擎正在关闭，禁止创建新分支")
        self._require_budget()
        self._require_acceptance_when_verify(spec)
        parent_depth = max(0, spec.depth - 1)
        if spec.parent_branch_id != "trunk":
            parent = self._by_branch_id.get(spec.parent_branch_id)
            if parent is not None:
                parent_depth = parent.snapshot.depth
        effective_depth = parent_depth + 1
        if parent_depth >= self.max_branch_depth:
            raise BranchControlError(
                BRANCH_DEPTH_EXCEEDED,
                f"当前深度 {parent_depth} 已达 max_branch_depth={self.max_branch_depth}",
                next_action="直接在当前分支完成或向父级发射信号",
                data={"depth": parent_depth, "max_branch_depth": self.max_branch_depth},
            )

        branch_id = self._allocate_branch_id(spec.name)
        pending_deps = self._validate_dependencies(spec.depends_on, self_id=branch_id)
        context_mode = resolve_context_mode(
            spec.context,
            default_context=self.branch_default_context,
            mode_default=self.mode_default_context,
        )
        normalized_spec = replace(spec, name=branch_id, context=context_mode, depth=effective_depth)
        conflict = self._write_conflict(spec)
        queue_reason = ""
        if pending_deps:
            queue_reason = f"等待前置依赖：{', '.join(pending_deps)}"
        elif conflict:
            queue_reason = f"{conflict}，等待前一分支释放写入范围"
            self._on_notice(f"分支 @{branch_id} {queue_reason}")
        elif spec.queue_if_full and self.active_count >= self.max_active_branches:
            queue_reason = "等待空闲执行槽位"
        if queue_reason:
            handle = self._register_handle(
                branch_id=branch_id,
                spec=normalized_spec,
                context_mode=context_mode,
                initial_state="queued",
                slot_held=False,
            )
            handle.snapshot.detail = queue_reason
            handle.add_event("queued", queue_reason)
            handle.persist()
            self._notify()
            return handle

        if self.active_count >= self.max_active_branches:
            raise BranchControlError(
                BRANCH_LIMIT_REACHED,
                f"活跃分支槽位已满（{self.active_count}/{self.max_active_branches}），不排队",
                next_action='调用 branch_wait(until="any") 或自行处理',
                data={
                    "active": self.active_count,
                    "max_active_branches": self.max_active_branches,
                },
            )

        handle = self._register_handle(
            branch_id=branch_id,
            spec=normalized_spec,
            context_mode=context_mode,
            initial_state="starting",
            slot_held=True,
        )
        prefix, first_prompt = self._prepare_context(handle, prompt=normalized_spec.prompt)
        handle.context_messages = prefix
        self._launch_turn(handle, first_prompt, initial_messages=prefix, is_first_turn=True)
        return handle

    async def spawn(self, spec: BranchSpec) -> str | dict[str, Any]:
        """按 §5.1 工具返回契约切出分支：

        - ``wait=True`` 且非 ``queued``：等待稳态并返回精简结果文本（含 worktree / idle 提示）。
        - ``wait=False`` 或因 ``depends_on`` 处于 ``queued``：立即返回紧凑 JSON 字典。
        """
        handle = self.spawn_handle(spec)
        if not spec.wait or handle.snapshot.state == "queued":
            return {
                "branch_id": handle.snapshot.branch_id,
                "child_id": handle.snapshot.child_id,
                "state": handle.snapshot.state,
                "detail": handle.snapshot.detail,
                "context_mode": handle.snapshot.context_mode,
                "worktree_id": handle.snapshot.worktree_id,
                "depends_on": list(handle.snapshot.depends_on),
                "next_action": (
                    "可继续推进主线，或用 "
                    f'branch_wait(branch_ids=["{handle.snapshot.branch_id}"], until="any") 等待进展'
                ),
            }

        await self.wait([handle.snapshot.branch_id], until="done")
        snap = handle.snapshot
        self.trace.stage(spec.parent_branch_id, spec.call_id, snap)
        wt_note = (
            f"\n\n[worktree] worktree_id={snap.worktree_id}"
            + (f"（状态：{snap.worktree_state}）" if snap.worktree_state else "")
            if snap.worktree_id
            else ""
        )
        idle_note = (
            f"\n\n[branch] 分支 {snap.branch_id} 已进入 idle 驻留，"
            f'可用 branch_send(branch_id="{snap.branch_id}", text=...) 继续追问。'
            if snap.state == "idle"
            else ""
        )
        if snap.state in ("completed", "idle"):
            full_text = handle.last_answer or snap.result_preview or "（已完成）"
            return full_text + wt_note + idle_note
        return (
            f"错误：分支 {snap.branch_id} 结束于状态 {snap.state}："
            f"{snap.last_error or '无详细信息'}"
        ) + wt_note

    # ---- 执行循环、slot 释放、LRU 与 DAG 调度 -------------------------------------

    def _release_slot(self, handle: BranchHandle) -> None:
        if handle._slot_held:
            handle._slot_held = False

    def _evict_idle_if_needed(self) -> None:
        idles = [h for h in self._handles.values() if h.snapshot.state == "idle"]
        if len(idles) <= self.max_idle_branches:
            return
        idles.sort(key=lambda h: h.last_active_mono)
        overflow = len(idles) - self.max_idle_branches
        for h in idles[:overflow]:
            h.snapshot.state = "closed"
            h.snapshot.phase = "closed"
            h.snapshot.detail = "LRU 自动回收"
            h.add_event("closed", "idle 数量超限，按 LRU 自动关闭（有改动 worktree 已保留）")
            h.persist()
            self.graph.append("branch/closed", branch_id=h.snapshot.branch_id, reason="lru")
            if h.on_close is not None:
                with contextlib.suppress(RuntimeError):
                    self._spawn_bg(h.on_close(), name=f"branch-close:{h.snapshot.branch_id}")

    def _transition_blocked(self, handle: BranchHandle, reason: str) -> None:
        handle.snapshot.state = "blocked"
        handle.snapshot.phase = "blocked"
        handle.snapshot.last_error = reason
        handle.add_event("blocked", reason)
        handle.persist()
        self.graph.append("branch/blocked", branch_id=handle.snapshot.branch_id, reason=reason)
        self._emit_telemetry(
            "branch/blocked", {"branch_id": handle.snapshot.branch_id, "reason": reason}
        )
        self.enqueue_trunk_envelope(
            InboxEnvelope(
                id=self._next_env_id(),
                kind="branch_escalation",
                sender=handle.snapshot.branch_id,
                text=f"分支 @{handle.snapshot.branch_id} 已阻塞：{reason}",
                urgency="hard",
            )
        )

    def _schedule_queued_branches(self) -> None:
        """扫描 queued 分支（含待运行 verifier 与依赖就绪分支）：级联阻塞或按 FIFO 占槽拉起。"""
        if self._closing:
            return
        changed = True
        while changed:
            changed = False
            for bid in self._order:
                handle = self._by_branch_id.get(bid)
                if handle is None or handle.snapshot.state != "queued":
                    continue
                if handle.stopping or handle.snapshot.pending_settlement:
                    continue
                # 检查依赖失败/阻塞
                failed_dep: tuple[str, str] | None = None
                all_ready = True
                for dep_id in handle.snapshot.depends_on:
                    dep = self._by_branch_id.get(dep_id)
                    if dep is None:
                        failed_dep = (dep_id, "missing")
                        break
                    dstate = dep.snapshot.state
                    if dep.snapshot.pending_settlement:
                        failed_dep = (dep_id, "pending_settlement")
                        break
                    if dstate in DEP_FAILED_STATES:
                        failed_dep = (dep_id, dstate)
                        break
                    if dstate not in DEP_READY_STATES:
                        all_ready = False
                if failed_dep is not None:
                    dep_id, dstate = failed_dep
                    self._transition_blocked(
                        handle, f"前置依赖分支 @{dep_id} 处于不可用状态（{dstate}）"
                    )
                    changed = True
                    continue
                if not all_ready:
                    continue
                if self.active_count >= self.max_active_branches:
                    continue
                if handle.spawn_spec is not None and self._write_conflict(handle.spawn_spec):
                    continue
                if self._check_budget():
                    self._transition_blocked(
                        handle,
                        f"全局 token 预算已用尽（{self.total_tokens_used()}/{self.token_budget}）",
                    )
                    changed = True
                    continue
                handle._slot_held = True
                handle.snapshot.state = "starting"
                handle.snapshot.phase = "starting"
                handle.snapshot.detail = ""
                handle.last_active_mono = time.monotonic()
                if handle.pending_resume_prompt is not None:
                    resume_prompt = handle.pending_resume_prompt
                    handle.pending_resume_prompt = None
                    self._launch_turn(
                        handle,
                        resume_prompt,
                        initial_messages=handle.context_messages,
                        is_first_turn=False,
                    )
                elif handle.reviewer_of is not None:
                    self._launch_turn(
                        handle,
                        handle.initial_prompt,
                        initial_messages=[],
                        is_first_turn=True,
                    )
                else:
                    prefix, first_prompt = self._prepare_context(
                        handle, prompt=handle.initial_prompt
                    )
                    handle.context_messages = prefix
                    self._launch_turn(
                        handle, first_prompt, initial_messages=prefix, is_first_turn=True
                    )
                changed = True

    def _launch_turn(
        self,
        handle: BranchHandle,
        prompt: str,
        *,
        initial_messages: list[dict[str, Any]],
        is_first_turn: bool = False,
    ) -> asyncio.Task[None]:
        if self._runner is None:
            self._release_slot(handle)
            handle.snapshot.state = "failed"
            handle.snapshot.phase = "failed"
            handle.snapshot.last_error = "未配置分支执行器 runner"
            handle.persist()
            self._notify()
            raise RuntimeError("BranchEngine 未配置 runner")

        runner = self._runner
        handle.snapshot.state = "starting"
        handle.snapshot.phase = "starting"
        handle.started_mono = time.monotonic()
        handle.last_active_mono = handle.started_mono

        async def _run() -> None:
            if (
                handle.stopping or self._closing or handle.snapshot.pending_settlement
                or handle.snapshot.state != "starting"
            ):
                self._release_slot(handle)
                handle.persist()
                self._notify()
                return
            handle.snapshot.state = "running"
            handle.snapshot.phase = "running"
            handle.snapshot.turns += 1
            self.begin_run(handle)
            self.emit_event(
                "branch/started",
                {
                    "branch_id": handle.snapshot.branch_id,
                    "child_id": handle.snapshot.child_id,
                    "turns": handle.snapshot.turns,
                    "run_id": handle.current_run_id,
                },
            )
            handle.last_active_mono = time.monotonic()
            handle.add_event("turn_started", f"第 {handle.snapshot.turns} 轮开始")
            handle.persist()
            if is_first_turn:
                self.graph.append(
                    "branch/started",
                    branch_id=handle.snapshot.branch_id,
                    turn=handle.snapshot.turns,
                )
            try:
                await self._notify_async()
                result = await runner(handle, prompt, initial_messages)
            except asyncio.CancelledError:
                self.mark_cancel(handle, "parent_cancelled", "parent")
                was_stopped = handle.snapshot.state in ("pruned", "closed", "paused")
                if not was_stopped:
                    handle.snapshot.state = "cancelled"
                    handle.snapshot.phase = "cancelled"
                    handle.snapshot.last_error = handle.snapshot.last_error or "执行被取消"
                handle.add_event(
                    handle.snapshot.state,
                    handle.snapshot.detail
                    if was_stopped
                    else (handle.snapshot.last_error or "已取消"),
                )
                self._release_slot(handle)
                handle.persist()
                if not was_stopped:
                    self.graph.append(
                        "branch/completed",
                        branch_id=handle.snapshot.branch_id,
                        status="cancelled",
                        role=handle.snapshot.role,
                        is_verifier=handle.reviewer_of is not None,
                        model=handle.snapshot.model,
                        turns=handle.snapshot.turns,
                        usage=dict(handle.snapshot.usage),
                        error=handle.snapshot.last_error,
                        run_id=handle.current_run_id or None,
                        cancel_reason=handle.cancel_reason or "unknown",
                    )
                    self._emit_telemetry(
                        "branch/completed",
                        {
                            "branch_id": handle.snapshot.branch_id,
                            "status": "cancelled",
                            "role": handle.snapshot.role,
                            "is_verifier": handle.reviewer_of is not None,
                            "model": handle.snapshot.model,
                            "turns": handle.snapshot.turns,
                            "usage": dict(handle.snapshot.usage),
                            "error": handle.snapshot.last_error,
                            "run_id": handle.current_run_id or None,
                            "cancel_reason": handle.cancel_reason or "unknown",
                        },
                    )
                self._schedule_queued_branches()
                await self._notify_async()
                raise
            except Exception as exc:
                result = BranchTurnResult(
                    status="failed",
                    answer="",
                    error=f"{type(exc).__name__}: {exc}",
                )

            if handle.stopping or handle.snapshot.state not in ACTIVE_STATES:
                handle.snapshot.usage = _merge_usage(handle.snapshot.usage, result.usage)
                self._release_slot(handle)
                handle.persist()
                self._schedule_queued_branches()
                await self._notify_async()
                return
            if handle.snapshot.pending_settlement and result.status == "completed":
                result = replace(
                    result, status="failed",
                    error="后台写者尚未结算，禁止通过或交付",
                )
            elif handle.cancel_reason and result.status == "completed":
                result = replace(result, status="cancelled", error="已请求取消，禁止完成回写")

            handle.snapshot.usage = _merge_usage(handle.snapshot.usage, result.usage)
            handle.snapshot.last_error = result.error
            if result.answer.strip():
                stripped_answer = result.answer.strip()
                handle.last_answer = stripped_answer
                handle.snapshot.result_preview = stripped_answer[:800]
                self.trace.answers.add((handle.snapshot.branch_id, handle.snapshot.turns))
            handle.last_active_mono = time.monotonic()

            # 1) verifier 分支完成：强制校验是否调用了 branch_review，绝不从自然语言推断通过
            if handle.reviewer_of is not None:
                await self._handle_verifier_turn_done(handle, result)
                return

            # 2) 开启了 verify=True 的普通分支完成：进入 awaiting_review 并自动拉起 verifier
            if result.status == "completed" and handle.snapshot.verify:
                await self._enter_awaiting_review(handle, result)
                return

            # 3) 常规完成 / idle / 失败态
            if result.status == "completed" and handle.snapshot.keep_alive:
                handle.snapshot.state = "idle"
                handle.snapshot.phase = "idle"
                handle.snapshot.detail = ""
                handle.add_event("idle", f"第 {handle.snapshot.turns} 轮完成，进入 idle 驻留")
                self._release_slot(handle)
                handle.persist()
                self._evict_idle_if_needed()
                self.graph.append(
                    "branch/completed",
                    branch_id=handle.snapshot.branch_id,
                    status="idle",
                    role=handle.snapshot.role,
                    is_verifier=handle.reviewer_of is not None,
                    model=handle.snapshot.model,
                    turns=handle.snapshot.turns,
                    usage=dict(handle.snapshot.usage),
                    run_id=handle.current_run_id or None,
                )
                self._emit_telemetry(
                    "branch/completed",
                    {
                        "branch_id": handle.snapshot.branch_id,
                        "status": "idle",
                        "role": handle.snapshot.role,
                        "is_verifier": handle.reviewer_of is not None,
                        "model": handle.snapshot.model,
                        "turns": handle.snapshot.turns,
                        "usage": dict(handle.snapshot.usage),
                        "run_id": handle.current_run_id or None,
                    },
                )
                self._schedule_queued_branches()
                await self._notify_async()
                return

            final_state: BranchState = result.status
            handle.snapshot.state = final_state
            handle.snapshot.phase = final_state
            handle.add_event(
                final_state,
                handle.snapshot.result_preview[:160]
                if final_state == "completed"
                else (result.error or final_state),
            )
            self._release_slot(handle)
            handle.persist()
            self.graph.append(
                "branch/completed",
                branch_id=handle.snapshot.branch_id,
                status=final_state,
                role=handle.snapshot.role,
                is_verifier=handle.reviewer_of is not None,
                model=handle.snapshot.model,
                turns=handle.snapshot.turns,
                usage=dict(handle.snapshot.usage),
                error=result.error,
                run_id=handle.current_run_id or None,
            )
            self._emit_telemetry(
                "branch/completed",
                {
                    "branch_id": handle.snapshot.branch_id,
                    "child_id": handle.snapshot.child_id,
                    "status": final_state,
                    "role": handle.snapshot.role,
                    "is_verifier": handle.reviewer_of is not None,
                    "model": handle.snapshot.model,
                    "turns": handle.snapshot.turns,
                    "usage": dict(handle.snapshot.usage),
                    "error": result.error,
                    "run_id": handle.current_run_id or None,
                    "partial_result_preserved": bool(result.partial_result_preserved),
                    "worktree_id": handle.worktree_id,
                    "worktree_state": handle.snapshot.worktree_state,
                },
            )
            self._schedule_queued_branches()
            await self._notify_async()

        task = asyncio.create_task(_run(), name=f"branch:{handle.snapshot.branch_id}")
        handle.current_task = task
        return task

    # ---- verify=True 自动验收闭环（§4.4） -----------------------------------------

    async def _collect_review_facts(self, handle: BranchHandle) -> dict[str, Any]:
        """在线程中采集确定性验收事实（worktree 状态 + 跨文件约束）。"""
        if not handle.worktree_id or self._worktree_store is None:
            return {
                "worktree_id": handle.worktree_id,
                "state": None,
                "branch": None,
                "changed_files": [],
                "out_of_scope_files": [],
                "dirty_overlaps": [],
                "sibling_overlaps": {},
                "applicable": None,
                "conflicts": [],
                "lines_added": 0,
                "lines_deleted": 0,
                "diff_lines_total": 0,
                "diff_stat": "",
                "base_commit": None,
                "head_commit": None,
                "behind_main_commits": None,
                "write_scopes": list(handle.snapshot.write_scopes),
                "design_number_conflicts": [],
                "decision_number_conflicts": [],
                "debt_whitelist_added": [],
                "shared_layer_hits": [],
                "module_map_errors": [],
                "version_conflict": None,
                "errors": [],
            }
        root = self._root
        with contextlib.suppress(Exception):
            root = self._worktree_store.repo_root
        if root is None:
            root = Path.cwd()
        return await asyncio.to_thread(
            collect_review_facts,
            root=root,
            worktree_store=self._worktree_store,
            worktree_id=handle.worktree_id,
            write_scopes=handle.snapshot.write_scopes,
        )

    async def _collect_worktree_facts(self, handle: BranchHandle) -> str:
        wt_id = handle.worktree_id
        if wt_id and self._worktree_store is not None:
            try:
                if handle.writer_generation is None:
                    # Non-Agent custom runners retain their existing direct finish.
                    rec = await asyncio.shield(asyncio.to_thread(
                        self._worktree_store.finish,
                        wt_id, f"branch {handle.snapshot.branch_id}: {handle.snapshot.description}",
                    ))
                else:
                    # The real worker already finished under its durable run lease.
                    # Do not run a second Git mutation outside that ownership.
                    rec = await asyncio.to_thread(
                        self._worktree_store.settled_writer_record,
                        wt_id, handle.writer_generation,
                    )
                handle.snapshot.worktree_state = rec.state
            except asyncio.CancelledError:
                await self.persist_pending_settlement(handle, handle.current_run_id)
                raise
            except Exception as exc:
                await self.persist_pending_settlement(handle, handle.current_run_id)
                handle.review_facts = {
                    "errors": [f"worktree finish 失败：{exc}"],
                    "diff_lines_total": 0,
                }
                return f"worktree_id={wt_id}（采集状态失败：{exc}）"
        facts = await self._collect_review_facts(handle)
        handle.review_facts = facts
        if not wt_id:
            return ""
        return format_review_facts(facts)

    async def _enter_awaiting_review(self, handle: BranchHandle, result: BranchTurnResult) -> None:
        wt_facts = await self._collect_worktree_facts(handle)
        if handle.snapshot.pending_settlement and handle.snapshot.state in ACTIVE_STATES:
            self._transition_blocked(handle, "工作树 finish 未可靠结算，禁止启动验收")
            self._schedule_queued_branches()
            await self._notify_async()
            return
        if handle.snapshot.state not in ACTIVE_STATES or handle.stopping:
            # 采集 worktree 状态期间分支可能已被 stop/prune：严禁再拉起孤儿 verifier
            self._release_slot(handle)
            handle.persist()
            self._schedule_queued_branches()
            await self._notify_async()
            return
        handle.snapshot.state = "awaiting_review"
        handle.snapshot.phase = "awaiting_review"
        handle.snapshot.detail = "等待 verifier 验收"
        handle.add_event("awaiting_review", "已提交，释放执行槽位并等待 verifier 复核")
        # 释放目标分支槽位，确保 max_active_branches=1 时 verifier 也可立即启动不死锁
        self._release_slot(handle)
        handle.persist()
        self.graph.append("branch/awaiting_review", branch_id=handle.snapshot.branch_id)
        await self._notify_async()

        if handle.snapshot.state != "awaiting_review" or handle.stopping:
            return
        if self._check_budget():
            used = self.total_tokens_used()
            self._transition_blocked(
                handle,
                f"验收启动前全局 token 预算已用尽（{used}/{self.token_budget}）",
            )
            self._schedule_queued_branches()
            await self._notify_async()
            return

        round_num = handle.snapshot.review_rounds + 1
        base_name = f"verify-{handle.snapshot.branch_id}-r{round_num}"
        v_id = base_name
        suffix = 2
        while v_id in self._by_branch_id:
            v_id = f"{base_name}-{suffix}"
            suffix += 1

        prompt_parts = [
            f"请验收分支 `{handle.snapshot.branch_id}`（第 {round_num} 轮复核）。",
            f"任务描述：{handle.snapshot.description}",
        ]
        if handle.acceptance.strip():
            prompt_parts.append(f"验收标准：\n{handle.acceptance.strip()}")
        if handle.acceptance_items:
            item_lines: list[str] = []
            for item in handle.acceptance_items:
                extra = f"｜预期证据：{item.evidence}" if item.evidence else ""
                item_lines.append(f"- [{item.id}]（{item.kind}）{item.statement}{extra}")
            prompt_parts.append("结构化验收条目（必须逐条举证）：\n" + "\n".join(item_lines))
        prompt_parts.append(f"目标分支产出摘要：\n{result.answer.strip() or '（无文本）'}")
        if wt_facts:
            prompt_parts.append(f"worktree 核查事实：\n{wt_facts}")
        if self.require_verifier_checks:
            prompt_parts.append(
                "请以「向上守意图、向下守熵增」的方式验收：逐条核对验收标准与非目标，并审视 diff 与"
                "worktree 事实中是否存在越界、平行实现、防御性堆砌或架构违规。"
                "当前启用了严格独立验证策略（require_verifier_checks=true）："
                "在提交 approve=true 之前，你必须先在未修改工作区的前提下独立执行"
                "至少一条真实目标测试命令（例如 `ctest --test-dir <build_dir> "
                "--output-on-failure --no-tests=error` "
                "或 `pytest ...`；禁止用 `--help`/`-N`/`--show-only`/`--collect-only`/"
                "`cmake --build` 或复合 shell 替代），"
                "取得通过回执后再提交 `branch_review(..., approve=true, reran_checks=true)`。"
                "严禁编写新测试脚本或修改源码。"
            )
        else:
            prompt_parts.append(
                "请以「向上守意图、向下守熵增」的方式验收：逐条核对验收标准与非目标，并审视 diff 与"
                "worktree 事实中是否存在越界、平行实现、防御性堆砌或架构违规。"
                "不要重复执行目标分支摘要中已报告过的全量测试/检查（pytest/ruff/pyright），"
                "只核对验收标准、diff 与确定性事实；也不要编写新测试脚本或修改源码，"
                "仅当 diff 无法判定某个具体疑点时，才做定向只读复现。"
            )
        prompt_parts.append(
            f'完成后必须调用 `branch_review(branch_id="{handle.snapshot.branch_id}", '
            'approve=true/false, feedback="...", reason_class=..., reran_checks=...)`。'
            "approve=false 时必须给出具体 feedback 与 reason_class"
            "（intent_mismatch / missing_item / scope_creep / integration_conflict / "
            "over_engineering / test_gap），并如实填写 reran_checks 表示是否重跑了已报告的检查。"
            "严禁仅用自然语言表示通过。"
        )
        if handle.acceptance_items:
            prompt_parts.append(
                "该分支定义了结构化验收条目：必须在 branch_review(..., items=[{id, verdict, "
                "evidence}, ...]) 中逐条提交结论，覆盖全部条目 id，不允许未知或遗漏 id；"
                "approve=true 时所有条目必须 verdict=pass；non_goal 条目同样需要举证。"
            )
        v_prompt = "\n\n".join(prompt_parts)

        v_spec = BranchSpec(
            name=v_id,
            description=f"验收 {handle.snapshot.branch_id} (r{round_num})",
            prompt=v_prompt,
            role="verifier",
            context="clean",
            wait=False,
            keep_alive=False,
            verify=False,
            parent_branch_id=handle.snapshot.parent_branch_id,
            depth=handle.snapshot.depth,
        )
        can_start_now = self.active_count < self.max_active_branches
        verifier = self._register_handle(
            branch_id=v_id,
            spec=v_spec,
            context_mode="clean",
            initial_state="starting" if can_start_now else "queued",
            slot_held=can_start_now,
            reviewer_of=handle.snapshot.branch_id,
        )
        handle.verifier_branch_id = v_id
        handle.persist()
        if can_start_now:
            self._launch_turn(verifier, v_prompt, initial_messages=[], is_first_turn=True)
        else:
            verifier.add_event("queued", "等待空闲执行槽位以启动 verifier")
            verifier.persist()
        await self._notify_async()

    def submit_run_review(
        self, branch_id: str, *, reviewer: str, run_id: str | None,
        approve: bool, feedback: str = "", reason_class: ReviewReasonClass | None = None,
        reran_checks: bool | None = None, items: Sequence[ReviewItemVerdict] | None = None,
        check_receipts: Sequence[dict[str, Any]] | None = None,
        review_workspace_revision: str | None = None,
    ) -> dict[str, Any]:
        target = self.resolve(branch_id)
        verifier = self._by_branch_id.get(reviewer)
        if (
            verifier is None or not self._can_accept_run_callback(verifier, run_id)
            or verifier.reviewer_of != target.snapshot.branch_id
            or target.verifier_branch_id != reviewer
            or target.snapshot.state != "awaiting_review"
            or target.stopping or target.snapshot.pending_settlement
        ):
            raise BranchControlError(
                SIGNAL_INVALID, "验收请求不属于目标当前有效 verifier run",
            )
        return self.submit_review(
            branch_id, reviewer=reviewer, approve=approve, feedback=feedback,
            reason_class=reason_class, reran_checks=reran_checks, items=items,
            check_receipts=check_receipts,
            review_workspace_revision=review_workspace_revision,
        )

    def submit_review(
        self,
        branch_id: str,
        *,
        approve: bool,
        feedback: str = "",
        reviewer: str = "verifier",
        reason_class: ReviewReasonClass | None = None,
        reran_checks: bool | None = None,
        items: Sequence[ReviewItemVerdict] | None = None,
        check_receipts: Sequence[dict[str, Any]] | None = None,
        review_workspace_revision: str | None = None,
    ) -> dict[str, Any]:
        """由 `branch_review` 工具调用：记录结构化验收结论，严禁自然语言推断。"""
        from xsgent.agent.branch.review_facts import validate_review_submission

        target = self.resolve(branch_id)
        target_items = tuple(target.acceptance_items or ())
        target_item_ids = [item.id for item in target_items]
        item_verdicts: tuple[ReviewItemVerdict, ...] = validate_review_submission(
            approve=approve,
            feedback=feedback,
            reason_class=reason_class,
            items=items,
            acceptance_items=target_items,
            require_review_items=self.require_review_items,
            valid_reason_classes=VALID_REVIEW_REASON_CLASSES,
        )
        failed_item_count = (
            sum(1 for item in item_verdicts if item.verdict != "pass") if item_verdicts else None
        )
        raw_diff_lines = (
            target.review_facts.get("diff_lines_total") if target.review_facts else None
        )
        diff_lines_total = (
            int(raw_diff_lines)
            if isinstance(raw_diff_lines, int) and not isinstance(raw_diff_lines, bool)
            else None
        )
        # 当前生产 verifier 在共享工作区运行；独立 worktree 的检验证据
        # 尚不能证明实际目标 checkout，保守不签发跨工作区回执。
        workspace_revision = review_workspace_revision if target.worktree_id is None else None
        normalized_receipts = [
            {
                "receipt_id": r["receipt_id"],
                "status": r["status"],
                "workspace_revision": workspace_revision,
                "source": "runtime_verification_report",
            }
            for r in (check_receipts or ())
            if workspace_revision
            and r.get("source") == "runtime_verification_report"
            and r.get("workspace_revision") == workspace_revision
            and r.get("status") in {"passed", "failed"}
            and isinstance(r.get("receipt_id"), str)
            and bool(r["receipt_id"].strip())
        ]
        if self.require_verifier_checks and approve:
            if reran_checks is not True:
                raise BranchControlError(
                    SIGNAL_INVALID,
                    "严格验证策略下 approve=true 必须先独立复跑目标测试并将 reran_checks=true",
                )
            if target.worktree_id is not None:
                raise BranchControlError(
                    SIGNAL_INVALID,
                    "严格验证策略下不允许对独立 worktree 签发跨工作区通过回执",
                )
            if not workspace_revision:
                raise BranchControlError(
                    SIGNAL_INVALID,
                    "严格验证策略下缺少可信的当前工作区版本（workspace_revision），无法签发通过",
                )
            failed_receipts = [r for r in normalized_receipts if r["status"] == "failed"]
            if len(normalized_receipts) != len(check_receipts or ()):
                raise BranchControlError(SIGNAL_INVALID, "严格验证策略下存在无效或过期回执")
            if failed_receipts:
                raise BranchControlError(
                    SIGNAL_INVALID,
                    "严格验证策略下当前工作区版本存在未解决的失败测试回执，禁止 approve=true",
                )
            passed_receipts = [r for r in normalized_receipts if r["status"] == "passed"]
            if not passed_receipts:
                raise BranchControlError(
                    SIGNAL_INVALID,
                    "严格验证策略下 approve=true 需要至少 1 条当前工作区版本的"
                    "有效通过测试回执（runtime_verification_report）",
                )
        reviewer_handle = self._by_branch_id.get(reviewer)
        if reviewer_handle is not None:
            reviewer_handle.review_submitted = True
            reviewer_handle.last_review_approved = bool(approve)
            reviewer_handle.last_review_reason_class = reason_class
            reviewer_handle.last_review_reran_checks = reran_checks
            reviewer_handle.last_review_revision = workspace_revision
            reviewer_handle.last_review_items = item_verdicts
            reviewer_handle.last_review_diff_lines = diff_lines_total
            reviewer_handle.last_review_feedback = feedback.strip()
            reviewer_handle.add_event(
                "review_submitted",
                f"{'通过' if approve else '退回'} @{target.snapshot.branch_id}: {feedback[:160]}",
            )
            reviewer_handle.persist()
        self._review_seq += 1
        payload = {
            "branch_id": target.snapshot.branch_id,
            "reviewer": reviewer,
            "approve": bool(approve),
            "feedback": feedback.strip(),
            "invalid": False,
            "reason_class": reason_class,
            "reran_checks": reran_checks,
            "items": [item.to_dict() for item in item_verdicts],
            "diff_lines_total": diff_lines_total,
            "failed_item_count": failed_item_count,
            "worktree_id": target.snapshot.worktree_id,
            "workspace_revision": workspace_revision,
            "check_receipts": normalized_receipts,
            "review_items_waived": bool(
                approve and target_items and not item_verdicts and not self.require_review_items
            ),
            "missing_item_ids": (
                list(target_item_ids) if (target_items and not item_verdicts) else []
            ),
        }
        self.graph.append("branch/reviewed", **payload)
        self._emit_telemetry("branch/reviewed", payload)
        self._notify()
        return {
            "branch_id": target.snapshot.branch_id,
            "approve": bool(approve),
            "feedback": feedback.strip(),
            "reviewer": reviewer,
            "reason_class": reason_class,
            "reran_checks": reran_checks,
            "items": [item.to_dict() for item in item_verdicts],
            "diff_lines_total": diff_lines_total,
            "failed_item_count": failed_item_count,
        }

    def _record_verifier_end(self, verifier: BranchHandle, *, reason: str = "") -> None:
        snap = verifier.snapshot
        payload: dict[str, Any] = {
            "branch_id": snap.branch_id,
            "status": snap.state,
            "role": snap.role,
            "is_verifier": True,
            "model": snap.model,
            "turns": snap.turns,
            "usage": dict(snap.usage),
            "run_id": verifier.current_run_id or None,
        }
        if reason:
            payload["reason"] = reason
        self.graph.append("branch/completed", **payload)
        self.emit_event("branch/completed", payload)

    async def _handle_verifier_turn_done(
        self, verifier: BranchHandle, result: BranchTurnResult
    ) -> None:
        target_id = verifier.reviewer_of
        assert target_id is not None
        target = self._by_branch_id.get(target_id)

        # 目标已非 awaiting_review（例如被 stop/prune/close）：立即释放 verifier 槽位退出，严禁复活
        if (
            target is None or target.snapshot.state != "awaiting_review"
            or target.verifier_branch_id != verifier.snapshot.branch_id
            or target.stopping or target.snapshot.pending_settlement
        ):
            if verifier.snapshot.state in TERMINAL_STATES:
                return
            v_final_orphan: BranchState = (
                "completed" if result.status == "completed" else result.status
            )
            verifier.snapshot.state = v_final_orphan
            verifier.snapshot.phase = v_final_orphan
            self._release_slot(verifier)
            verifier.persist()
            self._record_verifier_end(verifier, reason="target_not_awaiting_review")
            self._schedule_queued_branches()
            await self._notify_async()
            return

        if verifier.snapshot.pending_settlement:
            verifier.snapshot.state = "failed"
            verifier.snapshot.phase = "failed"
            self._release_slot(verifier)
            verifier.persist()
            self._record_verifier_end(verifier, reason="pending_settlement")
            target.verifier_branch_id = None
            self._transition_blocked(target, "验收分支存在待结算写者，禁止自动放行或续修")
            self._schedule_queued_branches()
            await self._notify_async()
            return

        review_invalid = False
        # 未调 branch_review：先追问重试一次，仍未调则强制安全退回并记录 branch/review_invalid
        if not verifier.review_submitted and result.status == "completed":
            if verifier.review_retry_count == 0:
                verifier.review_retry_count += 1
                self.graph.append(
                    "branch/review_missing",
                    branch_id=target_id,
                    reviewer=verifier.snapshot.branch_id,
                )
                self.graph.append(
                    "branch/review_retry",
                    branch_id=target_id,
                    reviewer=verifier.snapshot.branch_id,
                )
                verifier.add_event("review_retry", "未调用 branch_review，自动追问重试 1 次")
                verifier.persist()
                retry_prompt = (
                    f"你尚未调用 `branch_review` 提交 `{target_id}` 的结构化验收结论。"
                    "系统严禁从自然语言回答推断通过。\n"
                    f'请立即调用 `branch_review(branch_id="{target_id}", approve=true/false, '
                    'feedback="...", reason_class=..., reran_checks=...)` 给出明确结论。'
                )
                self._launch_turn(verifier, retry_prompt, initial_messages=[], is_first_turn=False)
                return

            # 第二次仍未调用：强制安全退回
            self._review_seq += 1
            reject_feedback = (
                "验收分支未调用 branch_review 提交有效结构化结论，系统安全拒绝自动放行。"
            )
            if result.answer.strip():
                reject_feedback += f"\n最后输出摘要：{result.answer.strip()[-600:]}"
            invalid_payload = {
                "branch_id": target_id,
                "reviewer": verifier.snapshot.branch_id,
                "approve": False,
                "feedback": reject_feedback,
                "invalid": True,
                "reason_class": None,
                "reran_checks": None,
                "items": [],
                "diff_lines_total": None,
                "failed_item_count": None,
            }
            self.graph.append("branch/review_invalid", **invalid_payload)
            self.graph.append("branch/reviewed", **invalid_payload)
            self._emit_telemetry("branch/review_invalid", invalid_payload)
            review_invalid = True
            verifier.review_submitted = True
            verifier.last_review_approved = False
            verifier.last_review_reason_class = None
            verifier.last_review_reran_checks = None
            verifier.last_review_items = ()
            verifier.last_review_diff_lines = None
            verifier.last_review_feedback = reject_feedback

        elif result.status != "completed":
            # 即使先前提交了通过，verifier 异常/超时也不能作为有效验收。
            self._review_seq += 1
            reject_feedback = (
                f"验收分支异常结束（{result.status}: {result.error or ''}），安全拒绝自动放行。"
            )
            invalid_payload = {
                "branch_id": target_id,
                "reviewer": verifier.snapshot.branch_id,
                "approve": False,
                "feedback": reject_feedback,
                "invalid": True,
                "reason_class": None,
                "reran_checks": None,
                "items": [],
                "diff_lines_total": None,
                "failed_item_count": None,
            }
            self.graph.append("branch/review_invalid", **invalid_payload)
            self.graph.append("branch/reviewed", **invalid_payload)
            self._emit_telemetry("branch/review_invalid", invalid_payload)
            review_invalid = True
            verifier.last_review_approved = False
            verifier.last_review_reason_class = None
            verifier.last_review_reran_checks = None
            verifier.last_review_items = ()
            verifier.last_review_diff_lines = None
            verifier.last_review_feedback = reject_feedback

        if self.require_verifier_checks and verifier.last_review_approved:
            from xsgent.agent.branch.review_facts import verification_revision

            # The model may keep operating after submitting a verdict. Recheck the
            # exact revision at settlement, not just at the tool-call boundary.
            current_revision = (
                await asyncio.to_thread(verification_revision, self._root)
                if self._root is not None else None
            )
            if not current_revision or current_revision != verifier.last_review_revision:
                review_invalid = True
                verifier.last_review_approved = False
                verifier.last_review_reason_class = None
                verifier.last_review_feedback = (
                    "严格验收结算时工作区版本已变更或不可观测，必须重新验证。"
                )
                invalid_payload = {
                    "branch_id": target_id, "reviewer": verifier.snapshot.branch_id,
                    "approve": False, "invalid": True,
                    "reason_class": None, "reran_checks": verifier.last_review_reran_checks,
                    "feedback": verifier.last_review_feedback, "items": [],
                }
                self.graph.append("branch/review_invalid", **invalid_payload)
                self.graph.append("branch/reviewed", **invalid_payload)
                self._emit_telemetry("branch/review_invalid", invalid_payload)

        # 结束 verifier 并释放槽位
        v_final: BranchState = "completed" if result.status == "completed" else result.status
        verifier.snapshot.state = v_final
        verifier.snapshot.phase = v_final
        self._release_slot(verifier)
        verifier.persist()
        self._record_verifier_end(verifier)

        if (
            target is None or target.snapshot.state != "awaiting_review"
            or target.verifier_branch_id != verifier.snapshot.branch_id
            or target.stopping or target.snapshot.pending_settlement
        ):
            self._schedule_queued_branches()
            await self._notify_async()
            return

        target.verifier_branch_id = None
        approved = bool(verifier.last_review_approved)
        reason_class = verifier.last_review_reason_class
        record_feedback = verifier.last_review_feedback.strip()
        feedback = record_feedback or "请根据验收意见修正。"
        target.snapshot.last_review_approved = approved
        target.snapshot.last_review_reason_class = reason_class
        target.snapshot.last_review_summary = (
            f"[{'PASS' if approved else (reason_class or 'REJECT')}] {record_feedback[:320]}"
        )
        target.snapshot.review_history.append(
            ReviewRoundRecord(
                round_num=target.snapshot.review_rounds + 1,
                reviewer=verifier.snapshot.branch_id,
                approve=approved,
                reason_class=reason_class,
                feedback=record_feedback,
                items=verifier.last_review_items,
                diff_lines_total=verifier.last_review_diff_lines,
                failed_item_count=(
                    sum(1 for item in verifier.last_review_items if item.verdict != "pass")
                    if verifier.last_review_items
                    else None
                ),
                reran_checks=verifier.last_review_reran_checks,
                invalid=review_invalid,
            ).to_dict()
        )
        target.persist()
        convergence: dict[str, Any] = {}
        if not approved:
            convergence = evaluate_review_convergence(target.snapshot.review_history)
            if convergence.get("trigger"):
                conv_payload = {
                    "branch_id": target.snapshot.branch_id,
                    "round_num": target.snapshot.review_rounds + 1,
                    "trigger": convergence.get("trigger"),
                    "reason_class": convergence.get("reason_class"),
                    "prev_diff_lines": convergence.get("prev_diff_lines"),
                    "curr_diff_lines": convergence.get("curr_diff_lines"),
                    "suggest_clean_restart": bool(convergence.get("suggest_clean_restart")),
                }
                self.graph.append("branch/review_convergence", **conv_payload)
                self._emit_telemetry("branch/review_convergence", conv_payload)
                if convergence.get("trigger") in ("same_reason_repeat", "both"):
                    candidate = guard_candidate_from_review(
                        task_id=target.snapshot.branch_id,
                        reason_class=reason_class,
                        feedback=record_feedback,
                        evidence_refs=(verifier.snapshot.branch_id,),
                        recurrence="repeated",
                        round_num=target.snapshot.review_rounds + 2,
                    )
                    self._emit_telemetry("harness/guard_candidate", candidate.to_dict())
        if approved:
            target.snapshot.state = "idle" if target.snapshot.keep_alive else "completed"
            target.snapshot.phase = target.snapshot.state
            target.snapshot.detail = "验收通过"
            target.add_event("review_approved", f"@{verifier.snapshot.branch_id} 验收通过")
            target.persist()
            if target.snapshot.state == "idle":
                self._evict_idle_if_needed()
            self.graph.append(
                "branch/completed",
                branch_id=target.snapshot.branch_id,
                status=target.snapshot.state,
                role=target.snapshot.role,
                is_verifier=target.reviewer_of is not None,
                model=target.snapshot.model,
                turns=target.snapshot.turns,
                usage=dict(target.snapshot.usage),
                run_id=target.current_run_id or None,
            )
            self._emit_telemetry(
                "branch/completed",
                {
                    "branch_id": target.snapshot.branch_id,
                    "status": target.snapshot.state,
                    "role": target.snapshot.role,
                    "is_verifier": target.reviewer_of is not None,
                    "model": target.snapshot.model,
                    "turns": target.snapshot.turns,
                    "usage": dict(target.snapshot.usage),
                    "run_id": target.current_run_id or None,
                },
            )
            self._schedule_queued_branches()
            await self._notify_async()
            return

        # 验收未通过：递增轮次；超上限则停止循环并升级给 Trunk
        target.snapshot.review_rounds += 1
        target.add_event(
            "review_rejected",
            f"@{verifier.snapshot.branch_id} 退回"
            f"（第 {target.snapshot.review_rounds} 轮）：{feedback[:160]}",
        )
        if target.snapshot.review_rounds >= self.max_review_rounds:
            reason = (
                f"连续 {target.snapshot.review_rounds} 轮验收未通过"
                f"（上限 max_review_rounds={self.max_review_rounds}），请 Trunk 介入。\n"
                f"最新退回意见：{feedback}"
            )
            self.graph.append(
                "branch/review_limit_exceeded",
                branch_id=target.snapshot.branch_id,
                review_rounds=target.snapshot.review_rounds,
            )
            self._transition_blocked(target, reason)
            self._schedule_queued_branches()
            await self._notify_async()
            return

        if self._check_budget():
            used = self.total_tokens_used()
            self._transition_blocked(
                target,
                f"退回续修前全局 token 预算已用尽（{used}/{self.token_budget}）",
            )
            self._schedule_queued_branches()
            await self._notify_async()
            return

        # 原子交接槽位给 target（在 await 之前完成，避免 active_count 超上限竞态）
        slot_reserved = False
        if self.active_count < self.max_active_branches:
            target._slot_held = True
            target.snapshot.state = "starting"
            target.snapshot.phase = "starting"
            slot_reserved = True

        try:
            # 复用同一 worktree_id 与同一上下文（target.session_obj）续修
            if target.worktree_id and self._worktree_store is not None:
                with contextlib.suppress(Exception):
                    rec = await asyncio.to_thread(self._worktree_store.reopen, target.worktree_id)
                    target.snapshot.worktree_state = rec.state
            # reopen await 期间若 target 被 stop/prune，绝不复活
            if (
                target.snapshot.state not in ("starting", "awaiting_review")
                or target.stopping or target.snapshot.pending_settlement
            ):
                if slot_reserved:
                    self._release_slot(target)
                self._schedule_queued_branches()
                await self._notify_async()
                return

            env = InboxEnvelope(
                id=self._next_env_id(),
                kind="branch_review",
                sender=verifier.snapshot.branch_id,
                text=feedback,
                urgency="soft",
                wake=True,
            )
            target.snapshot.signals_received += 1
            target.add_event(
                "injected",
                f"注入验收退回意见（来自 @{verifier.snapshot.branch_id}）",
                {"kind": "branch_review", "sender": verifier.snapshot.branch_id},
            )
            self.record_envelope_injected(target.snapshot.branch_id, env, target.snapshot.step)
            extra_msgs: list[str] = []
            for queued_env in target.drain_inbox():
                target.snapshot.signals_received += 1
                self.record_envelope_injected(
                    target.snapshot.branch_id, queued_env, target.snapshot.step
                )
                extra_msgs.append(queued_env.format_for_prompt())
            queued_prefix = ("\n\n".join(extra_msgs) + "\n\n") if extra_msgs else ""
            convergence_hint = format_convergence_hint(convergence) if convergence else ""
            resume_prompt = (
                f"{queued_prefix}{env.format_for_prompt()}\n\n"
                "请基于原上下文与原 worktree 继续修复并验证。"
                + (f"\n\n{convergence_hint}" if convergence_hint else "")
            )
            if not slot_reserved:
                target.pending_resume_prompt = resume_prompt
                target.snapshot.state = "queued"
                target.snapshot.phase = "queued"
                target.add_event("queued", "退回续修等待空闲执行槽位")
                target.persist()
                self._schedule_queued_branches()
                await self._notify_async()
                return
            self._launch_turn(
                target,
                resume_prompt,
                initial_messages=target.context_messages,
                is_first_turn=False,
            )
            await self._notify_async()
        except Exception:
            if slot_reserved:
                self._release_slot(target)
            self._schedule_queued_branches()
            raise

    # ---- 控制面：list / logs / send / wait / stop / mark_stale --------------------

    def list(
        self, *, state: str | None = None, caller_branch_id: str = "trunk"
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for bid in reversed(self._order):
            h = self._by_branch_id.get(bid)
            if h is None:
                continue
            if caller_branch_id != "trunk" and not self._is_descendant_of(h, caller_branch_id):
                continue
            if state and h.snapshot.state != state:
                continue
            rows.append(h.compact_row())
        return rows

    def status(self, ref: str, *, caller_branch_id: str = "trunk") -> dict[str, Any]:
        h = self.resolve(ref, caller_branch_id=caller_branch_id)
        return {
            **h.compact_row(),
            "parent_session_id": h.snapshot.parent_session_id,
            "description": h.snapshot.description,
            "hypothesis": h.snapshot.hypothesis,
            "recent_actions": list(h.snapshot.recent_actions),
            "write_scopes": list(h.snapshot.write_scopes),
            "model": h.snapshot.model,
            "reasoning_effort": h.snapshot.reasoning_effort,
            "started_at": h.snapshot.started_at,
            "updated_at": h.snapshot.updated_at,
            "event_count": len(h.events),
        }

    def logs(
        self,
        ref: str,
        *,
        since: int = 0,
        tail: int = 15,
        caller_branch_id: str = "trunk",
    ) -> dict[str, Any]:
        h = self.resolve(ref, caller_branch_id=caller_branch_id)
        items = [e for e in h.events if e.seq > since]
        if tail > 0 and len(items) > tail:
            items = items[-tail:]
        next_since = h.events[-1].seq if h.events else since
        return {
            "branch_id": h.snapshot.branch_id,
            "child_id": h.snapshot.child_id,
            "state": h.snapshot.state,
            "events": [e.to_dict() for e in items],
            "next_since": next_since,
        }

    def deliver_envelope(
        self,
        ref: str,
        env: InboxEnvelope,
        *,
        caller_branch_id: str = "trunk",
    ) -> dict[str, Any]:
        """向目标分支投递统一信封（供 branch_send 与 Phase 2 SignalRouter 共用）。"""
        if self._closing or self._closed:
            raise BranchControlError(BRANCH_NOT_RESUMABLE, "引擎正在关闭，请恢复后重试投递")
        h = self.resolve(ref, caller_branch_id=caller_branch_id)
        if h.snapshot.state in TERMINAL_STATES:
            wt_hint = (
                f"（可复用其 worktree_id={h.snapshot.worktree_id}）"
                if h.snapshot.worktree_id
                else ""
            )
            raise BranchControlError(
                BRANCH_NOT_RESUMABLE,
                f"分支 {h.snapshot.branch_id} 已处于终态 {h.snapshot.state}，不能继续发送{wt_hint}",
                next_action="新建分支继续任务" + wt_hint,
                data={
                    "branch_id": h.snapshot.branch_id,
                    "state": h.snapshot.state,
                    "worktree_id": h.snapshot.worktree_id,
                },
            )

        if env.wake and (
            h.stopping or h.snapshot.pending_settlement or self._closing
            or (
                h.snapshot.state in ("idle", "paused")
                and h.current_task is not None and not h.current_task.done()
            )
        ):
            raise BranchControlError(
                BRANCH_NOT_RESUMABLE, "分支仍在停止、关闭或结算中，禁止唤醒",
                next_action="等待当前执行结算；pending_settlement 需人工核对写者",
            )
        woken = False
        if h.snapshot.state in ("idle", "paused") and env.wake:
            if h.reviewer_of is not None:
                target = self._by_branch_id.get(h.reviewer_of)
                if (target is None or target.snapshot.state != "awaiting_review"
                        or target.verifier_branch_id != h.snapshot.branch_id or target.stopping):
                    raise BranchControlError(BRANCH_NOT_RESUMABLE, "验收目标已失效，禁止唤醒")
            if h.spawn_spec is not None and self._write_conflict(h.spawn_spec):
                raise BranchControlError(
                    BRANCH_NOT_RESUMABLE, "另一分支仍持有写入范围，禁止唤醒",
                    next_action="等待相关分支完成结算",
                )
            self._require_budget()
            if self.active_count >= self.max_active_branches:
                raise BranchControlError(
                    BRANCH_LIMIT_REACHED,
                    f"活跃分支槽位已满（{self.active_count}/{self.max_active_branches}），无法唤醒",
                    next_action='先调用 branch_wait(until="any") 释放槽位',
                )
            drained = h.drain_inbox()
            all_envs = [*drained, env]
            queued_msgs: list[str] = []
            for item in all_envs:
                h.snapshot.signals_received += 1
                self.record_envelope_injected(h.snapshot.branch_id, item, h.snapshot.step)
                queued_msgs.append(item.format_for_prompt())
            turn_prompt = "\n\n".join(queued_msgs)
            h.snapshot.auto_resume = False
            h.add_event("send_wake", f"唤醒并投递（{env.kind}）：{env.text[:160]}")
            h._slot_held = True
            self._launch_turn(
                h, turn_prompt, initial_messages=h.context_messages, is_first_turn=False
            )
            woken = True
        else:
            h.inbox.append(env)
            if env.urgency == "hard" and h.snapshot.state in ACTIVE_STATES:
                h.hard_steer_event.set()
            h.add_event(
                "send_queued",
                f"写入 inbox（urgency={env.urgency}, wake={env.wake}）：{env.text[:160]}",
            )
            h.persist()
            self._notify()

        return {
            "branch_id": h.snapshot.branch_id,
            "child_id": h.snapshot.child_id,
            "state": h.snapshot.state,
            "queued": not woken,
            "woken": woken,
            "urgency": env.urgency,
            "pending_inbox": len(h.inbox),
        }

    def send(
        self,
        ref: str,
        text: str,
        *,
        sender: str = "trunk",
        urgency: Urgency = "soft",
        wake: bool = True,
        caller_branch_id: str = "trunk",
    ) -> dict[str, Any]:
        """`branch_send` 实现：支持 soft 步间吸收、hard 打断重算与 idle 投递/唤醒分离。"""
        body = text.strip()
        if not body:
            raise BranchControlError(
                SIGNAL_INVALID,
                "发送内容不能为空",
                next_action="传入非空 text",
            )
        env = InboxEnvelope(
            id=self._next_env_id(),
            kind="branch_steer",
            sender=sender,
            text=body,
            urgency=urgency,
            wake=wake,
        )
        return self.deliver_envelope(ref, env, caller_branch_id=caller_branch_id)

    async def wait(
        self,
        branch_ids: Sequence[str] | None = None,
        *,
        until: WaitUntil = "done",
        timeout_seconds: float = 300.0,
        caller_branch_id: str = "trunk",
        interruptible: bool = False,
    ) -> dict[str, Any]:
        """显式主干等待可提前唤醒；内部 spawn 等待仍须达到原条件。"""
        if branch_ids:
            targets = [self.resolve(r, caller_branch_id=caller_branch_id) for r in branch_ids]
        else:
            targets = [
                h
                for h in self._handles.values()
                if h.snapshot.state not in TERMINAL_STATES
                and (caller_branch_id == "trunk" or self._is_descendant_of(h, caller_branch_id))
            ]

        start_sig_seq = self.ledger.latest_signal_seq
        start_rev_seq = self._review_seq

        def _is_steady(h: BranchHandle) -> bool:
            return h.snapshot.state in STEADY_STATES and not h.stopping

        def _interrupt_reason() -> str | None:
            if interruptible and caller_branch_id == "trunk":
                if self._user_input_pending:
                    return "user"
                if self.trunk_hard_steer_event.is_set():
                    return "urgent"
                if any(env.kind == "job_completed" for env in self.trunk_inbox):
                    return "job_completed"
            return None

        def _satisfied() -> bool:
            if _interrupt_reason():
                return True
            if until == "signal":
                if self.ledger.latest_signal_seq > start_sig_seq:
                    return True
                return bool(targets) and all(_is_steady(h) for h in targets)
            if until == "review":
                if self._review_seq > start_rev_seq:
                    return True
                return bool(targets) and all(_is_steady(h) for h in targets)
            if not targets:
                return True
            if until == "any":
                return any(_is_steady(h) for h in targets)
            return all(_is_steady(h) for h in targets)

        timed_out = False
        if not _satisfied():
            async with self._changed:
                try:
                    await asyncio.wait_for(
                        self._changed.wait_for(_satisfied),
                        timeout=max(0.0, timeout_seconds),
                    )
                except TimeoutError:
                    timed_out = True

        reached = [h.compact_row() for h in targets if _is_steady(h)]
        pending = [h.compact_row() for h in targets if not _is_steady(h)]
        new_signals = [s.to_dict() for s in self.ledger.signals_since(start_sig_seq)]
        reason = None if timed_out else _interrupt_reason()
        return {
            "reached": reached,
            "pending": pending,
            "new_signals": new_signals,
            "timed_out": timed_out,
            **({"interrupted_by": reason} if reason else {}),
        }

    async def stop(
        self,
        ref: str,
        *,
        reason: str = "",
        close: bool = False,
        pause: bool = False,
        target_state: BranchState | None = None,
        caller_branch_id: str = "trunk",
    ) -> dict[str, Any]:
        """`branch_stop` 实现：暂停/停止/关闭分支，绝不自动删除 worktree。"""
        h = self.resolve(ref, caller_branch_id=caller_branch_id)
        if h.stopping:
            raise BranchControlError(
                BRANCH_NOT_RESUMABLE, "该分支已有停止事务正在结算",
                next_action="等待停止完成后再操作",
            )
        h.snapshot.stopping = True
        h.persist()
        try:
            return await self._stop_handle(
                h, reason=reason, close=close, pause=pause, target_state=target_state
            )
        except asyncio.CancelledError:
            h.snapshot.pending_settlement = True
            h.snapshot.auto_resume = False
            raise
        finally:
            h.snapshot.stopping = False
            h.persist()
            self._schedule_queued_branches()
            self._notify()

    async def _stop_handle(
        self, h: BranchHandle, *, reason: str, close: bool,
        pause: bool, target_state: BranchState | None,
    ) -> dict[str, Any]:
        if pause:
            if h.snapshot.state in TERMINAL_STATES:
                raise BranchControlError(
                    BRANCH_NOT_RESUMABLE,
                    f"分支 {h.snapshot.branch_id} 已处于终态 {h.snapshot.state}，不能暂停",
                    next_action="新建分支继续任务",
                )
            h.snapshot.state = "paused"
            h.snapshot.phase = "paused"
            h.snapshot.auto_resume = False
            h.snapshot.detail = reason.strip() or "已暂停，等待 branch_send 继续"
            h.pending_resume_prompt = None
            if h.snapshot.last_error is None and reason.strip():
                h.snapshot.last_error = reason.strip()
            verifier_id = h.verifier_branch_id
            if verifier_id:
                v_handle = self._by_branch_id.get(verifier_id)
                if v_handle is not None and v_handle.snapshot.state not in TERMINAL_STATES:
                    v_handle.snapshot.state = "paused"
                    v_handle.snapshot.phase = "paused"
                    v_handle.snapshot.auto_resume = False
                    v_handle.snapshot.detail = f"目标分支 @{h.snapshot.branch_id} 已暂停"
                    self.mark_cancel(v_handle, "branch_stop", "branch_engine")
                    v_task = v_handle.current_task
                    if v_task is not None and not v_task.done():
                        v_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError, Exception):
                            await v_task
                    self._release_slot(v_handle)
                    v_handle.persist()
            task = h.current_task
            if task is not None and not task.done():
                self.mark_cancel(h, "branch_stop", "branch_engine")
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            self._release_slot(h)
            h.add_event("paused", h.snapshot.detail)
            h.persist()
            self.graph.append(
                "branch/stopped",
                branch_id=h.snapshot.branch_id,
                status="paused",
                reason=reason.strip(),
                run_id=h.current_run_id or None,
            )
            self._emit_telemetry(
                "branch/stopped",
                {
                    "branch_id": h.snapshot.branch_id,
                    "status": "paused",
                    "reason": reason.strip(),
                    "run_id": h.current_run_id or None,
                    "cancel_reason": "branch_stop",
                },
            )
            self._schedule_queued_branches()
            await self._notify_async()
            return {
                "branch_id": h.snapshot.branch_id,
                "child_id": h.snapshot.child_id,
                "state": h.snapshot.state,
                "worktree_id": h.snapshot.worktree_id,
                "worktree_state": h.snapshot.worktree_state,
            }
        if reason.strip():
            h.snapshot.last_error = reason.strip()
        desired_state: BranchState | None = "closed" if close else target_state
        # 先置目标态，防止在 await 取消期间迟到的 verifier 将分支复活
        if desired_state is not None:
            h.snapshot.state = desired_state
            h.snapshot.phase = desired_state
        elif h.snapshot.state in (ACTIVE_STATES | {"queued", "awaiting_review"}):
            h.snapshot.state = "cancelled"
            h.snapshot.phase = "cancelled"

        # 若存在关联的在途 verifier 分支，一并取消避免孤儿验收继续跑
        verifier_id, h.verifier_branch_id = h.verifier_branch_id, None
        if verifier_id:
            v_handle = self._by_branch_id.get(verifier_id)
            if v_handle is not None and v_handle.snapshot.state not in TERMINAL_STATES:
                v_handle.snapshot.state = "cancelled"
                v_handle.snapshot.phase = "cancelled"
                v_handle.snapshot.last_error = f"目标分支 @{h.snapshot.branch_id} 已停止"
                self.mark_cancel(v_handle, "branch_stop", "branch_engine")
                v_task = v_handle.current_task
                if v_task is not None and not v_task.done():
                    v_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await v_task
                self._release_slot(v_handle)
                v_handle.add_event("cancelled", v_handle.snapshot.last_error)
                v_handle.persist()
                self.graph.append(
                    "branch/stopped",
                    branch_id=v_handle.snapshot.branch_id,
                    status="cancelled",
                    reason=v_handle.snapshot.last_error,
                )

        task = h.current_task
        if task is not None and not task.done():
            self.mark_cancel(h, "branch_stop", "branch_engine")
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._release_slot(h)
        if close:
            h.snapshot.state = "closed"
            h.snapshot.phase = "closed"
            h.snapshot.keep_alive = False
            h.add_event("closed", reason.strip() or "已关闭分支（保留有改动的 worktree）")
            if h.on_close is not None:
                with contextlib.suppress(Exception):
                    await h.on_close()
        elif target_state is not None:
            h.snapshot.state = target_state
            h.snapshot.phase = target_state
            h.add_event(target_state, reason.strip() or f"状态变更为 {target_state}")
        elif h.snapshot.state == "cancelled":
            h.add_event("cancelled", reason.strip() or "已停止当前执行")
        h.persist()
        self.graph.append(
            "branch/stopped",
            branch_id=h.snapshot.branch_id,
            status=h.snapshot.state,
            reason=reason.strip(),
            run_id=h.current_run_id or None,
        )
        self._emit_telemetry(
            "branch/stopped",
            {
                "branch_id": h.snapshot.branch_id,
                "status": h.snapshot.state,
                "reason": reason.strip(),
                "run_id": h.current_run_id or None,
                "cancel_reason": "branch_stop",
            },
        )
        self._schedule_queued_branches()
        await self._notify_async()
        return {
            "branch_id": h.snapshot.branch_id,
            "child_id": h.snapshot.child_id,
            "state": h.snapshot.state,
            "worktree_id": h.snapshot.worktree_id,
            "worktree_state": h.snapshot.worktree_state,
        }

    async def mark_stale(
        self,
        ref: str,
        reason: str,
        *,
        signal_id: str | None = None,
        confidence: Confidence = "medium",
        from_falsified: bool = False,
    ) -> dict[str, Any]:
        """按 prune_policy 执行证伪软提醒或高置信度自动止损（供 Phase 2 SignalRouter 调用）。"""
        h = self.resolve(ref)
        if self.prune_policy == "disabled" or h.snapshot.state in TERMINAL_STATES:
            return {"branch_id": h.snapshot.branch_id, "action": "ignored"}

        if self.prune_policy == "auto_stop" and confidence == "high" and from_falsified:
            await self.stop(
                h.snapshot.branch_id,
                reason=f"高置信度证伪自动止损：{reason}",
                target_state="pruned",
            )
            self.graph.append(
                "branch/stale",
                branch_id=h.snapshot.branch_id,
                signal_id=signal_id,
                action="auto_stop",
                reason=reason,
            )
            self._emit_telemetry(
                "branch/stale",
                {
                    "branch_id": h.snapshot.branch_id,
                    "signal_id": signal_id,
                    "action": "auto_stop",
                    "reason": reason,
                },
            )
            self.enqueue_trunk_envelope(
                InboxEnvelope(
                    id=self._next_env_id(),
                    kind="branch_escalation",
                    sender="router",
                    text=(
                        f"分支 @{h.snapshot.branch_id} 因高置信度证伪已自动止损（pruned）：{reason}"
                    ),
                    urgency="soft",
                    signal_id=signal_id,
                    hop=1,
                )
            )
            return {"branch_id": h.snapshot.branch_id, "action": "auto_stop", "state": "pruned"}

        h.snapshot.stale = True
        h.snapshot.stale_reason = reason
        env = InboxEnvelope(
            id=self._next_env_id(),
            kind="branch_stale",
            sender="router",
            text=f"原因：{reason}\n建议：先核验该证伪证据，若成立则尽快收敛结案，避免继续深挖。",
            urgency="soft",
            signal_id=signal_id,
            hop=1,
        )
        h.inbox.append(env)
        h.add_event("stale", reason, {"signal_id": signal_id, "action": "mark_stale"})
        h.persist()
        self.graph.append(
            "branch/stale",
            branch_id=h.snapshot.branch_id,
            signal_id=signal_id,
            action="mark_stale",
            reason=reason,
        )
        self._emit_telemetry(
            "branch/stale",
            {
                "branch_id": h.snapshot.branch_id,
                "signal_id": signal_id,
                "action": "mark_stale",
                "reason": reason,
            },
        )
        self.enqueue_trunk_envelope(
            InboxEnvelope(
                id=self._next_env_id(),
                kind="branch_escalation",
                sender="router",
                text=f"分支 @{h.snapshot.branch_id} 已被标记为 stale：{reason}",
                urgency="soft",
                signal_id=signal_id,
                hop=1,
            )
        )
        self._notify()
        return {
            "branch_id": h.snapshot.branch_id,
            "action": "mark_stale",
            "state": h.snapshot.state,
        }

    # ---- Signal 与 FactLedger -----------------------------------------------------

    def emit_signal(
        self,
        source_branch: str,
        *,
        kind: SignalKind,
        summary: str,
        source: str,
        fact_key: str | None = None,
        confidence: Confidence = "medium",
        route: RouteMode = "auto",
        fork_context: bool = False,
        target_hint: Sequence[str] | None = None,
        hop: int = 0,
    ) -> dict[str, Any]:
        """`signal_emit` 实现：毫秒级同步记账落盘，非阻塞路由（Phase 2 接入 SignalRouter）。"""
        clean_summary = summary.strip()
        clean_source = source.strip()
        if not clean_summary or len(clean_summary) > MAX_SIGNAL_SUMMARY_CHARS:
            raise BranchControlError(
                SIGNAL_INVALID,
                f"signal summary 长度必须在 1~{MAX_SIGNAL_SUMMARY_CHARS} 字之间",
                next_action="精简或补全 summary 后重试",
            )
        if not clean_source:
            raise BranchControlError(
                SIGNAL_INVALID,
                "signal source 不能为空",
                next_action="补齐证据来源（命令/文件路径/行号）",
            )
        if kind not in _VALID_SIGNAL_KINDS:
            raise BranchControlError(SIGNAL_INVALID, f"不支持的信号类型：{kind!r}")
        if confidence not in _VALID_CONFIDENCES:
            raise BranchControlError(SIGNAL_INVALID, f"不支持的置信度：{confidence!r}")
        if route not in _VALID_ROUTES:
            raise BranchControlError(SIGNAL_INVALID, f"不支持的路由模式：{route!r}")

        seq, sig_id = self.ledger.next_signal_id()
        signal = Signal(
            id=sig_id,
            source_branch=source_branch,
            kind=kind,
            summary=clean_summary,
            source=clean_source,
            fact_key=fact_key.strip() if fact_key and fact_key.strip() else None,
            confidence=confidence,
            route=route,
            fork_context=fork_context,
            target_hint=list(target_hint or ()),
            hop=hop,
            seq=seq,
        )
        stored, fact = self.ledger.record_signal(signal)

        src_handle = self._by_branch_id.get(source_branch)
        if src_handle is not None:
            src_handle.snapshot.signals_emitted += 1
            src_handle.add_event("signal_emitted", f"[{stored.id}] {kind}: {clean_summary[:120]}")
            src_handle.persist()

        sig_payload = {
            "signal_id": stored.id,
            "signal_seq": stored.seq,
            "source_branch": stored.source_branch,
            "kind": stored.kind,
            "fact_key": stored.fact_key,
            "confidence": stored.confidence,
            "route": stored.route,
            "summary": stored.summary[:300],
            "source": stored.source,
        }
        self.graph.append("signal/emitted", **sig_payload)
        self._emit_telemetry("branch/signal", sig_payload)

        router_status: str
        routed: bool | str
        if route == "none":
            router_status = "skipped"
            routed = False
        elif route == "trunk":
            if source_branch != "trunk":
                text = (
                    f"类型：{stored.kind} | 置信度：{stored.confidence} | 来源：{stored.source}\n"
                    f"发现：{stored.summary}"
                )
                self.enqueue_trunk_envelope(
                    InboxEnvelope(
                        id=self._next_env_id(),
                        kind="branch_escalation",
                        sender=source_branch,
                        text=text,
                        urgency="hard" if kind in ("falsified", "blocker") else "soft",
                        signal_id=stored.id,
                        hop=hop,
                    )
                )
            router_status = "delivered_trunk"
            routed = "trunk"
        else:
            # route == "auto"：预留 Phase 2 SignalRouter 异步回调，未挂载时安全降级
            if self._router_hook is not None and hop == 0:
                maybe_coro = self._router_hook(stored)
                if maybe_coro is not None:
                    with contextlib.suppress(RuntimeError):
                        self._spawn_bg(maybe_coro, name=f"signal-router:{stored.id}")
                router_status = "queued"
                routed = "queued_for_router"
            else:
                router_status = "disabled"
                routed = False

        self._notify()
        return {
            "signal_id": stored.id,
            "seq": stored.seq,
            "fact_recorded": fact is not None,
            "fact_revision": fact.revision if fact is not None else None,
            "route": route,
            "routed": routed,
            "router_status": router_status,
            "next_action": "已记录信号，你无需等待，请直接继续当前推理。",
        }

    def read_facts(self, *, facts_only: bool = True, since_signal: int = 0) -> dict[str, Any]:
        """`facts_read` 实现：只读返回去重事实账本与可选增量信号流。"""
        return self.ledger.render_facts_read(facts_only=facts_only, since_signal=since_signal)

    # ---- 关闭清理 -----------------------------------------------------------------

    async def aclose(self, *, pause: bool = False) -> None:
        """取消活跃任务并保留现场；pause=True 时转为可跨回合恢复的暂停态。"""
        self._closing = True
        for h in self._handles.values():
            if h.current_task is not None and not h.current_task.done():
                h.snapshot.stopping = True
        if pause:
            for h in self._handles.values():
                if h.snapshot.state in ACTIVE_STATES:
                    h.snapshot.state = "paused"
                    h.snapshot.phase = "paused"
                    h.snapshot.auto_resume = True
                    h.snapshot.detail = "回合结束，等待下一回合恢复"
                elif h.snapshot.state == "queued":
                    h.snapshot.auto_resume = False
        self.save_state()
        if self._router is not None:
            with contextlib.suppress(Exception):
                await self._router.aclose()
        for h in self._handles.values():
            if h.current_task is not None and not h.current_task.done():
                self.mark_cancel(h, "shutdown", "shutdown")
        tasks = [
            h.current_task
            for h in self._handles.values()
            if h.current_task is not None and not h.current_task.done()
        ]
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        bg = [t for t in self._bg_tasks if not t.done()]
        for t in bg:
            t.cancel()
        for t in bg:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t
        for h in self._handles.values():
            h.snapshot.stopping = False
            self._release_slot(h)
            if pause and h.snapshot.state in ACTIVE_STATES:
                h.snapshot.state = "paused"
                h.snapshot.phase = "paused"
                h.snapshot.auto_resume = True
                h.snapshot.detail = "回合结束，等待下一回合恢复"
            h.persist()
            if h.on_close is not None:
                with contextlib.suppress(Exception):
                    await h.on_close()
        self.save_state()
        self._closed = True


# ---- 离线快照读取辅助（供 Phase 3 CLI / IPC 直接复用） -----------------------------


def _iter_branch_snapshot_files(
    *, session_id: str | None = None, sessions_dir: Path | None = None
) -> list[Path]:
    """扫描 branches/*.json，并向后兼容读取历史旧目录 agents/*.json。"""
    root = sessions_dir or default_sessions_dir()
    if not root.is_dir():
        return []
    found: list[Path] = []
    if session_id:
        for sub in ("branches", "agents"):
            folder = root / session_id / sub
            if folder.is_dir():
                found.extend(sorted(p for p in folder.glob("*.json") if p.is_file()))
        return found
    for sub in ("branches", "agents"):
        found.extend(sorted(p for p in root.glob(f"*/{sub}/*.json") if p.is_file()))
    return found


def load_branch_snapshots(
    *,
    session_id: str | None = None,
    state: str | None = None,
    sessions_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """离线加载指定会话或全局的分支快照 JSON（兼容旧 agents/*.json）。"""
    rows: list[dict[str, Any]] = []
    seen_child_ids: set[str] = set()
    for path in _iter_branch_snapshot_files(session_id=session_id, sessions_dir=sessions_dir):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict) or "child_id" not in data:
            continue
        # 兼容旧 AgentSnapshot 字段（agent_id -> branch_id）
        if "branch_id" not in data and "agent_id" in data:
            data = {**data, "branch_id": data["agent_id"]}
        cid = str(data["child_id"])
        if cid in seen_child_ids:
            continue
        seen_child_ids.add(cid)
        snap = BranchSnapshot.from_dict(data)
        if state and snap.state != state:
            continue
        rows.append(snap.to_dict())
    rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
    return rows


def find_branch_snapshot(
    ref: str, *, session_id: str | None = None, sessions_dir: Path | None = None
) -> dict[str, Any]:
    """离线按 branch_id / child_id 定位唯一分支快照。"""
    needle = ref.strip().lstrip("@")
    rows = load_branch_snapshots(session_id=session_id, sessions_dir=sessions_dir)
    matches = [r for r in rows if needle in (r.get("branch_id"), r.get("child_id"))]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise BranchControlError(
            BRANCH_AMBIGUOUS,
            f"标识符 {needle!r} 匹配到 {len(matches)} 个分支快照",
            next_action="指定 --session 或使用完整 child_id",
            data={
                "candidates": [
                    {
                        "branch_id": m["branch_id"],
                        "child_id": m["child_id"],
                        "parent_session_id": m["parent_session_id"],
                    }
                    for m in matches[:10]
                ]
            },
        )
    raise BranchControlError(
        BRANCH_NOT_FOUND,
        f"找不到分支快照：{needle}",
        next_action="用 branch list 查看可用分支",
    )


def read_branch_logs_offline(
    ref: str,
    *,
    since: int = 0,
    tail: int = 15,
    session_id: str | None = None,
    sessions_dir: Path | None = None,
) -> dict[str, Any]:
    """离线读取分支子会话 JSONL 增量日志（兼容旧 agent logs 命令）。"""
    from xsgent.agent.session import SessionError, SessionStore

    snap = find_branch_snapshot(ref, session_id=session_id, sessions_dir=sessions_dir)
    store = SessionStore(sessions_dir) if sessions_dir is not None else SessionStore()
    child_id = str(snap["child_id"])
    child_path_str = snap.get("child_session_path")
    try:
        raw_lines = list(store.iter_lines(child_id))
    except (OSError, SessionError):
        raw_lines = []
    if raw_lines or store.exists(child_id):
        lines = [raw.decode("utf-8", errors="replace") for raw in raw_lines]
    else:
        # 会话不在当前 sessions_dir 时（旧快照指向外部路径）回退直接读文件
        lines = []
        fallback = Path(child_path_str) if child_path_str else None
        if fallback is not None and fallback.is_file():
            lines = fallback.read_text(encoding="utf-8", errors="replace").splitlines()
    events: list[dict[str, Any]] = []
    seq = 0
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        seq += 1
        if seq <= since:
            continue
        etype = str(entry.get("type") or "")
        summary = ""
        if etype == "message":
            msg = entry.get("message") or {}
            role = msg.get("role", "")
            content = str(msg.get("content") or "")
            tool_calls = msg.get("tool_calls") or []
            if tool_calls:
                names = [str((tc.get("function") or {}).get("name") or "") for tc in tool_calls]
                summary = f"[{role}] 调用工具: {', '.join(names)}"
            elif role == "tool":
                summary = f"[tool] {content[:200]}"
            else:
                summary = f"[{role}] {content[:240]}"
        elif etype in (
            "tool/executed",
            "branch/spawned",
            "branch/completed",
            "branch/signal",
            "subagent/started",
            "subagent/completed",
            "error",
        ):
            summary = json.dumps(entry, ensure_ascii=False)[:260]
        else:
            continue
        events.append({"seq": seq, "at": entry.get("at") or "", "kind": etype, "summary": summary})
    next_since = seq
    if tail > 0 and len(events) > tail:
        events = events[-tail:]
    return {
        "branch_id": snap["branch_id"],
        "agent_id": snap["branch_id"],
        "child_id": snap["child_id"],
        "state": snap["state"],
        "events": events,
        "next_since": next_since,
    }


def _find_latest_graph_path(
    *, session_id: str | None = None, sessions_dir: Path | None = None
) -> Path | None:
    root = sessions_dir or default_sessions_dir()
    if not root.is_dir():
        return None
    if session_id:
        path = root / session_id / "branches" / "graph.jsonl"
        return path if path.is_file() else None
    candidates = sorted(
        (p for p in root.glob("*/branches/graph.jsonl") if p.is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return candidates[0] if candidates else None


def load_branch_signals_offline(
    *,
    session_id: str | None = None,
    since_signal: int = 0,
    facts_only: bool = False,
    sessions_dir: Path | None = None,
) -> dict[str, Any]:
    """离线从 graph.jsonl 重建事实账本与信号时间线（供 CLI `branch signals`）。"""
    from xsgent.agent.branch.ledger import load_graph_events

    graph_path = _find_latest_graph_path(session_id=session_id, sessions_dir=sessions_dir)
    if graph_path is None:
        return {"facts": [], "signals": [], "next_since_signal": since_signal, "graph_path": None}
    events = load_graph_events(graph_path)
    facts: dict[str, dict[str, Any]] = {}
    signals: list[dict[str, Any]] = []
    max_sig_seq = 0
    for ev in events:
        if ev.get("type") != "signal/emitted":
            continue
        sig_seq = int(ev.get("seq") or 0)
        sig_num = ev.get("signal_seq")
        if isinstance(ev.get("signal_id"), str) and ev["signal_id"].startswith("sig-"):
            with contextlib.suppress(ValueError):
                sig_num = int(ev["signal_id"].split("-", 1)[1])
        cursor = int(sig_num) if isinstance(sig_num, int) else sig_seq
        if cursor > max_sig_seq:
            max_sig_seq = cursor
        fk = ev.get("fact_key")
        if isinstance(fk, str) and fk.strip():
            prev = facts.get(fk)
            facts[fk] = {
                "key": fk,
                "value": str(ev.get("summary") or ""),
                "source": str(ev.get("source") or ""),
                "author": str(ev.get("source_branch") or "trunk"),
                "signal_id": str(ev.get("signal_id") or ""),
                "confidence": str(ev.get("confidence") or "medium"),
                "revision": (int(prev["revision"]) + 1) if prev is not None else 1,
                "updated_at": str(ev.get("at") or ""),
            }
        if not facts_only and cursor > since_signal:
            signals.append(
                {
                    "id": ev.get("signal_id"),
                    "seq": cursor,
                    "source_branch": ev.get("source_branch"),
                    "kind": ev.get("kind"),
                    "confidence": ev.get("confidence"),
                    "fact_key": fk,
                    "route": ev.get("route"),
                    "summary": ev.get("summary"),
                    "source": ev.get("source"),
                    "at": ev.get("at"),
                }
            )
    return {
        "facts": list(facts.values()),
        "signals": signals,
        "next_since_signal": max_sig_seq,
        "graph_path": str(graph_path),
    }


def load_branch_graph_offline(
    *,
    session_id: str | None = None,
    sessions_dir: Path | None = None,
) -> dict[str, Any]:
    """离线从 graph.jsonl 重建认知 Git DAG（供 CLI `branch graph`）。"""
    from xsgent.agent.branch.ledger import (
        load_graph_events,
        reconstruct_branch_tree,
        render_graph_ascii,
    )

    graph_path = _find_latest_graph_path(session_id=session_id, sessions_dir=sessions_dir)
    if graph_path is None:
        return {
            "nodes": {"trunk": {"branch_id": "trunk", "parent": None, "children": []}},
            "signals": [],
            "router_decisions": [],
            "event_count": 0,
            "ascii": "trunk (signals ↑0 ↓0)",
            "graph_path": None,
        }
    events = load_graph_events(graph_path)
    tree = reconstruct_branch_tree(events)
    return {
        **tree,
        "ascii": render_graph_ascii(events),
        "graph_path": str(graph_path),
    }
