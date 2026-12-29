"""工具批次结算器：追踪工具调用生命周期并在取消/异常时保证整批闭环。"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from xsgent.agent.output_filter import is_read_only_shell_command
from xsgent.agent.telemetry import ToolStatus

if TYPE_CHECKING:
    from xsgent.agent.tools import ToolRegistry
    from xsgent.llm import ToolCall

UNKNOWN_RESULT_MESSAGE = (
    "工具执行期间被中断。该操作可能已经产生实际效果，当前结果未知；"
    "请先检查目标状态，切勿盲目重复执行。"
)
CANCELLED_RESULT_MESSAGE = "工具执行已取消（只读操作未产生副作用）。"
ABORTED_RESULT_MESSAGE = "未执行：本批次工具调用已中止。"

# 已知纯只读内置工具名（无注册表时供崩溃恢复与保守结算使用）
_READ_ONLY_BUILTIN_TOOLS = frozenset(
    {
        "read_file",
        "grep",
        "glob",
        "list_dir",
        "outline",
        "read_symbol",
        "find_symbol",
        "calculate",
        "data_analyze",
        "sleep",
        "skill",
        "web_search",
        "web_fetch",
        "mcp_search_tools",
        "agent_list",
        "agent_status",
        "agent_logs",
        "branch_list",
        "branch_logs",
        "facts_read",
        "worktree_list",
        "worktree_status",
        "worktree_diff",
        "command_output",
        "result_read",
        "result_search",
    }
)

_TERMINAL_STATES = frozenset(
    {
        "succeeded",
        "failed",
        "denied",
        "cancelled",
        "aborted",
        "unknown",
    }
)


class ToolCallState(StrEnum):
    """单次工具调用的生命周期状态。"""

    PENDING = "pending"
    APPROVAL_PENDING = "approval_pending"
    ASK_PENDING = "ask_pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DENIED = "denied"
    CANCELLED = "cancelled"
    ABORTED = "aborted"
    UNKNOWN = "unknown"


def _parse_args_dict(arguments: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def tool_call_may_have_side_effects(
    name: str,
    arguments: str = "",
    registry: ToolRegistry | None = None,
) -> bool:
    """按工具名与原始参数 JSON 判断该调用是否可能产生副作用。

    无法明确判定为纯只读时一律保守返回 ``True``（宁可标 ``unknown``，绝不误判无副作用）。
    """
    tool = registry.get(name) if registry is not None else None
    # Dynamic command/schedule classifications are determined by arguments.
    # For all other registered tools, the actual registry contract is authoritative;
    # a replaced built-in name must not inherit its former read-only assumption.
    if tool is not None and name not in ("run_command", "schedule"):
        return not tool.read_only

    if name == "run_command":
        payload = _parse_args_dict(arguments)
        if payload is None:
            return True
        if payload.get("background") or payload.get("sandbox_permissions"):
            return True
        command = payload.get("command")
        if not isinstance(command, str):
            return True
        return not is_read_only_shell_command(command)

    if name == "schedule":
        payload = _parse_args_dict(arguments)
        if payload is None:
            return True
        return str(payload.get("action", "")).lower() != "list"

    return name not in _READ_ONLY_BUILTIN_TOOLS


def may_have_side_effects(call: ToolCall, registry: ToolRegistry | None = None) -> bool:
    """判断一次 ``ToolCall`` 是否可能产生副作用。"""
    return tool_call_may_have_side_effects(call.name, call.arguments, registry=registry)


def terminal_state_for_status(status: ToolStatus) -> ToolCallState:
    """执行终态与批次生命周期分开，但必须由同一结构化事实派生。"""
    if status in (ToolStatus.OK, ToolStatus.DEDUP_HIT):
        return ToolCallState.SUCCEEDED
    if status in (ToolStatus.DENIED, ToolStatus.BLOCKED):
        return ToolCallState.DENIED
    if status is ToolStatus.CANCELLED:
        return ToolCallState.CANCELLED
    if status is ToolStatus.UNKNOWN:
        return ToolCallState.UNKNOWN
    return ToolCallState.FAILED


def _infer_terminal_state(result: str) -> ToolCallState:
    """未显式指定终态时，按标准错误前缀推断结算状态。"""
    if result.startswith(
        (
            "错误：审批被拒绝",
            "错误：审批被取消",
            "错误：审批通道不可用",
            "错误：权限规则禁止",
            "错误：PreToolUse 钩子拦截",
        )
    ):
        return ToolCallState.DENIED
    if result.startswith("错误"):
        return ToolCallState.FAILED
    return ToolCallState.SUCCEEDED


class ToolBatchSettlement:
    """维护单条 assistant 回复内整批工具调用的状态与结算结果（保持原始顺序）。"""

    def __init__(
        self,
        calls: Sequence[ToolCall],
        registry: ToolRegistry | None = None,
        *, visible_read_ids: frozenset[str] = frozenset(), session_id: str | None = None,
    ) -> None:
        self._calls: list[ToolCall] = list(calls)
        self._registry = registry
        self._session_id = session_id
        self._states: list[ToolCallState] = [ToolCallState.PENDING for _ in self._calls]
        self._results: list[str | None] = [None for _ in self._calls]
        self._batch_ids: list[str] = ["" for _ in self._calls]
        self._visible_read_ids = visible_read_ids.difference(call.id for call in calls)

    def mark_approval_pending(self, index: int) -> None:
        """将尚未进入终态的调用标记为等待审批。"""
        if self._states[index].value not in _TERMINAL_STATES:
            self._states[index] = ToolCallState.APPROVAL_PENDING

    def mark_ask_pending(self, index: int) -> None:
        """将尚未进入终态的调用标记为等待用户回答。"""
        if self._states[index].value not in _TERMINAL_STATES:
            self._states[index] = ToolCallState.ASK_PENDING

    def mark_running(self, index: int, *, batch_id: str | None = None) -> None:
        """将尚未进入终态的调用标记为执行中。"""
        if self._states[index].value not in _TERMINAL_STATES:
            self._states[index] = ToolCallState.RUNNING
            if batch_id is not None:
                self._batch_ids[index] = batch_id

    def owns(self, session_id: str, index: int, call: ToolCall) -> bool:
        """Reject an inherited contextvar from an unrelated invocation."""
        return self._session_id == session_id and self._calls[index] is call

    def batch_id(self, index: int) -> str:
        return self._batch_ids[index]

    def has_visible_read(self, call_id: str) -> bool:
        return call_id in self._visible_read_ids

    def mark_finished(
        self,
        index: int,
        result: str,
        *,
        state: ToolCallState | None = None,
    ) -> None:
        """记录某条调用的真实结果与终态。"""
        if self._states[index].value in _TERMINAL_STATES:
            return
        self._results[index] = result
        self._states[index] = state if state is not None else _infer_terminal_state(result)

    def settle_cancelled(self) -> list[tuple[ToolCall, str, ToolCallState]]:
        """在取消或批次异常时为所有未完成调用生成明确结算结果（幂等）。

        - 已完成（``succeeded`` / ``failed`` / ``denied`` 等终态）完整保留原结果；
        - ``running`` 且可能产生副作用 -> ``unknown``；
        - ``running`` 且纯只读 -> ``cancelled``；
        - ``pending`` / ``approval_pending`` / ``ask_pending`` -> ``aborted``。
        """
        for idx, call in enumerate(self._calls):
            state = self._states[idx]
            if state.value in _TERMINAL_STATES:
                continue
            if state is ToolCallState.RUNNING:
                if may_have_side_effects(call, registry=self._registry):
                    self._states[idx] = ToolCallState.UNKNOWN
                    self._results[idx] = UNKNOWN_RESULT_MESSAGE
                else:
                    self._states[idx] = ToolCallState.CANCELLED
                    self._results[idx] = CANCELLED_RESULT_MESSAGE
            else:
                self._states[idx] = ToolCallState.ABORTED
                self._results[idx] = ABORTED_RESULT_MESSAGE
        return self.settled_results()

    def settled_results(self) -> list[tuple[ToolCall, str, ToolCallState]]:
        """按原始 ``calls`` 顺序返回 ``(call, result, state)`` 列表。"""
        return [
            (call, self._results[idx] or "", self._states[idx])
            for idx, call in enumerate(self._calls)
        ]

    def summary(self) -> dict[str, Any]:
        """生成可写入 ``tool/batch_settled`` 遥测事件的结构化摘要。"""
        counts = Counter(state.value for state in self._states)
        unknown_ids = [
            call.id
            for call, state in zip(self._calls, self._states, strict=True)
            if state is ToolCallState.UNKNOWN
        ]
        cancelled_ids = [
            call.id
            for call, state in zip(self._calls, self._states, strict=True)
            if state is ToolCallState.CANCELLED
        ]
        aborted_ids = [
            call.id
            for call, state in zip(self._calls, self._states, strict=True)
            if state is ToolCallState.ABORTED
        ]
        return {
            "total": len(self._calls),
            "by_state": dict(sorted(counts.items())),
            "unknown_call_ids": unknown_ids,
            "cancelled_call_ids": cancelled_ids,
            "aborted_call_ids": aborted_ids,
        }
