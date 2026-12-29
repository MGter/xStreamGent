"""回合事务状态与单次结算守卫（0038 38-A2）。

将 ``Agent._run_round`` 内散落的回合级状态标志、截断/结构化重试计数、并行提示状态与
单次结算语义收敛为内聚的强类型状态对象，不引入新框架，严格遵守内核单向依赖红线。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Literal

from xsgent.agent.progress_notice import LongTaskProgressTracker
from xsgent.llm import ToolCall

# 同一 (工具, 参数) 连续出现第几次时提醒模型换思路 / 直接停止回合
REPEAT_WARN_AT = 3
REPEAT_STOP_AT = 5


class RepeatGuard:
    """检测模型在一个回合内用完全相同的参数反复调用同一个工具（典型的“卡死循环”）。"""

    def __init__(self) -> None:
        self._last: tuple[str, str] | None = None
        self.count = 0

    @staticmethod
    def signature(call: ToolCall) -> tuple[str, str]:
        try:  # 参数按 JSON 规范化，键顺序/空白不同也算同一次调用
            normalized = json.dumps(json.loads(call.arguments or "{}"), sort_keys=True)
        except json.JSONDecodeError:
            normalized = call.arguments
        return call.name, normalized

    def observe(self, call: ToolCall) -> int:
        """记录一次调用，返回它是连续第几次出现。"""
        signature = self.signature(call)
        self.count = self.count + 1 if signature == self._last else 1
        self._last = signature
        return self.count

    @staticmethod
    def warning(call: ToolCall, count: int) -> str:
        return (
            f"\n\n[xsgent] 注意：你已连续 {count} 次用完全相同的参数调用 {call.name}，"
            "结果不会改变。换一种方法，或停下来向用户说明遇到的问题。"
        )


RoundOutcomeKind = Literal["completed", "cancelled", "failed"]


@dataclass(frozen=True)
class RoundSettlement:
    """单次 ``_run_round`` 的不可变终态结算记录。"""

    outcome: RoundOutcomeKind
    content: str = ""
    tool_call_count: int = 0
    error_code: str | None = None
    reason: str | None = None


@dataclass
class RoundTransaction:
    """单回合执行事务状态容器：持有回合内可变计数与单次结算不变量。"""

    can_write_files: bool = False
    max_truncation_retries: int = 2

    # 一次性提示守卫
    notified_trim: bool = False
    notified_context_warning: bool = False
    notified_infeasible_context: bool = False
    notified_vision_drop: bool = False
    notified_usage_missing: bool = False

    # 自动压缩与写操作进度
    auto_compact_disabled: bool = False
    early_compact_failed: bool = False
    auto_compact_count: int = 0
    did_write: bool = False

    # 上一轮真实 prompt token 观测
    last_prompt_tokens: int | None = None
    last_prompt_msg_count: int = 0
    context_prefix: str | None = None
    progress: LongTaskProgressTracker = field(default_factory=LongTaskProgressTracker, init=False)

    # 本轮累计计数与重试进度
    repeats: RepeatGuard = field(default_factory=RepeatGuard, init=False)
    tool_call_count: int = 0
    structured_attempts: int = 0
    truncation_retries: int = 0

    # 委派与轻量效率提醒状态
    delegated_in_turn: bool = False
    ssh_hosts_in_turn: set[str] = field(default_factory=set)
    ssh_calls_in_turn: int = 0
    parallel_nudge_sent: bool = False
    todo_only_nudge_sent: bool = False

    # 单次结算状态
    _settlement: RoundSettlement | None = field(default=None, init=False, repr=False)

    @property
    def settlement(self) -> RoundSettlement | None:
        return self._settlement

    @property
    def is_settled(self) -> bool:
        return self._settlement is not None

    def observe_prompt_usage(
        self,
        *,
        was_trimmed: bool,
        prompt_tokens: int,
        sent_msg_count: int,
    ) -> None:
        if not was_trimmed and prompt_tokens > 0:
            self.last_prompt_tokens = prompt_tokens
            self.last_prompt_msg_count = sent_msg_count
        else:
            self.clear_prompt_usage()

    def clear_prompt_usage(self) -> None:
        self.last_prompt_tokens = None
        self.last_prompt_msg_count = 0

    def record_compaction_success(self) -> int:
        self.clear_prompt_usage()
        self.auto_compact_count += 1
        self.progress.record_compaction()
        return self.auto_compact_count

    def record_truncation_retry(self) -> bool:
        """递增截断续写计数；仍在上限内返回 True，超出返回 False。"""
        self.truncation_retries += 1
        return self.truncation_retries <= self.max_truncation_retries

    def reset_truncation_retries(self) -> None:
        self.truncation_retries = 0

    def record_tool_calls(self, count: int) -> None:
        self.tool_call_count += max(0, int(count))

    def mark_write_succeeded(self) -> None:
        self.did_write = True

    def record_ssh_call(self, host: str) -> None:
        self.ssh_calls_in_turn += 1
        cleaned = host.strip()
        if cleaned:
            self.ssh_hosts_in_turn.add(cleaned)

    def compute_parallel_nudge(
        self,
        *,
        can_delegate: bool,
        has_todo_write: bool,
        pending_todos: int,
        call_count: int,
    ) -> str:
        """计算本批工具的并行提示文案（每回合最多一次，不产生外部副作用）。"""
        if not can_delegate or self.delegated_in_turn or self.parallel_nudge_sent:
            return ""
        if has_todo_write and pending_todos >= 3:
            nudge = (
                f"\n\n[并行提示] 清单当前有 {pending_todos} 项待办：独立只读取证或"
                "互不重叠的修改可同轮并发调用 `branch_spawn(wait=false, ...)`"
                "（选对应 `role`）；依赖项传 `depends_on`，关键线索用 `signal_emit`。"
            )
            if call_count == 1:
                nudge += "（请把 `todo_write` 与实际工具调用同批发出，勿单独占一轮。）"
                self.todo_only_nudge_sent = True
            return nudge
        if len(self.ssh_hosts_in_turn) >= 2 or self.ssh_calls_in_turn >= 3:
            return (
                "\n\n[并行提示] 本回合已多次执行远端 `ssh_exec`：若涉及多台主机或"
                '多条独立排查假设，请同轮并发派发 `branch_spawn(role="sys-triage", '
                "wait=false)` 隔离采样并通过 `signal_emit` 同步关键证据。"
            )
        return ""

    def compute_todo_only_nudge(
        self,
        *,
        has_parallel_nudge: bool,
        call_count: int,
        first_tool_name: str,
        first_tool_ok: bool,
    ) -> str:
        """计算单独 `todo_write` 效率提示（每回合最多一次）。"""
        if (
            has_parallel_nudge
            or self.todo_only_nudge_sent
            or call_count != 1
            or first_tool_name != "todo_write"
            or not first_tool_ok
        ):
            return ""
        self.todo_only_nudge_sent = True
        return (
            "\n\n[效率提示] 下次创建或更新 `todo_write` 时，请与首批/下一步实际"
            "读取、搜索、编辑或验证工具同批发出，避免单独占一轮往返。"
        )

    def settle_completed(self, content: str) -> RoundSettlement:
        """正常完成结算：严格只允许结算一次，重复完成结算抛出 RuntimeError。"""
        if self._settlement is not None:
            raise RuntimeError(
                f"RoundTransaction 已处于终态 {self._settlement.outcome!r}，禁止重复完成结算"
            )
        self._settlement = RoundSettlement(
            outcome="completed",
            content=content,
            tool_call_count=self.tool_call_count,
        )
        return self._settlement

    def settle_cancelled(self, reason: str = "cancelled") -> RoundSettlement:
        """取消结算：幂等保留首个终态，绝不覆盖已完成或先发生的终态。"""
        if self._settlement is not None:
            return self._settlement
        self._settlement = RoundSettlement(
            outcome="cancelled",
            tool_call_count=self.tool_call_count,
            error_code="CANCELLED",
            reason=reason,
        )
        return self._settlement

    def settle_failed(
        self,
        *,
        error_code: str | None = None,
        reason: str | None = None,
    ) -> RoundSettlement:
        """失败结算：幂等保留首个终态，绝不覆盖已完成或先发生的终态。"""
        if self._settlement is not None:
            return self._settlement
        self._settlement = RoundSettlement(
            outcome="failed",
            tool_call_count=self.tool_call_count,
            error_code=error_code,
            reason=reason,
        )
        return self._settlement
