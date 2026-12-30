"""统一分支协作引擎核心数据契约（设计 0017 §3）。

定义状态机集合、BranchSnapshot、InboxEnvelope、Signal、Fact、RoutePlan、
BranchSpec、BranchEvent 及统一稳定错误码与 BranchControlError。
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, cast

from xsgent.agent.worktrees import atomic_write_json

# ---- 状态机与常量 ------------------------------------------------------------------

BranchState = Literal[
    "queued",
    "blocked",
    "starting",
    "running",
    "awaiting_approval",
    "awaiting_review",
    "paused",
    "idle",
    "completed",
    "failed",
    "timeout",
    "pruned",
    "cancelled",
    "closed",
]
ContextMode = Literal["clean", "summary", "fork"]
WaitUntil = Literal["any", "done", "signal", "review"]
PrunePolicy = Literal["mark_stale", "auto_stop", "disabled"]

ACTIVE_STATES: frozenset[str] = frozenset({"starting", "running", "awaiting_approval"})
DORMANT_STATES: frozenset[str] = frozenset({"queued", "idle", "paused", "awaiting_review"})
TERMINAL_STATES: frozenset[str] = frozenset(
    {"completed", "failed", "timeout", "pruned", "cancelled", "closed", "blocked"}
)
STEADY_STATES: frozenset[str] = TERMINAL_STATES | frozenset({"idle", "paused"})
DEP_READY_STATES: frozenset[str] = frozenset({"completed", "idle"})
DEP_FAILED_STATES: frozenset[str] = frozenset(
    {"failed", "timeout", "pruned", "cancelled", "closed", "blocked"}
)

DEFAULT_MAX_IDLE_BRANCHES = 12
DEFAULT_MAX_REVIEW_ROUNDS = 3
MAX_RECENT_ACTIONS = 5
MAX_RECENT_ACTION_CHARS = 120
MAX_SIGNAL_SUMMARY_CHARS = 1500
MAX_LEDGER_SUMMARY_CHARS = 3000

# ---- 统一稳定错误码（§3.3） --------------------------------------------------------

BRANCH_NOT_FOUND = "BRANCH_NOT_FOUND"
BRANCH_AMBIGUOUS = "BRANCH_AMBIGUOUS"
BRANCH_NAME_CONFLICT = "BRANCH_NAME_CONFLICT"
BRANCH_LIMIT_REACHED = "BRANCH_LIMIT_REACHED"
BRANCH_DEPTH_EXCEEDED = "BRANCH_DEPTH_EXCEEDED"
BRANCH_DEPENDENCY_INVALID = "BRANCH_DEPENDENCY_INVALID"
BRANCH_NOT_RESUMABLE = "BRANCH_NOT_RESUMABLE"
BRANCH_BUDGET_EXCEEDED = "BRANCH_BUDGET_EXCEEDED"
SIGNAL_INVALID = "SIGNAL_INVALID"
HOST_NOT_RUNNING = "HOST_NOT_RUNNING"
IPC_OUTCOME_UNKNOWN = "IPC_OUTCOME_UNKNOWN"
IPC_OPERATION_CONFLICT = "IPC_OPERATION_CONFLICT"
IPC_RESPONSE_UNAVAILABLE = "IPC_RESPONSE_UNAVAILABLE"

ERROR_CODES: frozenset[str] = frozenset(
    {
        BRANCH_NOT_FOUND,
        BRANCH_AMBIGUOUS,
        BRANCH_NAME_CONFLICT,
        BRANCH_LIMIT_REACHED,
        BRANCH_DEPTH_EXCEEDED,
        BRANCH_DEPENDENCY_INVALID,
        BRANCH_NOT_RESUMABLE,
        BRANCH_BUDGET_EXCEEDED,
        SIGNAL_INVALID,
        HOST_NOT_RUNNING,
        IPC_OUTCOME_UNKNOWN,
        IPC_OPERATION_CONFLICT,
        IPC_RESPONSE_UNAVAILABLE,
    }
)


def now_iso() -> str:
    """返回本地时区的 ISO-8601 秒级时间戳。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def default_usage() -> dict[str, int]:
    """分支用量默认字典（包含 cached_tokens 与 reasoning_tokens）。"""
    return {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "reasoning_tokens": 0,
        "total_tokens": 0,
    }


def normalize_usage(raw: dict[str, Any] | None) -> dict[str, int]:
    """补齐并规范化用量字典字段。"""
    base = default_usage()
    if not raw:
        return base
    for key in base:
        val = raw.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            base[key] = max(0, val)
        elif isinstance(val, float):
            base[key] = max(0, int(val))
    return base


class BranchControlError(Exception):
    """统一分支控制面异常：携带稳定错误码、人类可读原因与恢复建议。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        next_action: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"{code}：{message}")
        self.code = code
        self.message = message
        self.next_action = next_action
        self.data = data or {}

    def to_envelope(self) -> dict[str, Any]:
        return {
            "ok": False,
            "data": self.data,
            "error": {"code": self.code, "message": self.message},
            "next_action": self.next_action,
        }

    def to_tool_message(self) -> str:
        msg = f"错误：{self.code}：{self.message}"
        if self.next_action:
            msg += f" 建议：{self.next_action}"
        return msg


# ---- 结构化验收与验收轮次记录（设计 0026 §4.2） ------------------------------------

AcceptanceKind = Literal["behavior", "boundary", "non_goal"]
ReviewVerdict = Literal["pass", "fail", "unverifiable"]
ReviewReasonClass = Literal[
    "intent_mismatch",
    "missing_item",
    "scope_creep",
    "integration_conflict",
    "over_engineering",
    "test_gap",
]

ACCEPTANCE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,23}$")
MAX_ACCEPTANCE_ITEMS = 8
MAX_REVIEW_SUMMARY_CHARS = 400
VALID_ACCEPTANCE_KINDS: frozenset[str] = frozenset({"behavior", "boundary", "non_goal"})
VALID_REVIEW_VERDICTS: frozenset[str] = frozenset({"pass", "fail", "unverifiable"})
VALID_REVIEW_REASON_CLASSES: frozenset[str] = frozenset(
    {
        "intent_mismatch",
        "missing_item",
        "scope_creep",
        "integration_conflict",
        "over_engineering",
        "test_gap",
    }
)


@dataclass(frozen=True)
class AcceptanceItem:
    """结构化单条验收断言（Phase 2）。"""

    id: str
    statement: str
    kind: AcceptanceKind = "behavior"
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AcceptanceItem:
        raw_kind = str(data.get("kind") or "behavior")
        kind: AcceptanceKind = (
            cast(AcceptanceKind, raw_kind) if raw_kind in VALID_ACCEPTANCE_KINDS else "behavior"
        )
        return cls(
            id=str(data["id"]).strip(),
            statement=str(data.get("statement") or "").strip(),
            kind=kind,
            evidence=str(data.get("evidence") or "").strip(),
        )


@dataclass(frozen=True)
class ReviewItemVerdict:
    """verifier 对单条验收断言的举证结论（Phase 2）。"""

    id: str
    verdict: ReviewVerdict
    evidence: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewItemVerdict:
        raw = str(data.get("verdict") or "unverifiable")
        verdict: ReviewVerdict = (
            cast(ReviewVerdict, raw) if raw in VALID_REVIEW_VERDICTS else "unverifiable"
        )
        return cls(
            id=str(data["id"]).strip(),
            verdict=verdict,
            evidence=str(data.get("evidence") or "").strip(),
        )


@dataclass(frozen=True)
class ReviewRoundRecord:
    """单轮验收历史记录（供收敛守卫、diff 膨胀检测与离线审计使用）。"""

    round_num: int
    reviewer: str
    approve: bool
    reason_class: ReviewReasonClass | None = None
    feedback: str = ""
    items: tuple[ReviewItemVerdict, ...] = ()
    diff_lines_total: int | None = None
    failed_item_count: int | None = None
    reran_checks: bool | None = None
    invalid: bool = False
    at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "round_num": self.round_num,
            "reviewer": self.reviewer,
            "approve": self.approve,
            "reason_class": self.reason_class,
            "feedback": self.feedback,
            "items": [item.to_dict() for item in self.items],
            "diff_lines_total": self.diff_lines_total,
            "failed_item_count": self.failed_item_count,
            "reran_checks": self.reran_checks,
            "invalid": self.invalid,
            "at": self.at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReviewRoundRecord:
        raw_rc = data.get("reason_class")
        rc: ReviewReasonClass | None = (
            cast(ReviewReasonClass, raw_rc)
            if isinstance(raw_rc, str) and raw_rc in VALID_REVIEW_REASON_CLASSES
            else None
        )
        raw_items = data.get("items") or []
        items = tuple(
            ReviewItemVerdict.from_dict(x) for x in raw_items if isinstance(x, dict) and x.get("id")
        )
        raw_diff = data.get("diff_lines_total")
        raw_failed = data.get("failed_item_count")
        raw_reran = data.get("reran_checks")
        return cls(
            round_num=int(data.get("round_num") or 1),
            reviewer=str(data.get("reviewer") or "verifier"),
            approve=bool(data.get("approve", False)),
            reason_class=rc,
            feedback=str(data.get("feedback") or ""),
            items=items,
            diff_lines_total=(
                int(raw_diff)
                if isinstance(raw_diff, int) and not isinstance(raw_diff, bool)
                else None
            ),
            failed_item_count=(
                int(raw_failed)
                if isinstance(raw_failed, int) and not isinstance(raw_failed, bool)
                else None
            ),
            reran_checks=bool(raw_reran) if isinstance(raw_reran, bool) else None,
            invalid=bool(data.get("invalid", False)),
            at=str(data.get("at") or now_iso()),
        )


# ---- 步间热注入统一信封（§3.2 B） --------------------------------------------------

InboxKind = Literal[
    "user",
    "system_permission",
    "branch_signal",
    "job_completed",
    "branch_steer",
    "branch_stale",
    "branch_review",
    "branch_escalation",
    "web_result",
]
Urgency = Literal["soft", "hard"]


@dataclass(frozen=True)
class InboxEnvelope:
    """步间热注入统一信封：Trunk 与所有 Branch 共享同一消息结构。"""

    id: str
    kind: InboxKind
    sender: str  # "user" | "trunk" | "router" | "<branch_id>"
    text: str
    urgency: Urgency = "soft"
    signal_id: str | None = None
    hop: int = 0  # 源头=0，经路由转交=1；禁止 >=2
    wake: bool = False
    request_id: str | None = None  # 跨回合隔离（如异步 web_result 校验当前回合）
    created_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InboxEnvelope:
        return cls(
            id=str(data["id"]),
            kind=data["kind"],
            sender=str(data.get("sender") or ""),
            text=str(data.get("text") or ""),
            urgency="hard" if data.get("urgency") == "hard" else "soft",
            signal_id=str(data["signal_id"]) if data.get("signal_id") is not None else None,
            hop=int(data.get("hop") or 0),
            wake=bool(data.get("wake", False)),
            request_id=str(data["request_id"]) if data.get("request_id") is not None else None,
            created_at=str(data.get("created_at") or now_iso()),
        )

    def format_for_prompt(self) -> str:
        """按信封类型渲染为高信息密度消息正文（用于步间注入）。"""
        if self.kind == "system_permission":
            return f"[系统通知] {self.text}"
        if self.kind == "user":
            return f"[用户在你工作时补充] {self.text}"
        if self.kind == "job_completed":
            return f"[后台命令完成] {self.text}"
        if self.kind == "branch_signal":
            sig_tag = f" #{self.signal_id}" if self.signal_id else ""
            route_note = " · 经路由分叉筛选" if (self.hop >= 1 or self.sender == "router") else ""
            header = f"[分支情报{sig_tag} · 来自 @{self.sender}{route_note}]"
            return f"{header}\n{self.text}"
        if self.kind == "branch_steer":
            urg = " · 硬转向" if self.urgency == "hard" else ""
            return f"[父级指令 · 来自 @{self.sender}{urg}]\n{self.text}"
        if self.kind == "branch_stale":
            sig_tag = f" #{self.signal_id}" if self.signal_id else ""
            return f"[假设可能已证伪{sig_tag} · 来自 @{self.sender}]\n{self.text}"
        if self.kind == "branch_review":
            return f"[验收退回意见 · 来自 @{self.sender}]\n{self.text}"
        if self.kind == "web_result":
            return f"[异步网页结果]\n{self.text}"
        # branch_escalation
        sig_tag = f" #{self.signal_id}" if self.signal_id else ""
        urg = " · 紧急" if self.urgency == "hard" else ""
        return f"[分支上报{sig_tag} · 来自 @{self.sender}{urg}]\n{self.text}"


# ---- Signal 与 Fact（§3.2 C） -----------------------------------------------------

SignalKind = Literal["evidence", "fact", "falsified", "blocker", "pivot"]
Confidence = Literal["low", "medium", "high"]
RouteMode = Literal["auto", "trunk", "none"]


@dataclass(frozen=True)
class Signal:
    """Trunk 或 Branch 在运行中途非阻塞发射的阶段性信号。"""

    id: str  # sig-1, sig-2, ...
    source_branch: str  # "trunk" 或具体 branch_id
    kind: SignalKind
    summary: str  # 1~1500 字核心发现
    source: str  # 证据来源（命令/文件路径/行号/主机名）
    fact_key: str | None = None
    confidence: Confidence = "medium"
    route: RouteMode = "auto"
    fork_context: bool = False
    target_hint: list[str] = field(default_factory=list)
    hop: int = 0
    seq: int = 0
    created_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Signal:
        hints = data.get("target_hint") or []
        return cls(
            id=str(data["id"]),
            source_branch=str(data.get("source_branch") or "trunk"),
            kind=data["kind"],
            summary=str(data.get("summary") or ""),
            source=str(data.get("source") or ""),
            fact_key=str(data["fact_key"]) if data.get("fact_key") else None,
            confidence=data.get("confidence", "medium"),
            route=data.get("route", "auto"),
            fork_context=bool(data.get("fork_context", False)),
            target_hint=[str(x) for x in hints] if isinstance(hints, list) else [],
            hop=int(data.get("hop") or 0),
            seq=int(data.get("seq") or 0),
            created_at=str(data.get("created_at") or now_iso()),
        )


@dataclass
class Fact:
    """FactLedger 中按 key 去重维护的客观事实条目。"""

    key: str
    value: str
    source: str
    author: str
    signal_id: str
    confidence: Confidence
    revision: int = 1
    updated_at: str = field(default_factory=now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Fact:
        return cls(
            key=str(data["key"]),
            value=str(data.get("value") or ""),
            source=str(data.get("source") or ""),
            author=str(data.get("author") or "trunk"),
            signal_id=str(data.get("signal_id") or ""),
            confidence=data.get("confidence", "medium"),
            revision=int(data.get("revision") or 1),
            updated_at=str(data.get("updated_at") or now_iso()),
        )


# ---- RoutePlan（§3.2 D，供 Phase 2 SignalRouter 直接复用） ------------------------

ROUTE_PLAN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["deliver", "mark_stale", "escalate_to_trunk", "reason"],
    "properties": {
        "deliver": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["target", "urgency", "wake", "adapted_hint"],
                "properties": {
                    "target": {"type": "string", "minLength": 1, "maxLength": 64},
                    "urgency": {"type": "string", "enum": ["soft", "hard"]},
                    "wake": {"type": "boolean"},
                    "adapted_hint": {"type": "string", "minLength": 1, "maxLength": 800},
                },
            },
        },
        "mark_stale": {
            "type": "array",
            "maxItems": 8,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["target", "confidence", "reason"],
                "properties": {
                    "target": {"type": "string", "minLength": 1, "maxLength": 64},
                    "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                    "reason": {"type": "string", "minLength": 1, "maxLength": 400},
                },
            },
        },
        "escalate_to_trunk": {
            "type": "object",
            "additionalProperties": False,
            "required": ["should_escalate", "urgency", "summary"],
            "properties": {
                "should_escalate": {"type": "boolean"},
                "urgency": {"type": "string", "enum": ["soft", "hard"]},
                "summary": {"type": "string", "maxLength": 600},
            },
        },
        "reason": {"type": "string", "minLength": 1, "maxLength": 500},
    },
}


@dataclass(frozen=True)
class RouteDeliverItem:
    """路由决策中的单条定向投递项。"""

    target: str
    urgency: Urgency
    wake: bool
    adapted_hint: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RouteDeliverItem:
        return cls(
            target=str(data["target"]),
            urgency="hard" if data.get("urgency") == "hard" else "soft",
            wake=bool(data.get("wake", False)),
            adapted_hint=str(data["adapted_hint"]),
        )


@dataclass(frozen=True)
class RouteMarkStaleItem:
    """路由决策中的单条证伪标记项。"""

    target: str
    confidence: Confidence
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RouteMarkStaleItem:
        conf = data.get("confidence", "medium")
        if conf not in ("low", "medium", "high"):
            conf = "medium"
        return cls(
            target=str(data["target"]),
            confidence=conf,
            reason=str(data["reason"]),
        )


@dataclass(frozen=True)
class RouteEscalation:
    """路由决策中的主干上报结论。"""

    should_escalate: bool
    urgency: Urgency = "soft"
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RouteEscalation:
        return cls(
            should_escalate=bool(data.get("should_escalate", False)),
            urgency="hard" if data.get("urgency") == "hard" else "soft",
            summary=str(data.get("summary") or ""),
        )


@dataclass(frozen=True)
class RoutePlan:
    """SignalRouter 单轮结构化输出的完整路由计划。"""

    deliver: list[RouteDeliverItem] = field(default_factory=list)
    mark_stale: list[RouteMarkStaleItem] = field(default_factory=list)
    escalate_to_trunk: RouteEscalation = field(
        default_factory=lambda: RouteEscalation(should_escalate=False)
    )
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "deliver": [item.to_dict() for item in self.deliver],
            "mark_stale": [item.to_dict() for item in self.mark_stale],
            "escalate_to_trunk": self.escalate_to_trunk.to_dict(),
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RoutePlan:
        return cls(
            deliver=[RouteDeliverItem.from_dict(x) for x in (data.get("deliver") or [])],
            mark_stale=[RouteMarkStaleItem.from_dict(x) for x in (data.get("mark_stale") or [])],
            escalate_to_trunk=RouteEscalation.from_dict(data.get("escalate_to_trunk") or {}),
            reason=str(data.get("reason") or ""),
        )


# ---- BranchSpec / BranchEvent / BranchSnapshot -----------------------------------


@dataclass(frozen=True)
class BranchSpec:
    """切出新分支时的规范化规格（供 engine 创建与事件落盘使用）。"""

    description: str
    prompt: str
    name: str | None = None
    role: str | None = None
    hypothesis: str = ""
    context: ContextMode | None = None
    wait: bool = True
    queue_if_full: bool = False
    context_soft_limit: int = 160_000
    keep_alive: bool = False
    depends_on: tuple[str, ...] = ()
    write_scopes: tuple[str, ...] = ()
    acceptance: str = ""
    acceptance_items: tuple[AcceptanceItem, ...] = ()
    isolation: Literal["none", "worktree"] = "none"
    worktree_id: str | None = None
    verify: bool = False
    model: str | None = None
    reasoning_effort: str | None = None
    timeout_seconds: int | None = None
    mcp_servers: tuple[str, ...] | None = None
    parent_branch_id: str = "trunk"
    depth: int = 1
    step: int = 0
    batch_id: str = ""
    call_id: str = ""
    worktree_origin: str = ""


@dataclass
class BranchEvent:
    """单个分支句柄内存中的增量事件（供 branch_logs 按游标查询）。"""

    seq: int
    at: str
    kind: str
    summary: str
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BranchSnapshot:
    """分支运行态快照（原子落盘 `<session_dir>/branches/<child_id>.json`）。"""

    branch_id: str
    child_id: str
    parent_session_id: str
    parent_branch_id: str = "trunk"
    depth: int = 1
    role: str | None = None
    description: str = ""
    hypothesis: str = ""
    context_mode: ContextMode = "summary"
    depends_on: list[str] = field(default_factory=list)
    write_scopes: list[str] = field(default_factory=list)
    isolation: Literal["none", "worktree"] = "none"
    worktree_id: str | None = None
    worktree_state: str | None = None
    pending_settlement: bool = False
    stopping: bool = False
    handoff_id: str | None = None
    verify: bool = False
    review_rounds: int = 0
    last_review_approved: bool | None = None
    last_review_reason_class: ReviewReasonClass | None = None
    last_review_summary: str = ""
    review_history: list[dict[str, Any]] = field(default_factory=list)
    keep_alive: bool = False
    auto_resume: bool = False
    stale: bool = False
    stale_reason: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    state: BranchState = "starting"
    phase: str = "starting"
    detail: str = ""
    step: int = 0
    turns: int = 0
    pending_inbox: int = 0
    signals_emitted: int = 0
    signals_received: int = 0
    recent_actions: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=default_usage)
    started_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    last_error: str | None = None
    result_preview: str = ""
    child_session_path: str | None = None

    def append_action(self, action: str) -> None:
        """确定性追加一步精简动作摘要，保留最近 5 条且每条不超过 120 字符。"""
        collapsed = " ".join(action.split())
        if not collapsed:
            return
        if len(collapsed) > MAX_RECENT_ACTION_CHARS:
            collapsed = collapsed[: MAX_RECENT_ACTION_CHARS - 1] + "…"
        self.recent_actions.append(collapsed)
        if len(self.recent_actions) > MAX_RECENT_ACTIONS:
            del self.recent_actions[:-MAX_RECENT_ACTIONS]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BranchSnapshot:
        raw_ctx = data.get("context_mode", "summary")
        ctx_mode: ContextMode = raw_ctx if raw_ctx in ("clean", "summary", "fork") else "summary"
        raw_iso = data.get("isolation", "none")
        isolation: Literal["none", "worktree"] = "worktree" if raw_iso == "worktree" else "none"
        actions = [
            str(item)[:MAX_RECENT_ACTION_CHARS]
            for item in (data.get("recent_actions") or [])
            if str(item).strip()
        ][-MAX_RECENT_ACTIONS:]
        raw_depth = data.get("depth")
        depth = 1 if raw_depth is None else int(raw_depth)
        raw_approved = data.get("last_review_approved")
        last_review_approved = raw_approved if isinstance(raw_approved, bool) else None
        raw_rc = data.get("last_review_reason_class")
        last_review_reason_class: ReviewReasonClass | None = (
            cast(ReviewReasonClass, raw_rc)
            if isinstance(raw_rc, str) and raw_rc in VALID_REVIEW_REASON_CLASSES
            else None
        )
        raw_history = data.get("review_history")
        review_history = (
            [dict(item) for item in raw_history if isinstance(item, dict)]
            if isinstance(raw_history, list)
            else []
        )
        return cls(
            branch_id=str(data.get("branch_id") or data["child_id"]),
            child_id=str(data["child_id"]),
            parent_session_id=str(data.get("parent_session_id") or ""),
            parent_branch_id=str(data.get("parent_branch_id") or "trunk"),
            depth=depth,
            role=data.get("role"),
            description=str(data.get("description") or ""),
            hypothesis=str(data.get("hypothesis") or ""),
            context_mode=ctx_mode,
            depends_on=[str(x) for x in (data.get("depends_on") or [])],
            write_scopes=[str(x) for x in (data.get("write_scopes") or [])],
            isolation=isolation,
            worktree_id=data.get("worktree_id"),
            worktree_state=data.get("worktree_state"),
            pending_settlement=bool(data.get("pending_settlement", False)),
            stopping=bool(data.get("stopping", False)),
            handoff_id=data.get("handoff_id"),
            verify=bool(data.get("verify", False)),
            review_rounds=int(data.get("review_rounds") or 0),
            last_review_approved=last_review_approved,
            last_review_reason_class=last_review_reason_class,
            last_review_summary=str(data.get("last_review_summary") or ""),
            review_history=review_history,
            keep_alive=bool(data.get("keep_alive", False)),
            auto_resume=bool(data.get("auto_resume", False)),
            stale=bool(data.get("stale", False)),
            stale_reason=data.get("stale_reason"),
            model=data.get("model"),
            reasoning_effort=data.get("reasoning_effort"),
            state=data.get("state", "completed"),
            phase=str(data.get("phase") or data.get("state") or ""),
            detail=str(data.get("detail") or ""),
            step=int(data.get("step") or 0),
            turns=int(data.get("turns") or 0),
            pending_inbox=int(data.get("pending_inbox") or 0),
            signals_emitted=int(data.get("signals_emitted") or 0),
            signals_received=int(data.get("signals_received") or 0),
            recent_actions=actions,
            usage=normalize_usage(data.get("usage")),
            started_at=str(data.get("started_at") or now_iso()),
            updated_at=str(data.get("updated_at") or now_iso()),
            last_error=data.get("last_error"),
            result_preview=str(data.get("result_preview") or ""),
            child_session_path=data.get("child_session_path"),
        )

    def save_atomic(self, path: Path) -> None:
        """原子写盘快照 JSON（写失败静默不影响主执行）。"""
        self.updated_at = now_iso()
        with contextlib.suppress(OSError):
            atomic_write_json(path, self.to_dict())

    def compact_row(self, *, elapsed: float | None = None) -> dict[str, Any]:
        """构造给 branch_list / branch_wait 使用的紧凑行摘要。"""
        return {
            "branch_id": self.branch_id,
            "child_id": self.child_id,
            "parent_branch_id": self.parent_branch_id,
            "role": self.role,
            "state": self.state,
            "phase": self.phase,
            "detail": self.detail,
            "context_mode": self.context_mode,
            "model": self.model,
            "depends_on": list(self.depends_on),
            "stale": self.stale,
            "stale_reason": self.stale_reason,
            "step": self.step,
            "turns": self.turns,
            "pending_inbox": self.pending_inbox,
            "signals_emitted": self.signals_emitted,
            "signals_received": self.signals_received,
            "review_rounds": self.review_rounds,
            "last_review_approved": self.last_review_approved,
            "last_review_reason_class": self.last_review_reason_class,
            "last_review_summary": self.last_review_summary[:MAX_REVIEW_SUMMARY_CHARS],
            "worktree_id": self.worktree_id,
            "worktree_state": self.worktree_state,
            "pending_settlement": self.pending_settlement,
            "stopping": self.stopping,
            "handoff_id": self.handoff_id,
            "keep_alive": self.keep_alive,
            "verify": self.verify,
            "elapsed": elapsed,
            "usage": dict(self.usage),
            "result_preview": self.result_preview[:240],
            "last_error": self.last_error,
        }
