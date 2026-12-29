"""长任务阶段性进度提醒与止损状态机（设计 0043 A06 / §9.4）。

硬约束：
- 零额外 LLM 调用：纯确定性状态投影；
- 不强制中止或覆盖用户执行控制：仅在连续无实质推进或多次自动压缩后产出轻量提醒；
- 写操作、新验证证据或用户新指示到达时自动重置无进展计数，避免误打断。
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any, Literal

NoticeAction = Literal["summarize_checkpoint", "confirm_direction", "delegate_readonly_branch"]


@dataclass(frozen=True)
class ProgressNotice:
    """轻量阶段进度提醒（供前端/TUI/模型温和提示，不触发额外模型请求）。"""

    reason: str
    suggested_action: NoticeAction
    readonly_steps_without_progress: int
    compaction_count: int
    elapsed_seconds: float
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "suggested_action": self.suggested_action,
            "readonly_steps_without_progress": self.readonly_steps_without_progress,
            "compaction_count": self.compaction_count,
            "elapsed_seconds": round(self.elapsed_seconds, 2),
            "message": self.message,
        }


class LongTaskProgressTracker:
    """单回合/单会话的确定性长任务进展追踪器。"""

    def __init__(
        self,
        *,
        readonly_step_threshold: int = 8,
        compaction_churn_threshold: int = 2,
        elapsed_seconds_threshold: float = 180.0,
        cooldown_steps: int = 6,
    ) -> None:
        self.readonly_step_threshold = max(2, int(readonly_step_threshold))
        self.compaction_churn_threshold = max(1, int(compaction_churn_threshold))
        self.elapsed_seconds_threshold = max(10.0, float(elapsed_seconds_threshold))
        self.cooldown_steps = max(1, int(cooldown_steps))

        self.readonly_steps_without_progress = 0
        self.compaction_count = 0
        self._steps_since_last_notice = self.cooldown_steps
        self._total_steps = 0
        self._started = time.monotonic()
        self._seen_evidence: set[str] = set()

    def reset_progress(self) -> None:
        """收到用户新方向、写入变更或新验证通过时重置无进展计数。"""
        self.readonly_steps_without_progress = 0
        self.compaction_count = 0
        self._seen_evidence.clear()

    def observe_evidence(self, name: str, output: str) -> bool:
        """Bounded distinct result fingerprints, no raw content in progress state/telemetry."""
        if not output.strip():
            return False
        key = hashlib.sha256((name + "\0" + output).encode("utf-8", errors="replace")).hexdigest()
        if key in self._seen_evidence:
            return False
        if len(self._seen_evidence) >= 1024:
            # Overflow is uncertain; do not claim a stalled read.
            return True
        self._seen_evidence.add(key)
        return True

    def elapsed_seconds(self) -> float:
        return max(0.0, time.monotonic() - self._started)

    def record_compaction(self) -> None:
        self.compaction_count += 1

    def record_step(
        self,
        *,
        is_readonly: bool,
        made_material_progress: bool = False,
        elapsed_seconds: float = 0.0,
    ) -> ProgressNotice | None:
        """记录一个已结算步骤并在越过阈值且冷却结束时返回提醒（否则返回 None）。"""
        self._total_steps += 1
        self._steps_since_last_notice += 1

        if made_material_progress or not is_readonly:
            self.readonly_steps_without_progress = 0
            self.compaction_count = 0
            return None

        self.readonly_steps_without_progress += 1

        if self._steps_since_last_notice < self.cooldown_steps:
            return None

        if self.compaction_count >= self.compaction_churn_threshold:
            self._steps_since_last_notice = 0
            return ProgressNotice(
                reason="compaction_churn",
                suggested_action="delegate_readonly_branch",
                readonly_steps_without_progress=self.readonly_steps_without_progress,
                compaction_count=self.compaction_count,
                elapsed_seconds=elapsed_seconds,
                message=(
                    f"自最近有效推进以来已自动压缩 {self.compaction_count} 次且连续 "
                    f"{self.readonly_steps_without_progress} 步为只读排查，"
                    "建议阶段性汇报已证实结论，或拆出只读子分支隔离排查。"
                ),
            )

        if self.readonly_steps_without_progress >= self.readonly_step_threshold:
            self._steps_since_last_notice = 0
            action: NoticeAction = (
                "confirm_direction"
                if elapsed_seconds >= self.elapsed_seconds_threshold
                else "summarize_checkpoint"
            )
            return ProgressNotice(
                reason="readonly_stall",
                suggested_action=action,
                readonly_steps_without_progress=self.readonly_steps_without_progress,
                compaction_count=self.compaction_count,
                elapsed_seconds=elapsed_seconds,
                message=(
                    f"已连续 {self.readonly_steps_without_progress} 步只读探索且尚无实质进展，"
                    "建议先向用户同步阶段结论并确认下一步方向。"
                ),
            )

        return None
