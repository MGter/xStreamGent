"""设计 0030 §3.1/§4 P0-5：run 身份、单次终止记录与父子关联。

run_id 标识一次分支激活（驻留唤醒生成新值）；同一条 run 只允许第一个终止控制事件胜出，
后续清理不得覆盖原因。本模块属 L1 内核，只依赖标准库，供引擎、Agent 循环与审计共用。
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from typing import Any

from xsgent.agent.branch.models import now_iso

CANCEL_REASONS: frozenset[str] = frozenset(
    {
        "user_stop",
        "parent_cancelled",
        "branch_stop",
        "timeout",
        "shutdown",
        "hard_steer",
        "unknown",
    }
)
CANCEL_SOURCES: frozenset[str] = frozenset(
    {
        "user",
        "parent",
        "branch_engine",
        "timeout",
        "shutdown",
        "hard_steer",
        "system",
        "unknown",
    }
)
POLICY_VERSION = 1

# 这些终止原因来自控制方，优先级在后续清理写入 unknown 等泛化原因时不被覆盖
_TERMINAL_PRIORITY: dict[str, int] = {
    "user_stop": 5,
    "parent_cancelled": 4,
    "branch_stop": 5,
    "timeout": 5,
    "shutdown": 4,
    "hard_steer": 4,
    "unknown": 0,
}


def new_run_id() -> str:
    """生成一次分支激活的 run_id。"""
    return f"run-{secrets.token_hex(6)}"


def new_event_id() -> str:
    """生成事件去重键 (session_id, event_id) 的 event_id 部分。"""
    return f"ev-{secrets.token_hex(8)}"


def normalize_cancel_reason(reason: object) -> str:
    """把取消原因归一化为受控枚举；未知值不猜测，统一记为 unknown。"""
    text = str(reason or "").strip().lower()
    return text if text in CANCEL_REASONS else "unknown"


def normalize_cancel_source(source: object) -> str:
    """把取消发起方归一化为受控枚举。"""
    text = str(source or "").strip().lower()
    return text if text in CANCEL_SOURCES else "unknown"


@dataclass
class RunTrace:
    """一次分支激活的身份与终止状态（首个控制事件胜出）。"""

    run_id: str
    branch_id: str
    parent_turn_id: str | None = None
    child_id: str | None = None
    worktree_id: str | None = None
    base_commit: str | None = None
    effective_budget_ms: int | None = None
    hard_cap_ms: int | None = None
    policy_version: int = POLICY_VERSION
    parent_run_id: str | None = None
    started_at: str = field(default_factory=now_iso)
    started_mono: float = field(default_factory=time.monotonic)
    terminal: tuple[str, str] | None = None
    conflicts: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def elapsed_ms(self, now_mono: float | None = None) -> int:
        now = time.monotonic() if now_mono is None else now_mono
        return max(0, int((now - self.started_mono) * 1000))

    def claim_terminal(self, reason: object, source: object) -> tuple[str, str]:
        """记录终止原因：第一个非泛化控制事件胜出，后续清理只能保留它。

        返回最终生效的 ``(reason, source)``；后到且不同的非 unknown 原因计一次冲突。
        """
        norm_reason = normalize_cancel_reason(reason)
        norm_source = normalize_cancel_source(source)
        if self.terminal is None:
            self.terminal = (norm_reason, norm_source)
            return self.terminal
        current_reason, current_source = self.terminal
        if (norm_reason, norm_source) == (current_reason, current_source):
            return self.terminal
        if norm_reason == "unknown":
            # 清理阶段写入的泛化 unknown 不得覆盖已确认的控制事件
            return self.terminal
        if _TERMINAL_PRIORITY.get(norm_reason, 1) > _TERMINAL_PRIORITY.get(current_reason, 0):
            self.conflicts += 1
            self.terminal = (norm_reason, norm_source)
            return self.terminal
        self.conflicts += 1
        return self.terminal

    def started_payload(self) -> dict[str, Any]:
        """``branch/run_started`` 的必填增量字段。"""
        return {
            "run_id": self.run_id,
            "branch_id": self.branch_id,
            "parent_turn_id": self.parent_turn_id,
            "child_id": self.child_id,
            "worktree_id": self.worktree_id,
            "base_commit": self.base_commit,
            "effective_budget_ms": self.effective_budget_ms,
            "hard_cap_ms": self.hard_cap_ms,
            "policy_version": self.policy_version,
            "parent_run_id": self.parent_run_id,
            "started_at": self.started_at,
        }
