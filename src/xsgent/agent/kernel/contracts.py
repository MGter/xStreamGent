"""xStreamGent 模块化内核值对象与运行事实契约。

遵循 ``docs/architecture/kernel-contract.md``：
- 仅在真实存在不同实现和调用方的位置定义 Protocol；这里不保留未使用的空壳接口。
- 其余模块直接使用普通类，不做空壳抽象；
- 严禁反向导入 ``loop.py``、``web/``、``cli/``。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from xsgent.agent.telemetry import ReasonCode, ToolStatus

PrefixBreakReason = Literal[
    "none",
    "rolling_tool_fold",
    "schema_change",
    "model_or_route_change",
    "security_or_privacy_epoch",
    "manual_compact",
    "unknown",
]

PREFIX_BREAK_REASONS: tuple[PrefixBreakReason, ...] = (
    "none",
    "rolling_tool_fold",
    "schema_change",
    "model_or_route_change",
    "security_or_privacy_epoch",
    "manual_compact",
    "unknown",
)


@dataclass(frozen=True)
class FileStamp:
    """文件磁盘一致性戳记（mtime_ns + size，可选 SHA-256 摘要）。"""

    mtime_ns: int
    size: int
    digest: str | None = None
    ctime_ns: int | None = None
    inode: int | None = None

    def as_version(self) -> tuple[int, int, int | None, int | None]:
        return (self.mtime_ns, self.size, self.ctime_ns, self.inode)


@dataclass(frozen=True)
class ReadRequest:
    """一次可参与读缓存判定的文件读取请求。"""

    resolved_path: str
    offset: int = 1
    limit: int | None = None
    column: int = 1


@dataclass(frozen=True)
class ReadVisibility:
    """读取去重的双正交状态：磁盘版本有效性（disk_valid）与上下文可见性（in_context）。"""

    disk_valid: bool
    in_context: bool
    call_id: str | None = None
    is_subrange: bool = False

    @property
    def can_short_circuit(self) -> bool:
        """只有磁盘未变且内容仍在模型当前上下文中，才允许重复读短路。"""
        return self.disk_valid and self.in_context and self.call_id is not None


@dataclass(frozen=True)
class AssembledContext:
    """ContextPipeline 单次组装出的请求消息与裁剪统计。"""

    messages: list[Any]
    dropped_turns: int = 0
    shortened_tool_messages: int = 0
    dropped_messages: int = 0
    rolling_compacted_tools: int = 0
    compacted_tool_call_ids: tuple[str, ...] = ()
    newly_folded_tool_call_ids: tuple[str, ...] = ()
    prefix_break_reason: PrefixBreakReason = "none"
    dropped_images: int = 0
    estimated_tokens: int = 0
    budget_exceeded: bool = False

    @property
    def hard_trimmed(self) -> bool:
        hard_shortened = max(0, self.shortened_tool_messages - self.rolling_compacted_tools)
        return bool(self.dropped_turns or hard_shortened or self.dropped_messages)

    @property
    def was_trimmed(self) -> bool:
        return bool(self.hard_trimmed or self.rolling_compacted_tools)


@dataclass(frozen=True)
class StepSignals:
    """单步调度时输入给预算策略的纯信号（不耦合文件账本或子代理 Session）。"""

    phase: str
    step: int = 0
    has_new_error: bool = False
    consecutive_errors: int = 0
    constraints_complex: bool = False
    last_tool_names: tuple[str, ...] = ()
    prompt_chars: int = 0


@dataclass(frozen=True)
class ToolResult:
    """单次调用的终态与输出；工具执行成功不等于领域验证通过。"""

    status: ToolStatus
    output: str
    reason_code: ReasonCode = ReasonCode.OK
    changed_paths: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    recoverable: bool = False
    next_action: Literal["reread", "retry", "verify", "stop"] | None = None
    verification_execution: str | None = None
    verification_coverage: str | None = None
    verification_verdict: str | None = None

    @property
    def ok(self) -> bool:
        return self.status in (ToolStatus.OK, ToolStatus.DEDUP_HIT)


@dataclass(frozen=True)
class EffortDecision:
    """双向自适应思考强度决策。"""

    chosen_effort: str | None
    base_effort: str | None
    direction: str  # "up" | "down" | "hold"
    reason: str
    trigger: str | None = None
