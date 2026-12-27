"""设计 0030 §4 P0-1：分支预算纯状态机（可注入时钟）。

阈值按原始有效预算 B 的 50% / 75% / 90% 各触发一次；续期只允许一次、至多 600 秒，
且受独立硬上限 H 约束。状态机本身不执行取消或续期副作用，由调用方按 ``decision`` 与
策略模式（off/observe/enforce）决定是否落地。
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

BUDGET_THRESHOLDS: tuple[tuple[str, float], ...] = (
    ("50", 0.50),
    ("75", 0.75),
    ("90", 0.90),
)
MAX_EXTENSION_MS = 600_000
POLICY_VERSION = 1


@dataclass(frozen=True)
class BudgetAction:
    """一次阈值触发产生的事件与决策。"""

    threshold: str  # "50" / "75" / "90" / "renewal_10" / "expired"
    elapsed_ms: int
    remaining_ms: int
    phase: str
    decision: str
    extension_ms: int = 0
    evidence_refs: tuple[str, ...] = ()

    def event_payload(self, run_id: str, *, policy_version: int = POLICY_VERSION) -> dict[str, Any]:
        """``branch/budget_checked`` 的完整字段。"""
        return {
            "run_id": run_id,
            "threshold": self.threshold,
            "elapsed_ms": self.elapsed_ms,
            "remaining_ms": self.remaining_ms,
            "phase": self.phase,
            "evidence_refs": list(self.evidence_refs),
            "decision": self.decision,
            "extension_ms": self.extension_ms,
            "policy_version": policy_version,
        }


@dataclass
class BudgetSupervisor:
    """分支运行预算监督器：单调时钟秒 + 绝对截止点驱动，跨多个阈值不丢触发。"""

    budget_ms: int
    hard_cap_ms: int | None = None
    mode: str = "observe"  # off / observe / enforce
    extension_enabled: bool = False
    extension_ms: int = MAX_EXTENSION_MS
    clock: Callable[[], float] = time.monotonic
    policy_version: int = POLICY_VERSION
    started_mono: float = field(init=False)
    deadline_mono: float = field(init=False)
    hard_deadline_mono: float = field(init=False)
    extension_used: bool = field(init=False, default=False)
    applied_extension_ms: int = field(init=False, default=0)
    wrap_up_mono: float | None = field(init=False, default=None)
    has_progress: bool = field(init=False, default=False)
    no_progress_intervals: int = field(init=False, default=0)
    last_progress_digest: str | None = field(init=False, default=None)
    last_evidence: dict[str, Any] | None = field(init=False, default=None)
    fired: set[str] = field(init=False, default_factory=set)
    extension_ceiling_ms: int = field(init=False, default=0)

    def __post_init__(self) -> None:
        self.budget_ms = max(1, int(self.budget_ms))
        cap = self.budget_ms if self.hard_cap_ms is None else int(self.hard_cap_ms)
        # 即使配置给出更高上限，单次续期也至多 600 秒
        bounded = min(max(cap, self.budget_ms), self.budget_ms + MAX_EXTENSION_MS)
        self.hard_cap_ms = max(self.budget_ms, bounded)
        self.extension_ceiling_ms = max(
            0,
            min(int(self.extension_ms), MAX_EXTENSION_MS, self.hard_cap_ms - self.budget_ms),
        )
        self.extension_enabled = bool(self.extension_enabled) and self.extension_ceiling_ms > 0
        self.started_mono = float(self.clock())
        self.deadline_mono = self.started_mono + self.budget_ms / 1000.0
        self.hard_deadline_mono = self.started_mono + self.hard_cap_ms / 1000.0

    # ---- 只读状态 ------------------------------------------------------------

    def _now(self, now: float | None) -> float:
        return float(self.clock()) if now is None else float(now)

    def elapsed_ms(self, now: float | None = None) -> int:
        return max(0, round((self._now(now) - self.started_mono) * 1000))

    def remaining_ms(self, now: float | None = None) -> int:
        return max(0, round((self.deadline_mono - self._now(now)) * 1000))

    def remaining_seconds(self, now: float | None = None) -> float:
        return max(0.0, self.deadline_mono - self._now(now))

    def is_expired(self, now: float | None = None) -> bool:
        return self._now(now) >= self.deadline_mono

    def can_renew(self, now: float | None = None) -> bool:
        """是否满足单次续期条件：未用过、显式允许、有进展、仍低于硬上限。"""
        current = self._now(now)
        if self.extension_used or not self.extension_enabled:
            return False
        if current >= self.hard_deadline_mono:
            return False
        return self.has_progress and self.no_progress_intervals < 2

    # ---- 进度快照 ------------------------------------------------------------

    def observe_progress(self, evidence: dict[str, Any] | None) -> bool:
        """记录进度快照（文件变化/验证变化/新失败签名/确认事实），重复内容不算进展。"""
        data = dict(evidence or {})
        digest = hashlib.sha256(
            json.dumps(data, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()
        self.last_evidence = data
        if self.last_progress_digest is None:
            self.last_progress_digest = digest
            # 初始快照作为基线；只有非空证据才算有进展
            self.has_progress = bool(data)
            return self.has_progress
        if digest != self.last_progress_digest:
            self.last_progress_digest = digest
            self.no_progress_intervals = 0
            self.has_progress = True
            return True
        self.no_progress_intervals += 1
        return False

    # ---- 阈值推进 ------------------------------------------------------------

    def _register_wrap_up(self, now: float) -> None:
        if self.applied_extension_ms <= 0:
            return
        self.wrap_up_mono = self.deadline_mono - (self.applied_extension_ms / 1000.0) * 0.1

    def _apply_renewal(self, now: float) -> int:
        room = max(0, round((self.hard_deadline_mono - self.deadline_mono) * 1000))
        ext = min(self.extension_ceiling_ms, room)
        if ext <= 0:
            return 0
        new_deadline = min(self.deadline_mono + ext / 1000.0, self.hard_deadline_mono)
        applied = max(0, round((new_deadline - self.deadline_mono) * 1000))
        if applied <= 0:
            return 0
        self.deadline_mono = new_deadline
        self.extension_used = True
        self.applied_extension_ms = applied
        self._register_wrap_up(now)
        return applied

    def tick(
        self,
        now: float | None = None,
        *,
        phase: str = "running",
        evidence: dict[str, Any] | None = None,
    ) -> list[BudgetAction]:
        """推进到当前时刻，返回本次新触发的全部阈值动作（可能跨过多个阈值）。"""
        current = self._now(now)
        if evidence is not None:
            self.observe_progress(evidence)
        actions: list[BudgetAction] = []
        for label, frac in BUDGET_THRESHOLDS:
            if label in self.fired:
                continue
            threshold_mono = self.started_mono + (self.budget_ms / 1000.0) * frac
            if current < threshold_mono:
                continue
            self.fired.add(label)
            decision = "snapshot"
            extension = 0
            if label == "75":
                decision = (
                    "handoff_suggest" if self.no_progress_intervals >= 2 else "converge_hint"
                )
            elif label == "90":
                if self.can_renew(current):
                    if self.mode == "enforce":
                        extension = self._apply_renewal(current)
                        decision = "renew" if extension > 0 else "handoff"
                    else:
                        decision = "renew_observe"
                else:
                    decision = "handoff"
            actions.append(
                BudgetAction(
                    threshold=label,
                    elapsed_ms=max(0, round((current - self.started_mono) * 1000)),
                    remaining_ms=max(0, round((self.deadline_mono - current) * 1000)),
                    phase=phase,
                    decision=decision,
                    extension_ms=extension,
                    evidence_refs=self._evidence_refs(),
                )
            )
        if (
            self.wrap_up_mono is not None
            and "renewal_10" not in self.fired
            and current >= self.wrap_up_mono
        ):
            self.fired.add("renewal_10")
            actions.append(
                BudgetAction(
                    threshold="renewal_10",
                    elapsed_ms=max(0, round((current - self.started_mono) * 1000)),
                    remaining_ms=max(0, round((self.deadline_mono - current) * 1000)),
                    phase=phase,
                    decision="wrap_up",
                    extension_ms=0,
                    evidence_refs=self._evidence_refs(),
                )
            )
        if current >= self.deadline_mono and "expired" not in self.fired:
            self.fired.add("expired")
            actions.append(
                BudgetAction(
                    threshold="expired",
                    elapsed_ms=max(0, round((current - self.started_mono) * 1000)),
                    remaining_ms=0,
                    phase=phase,
                    decision="expire",
                    extension_ms=0,
                    evidence_refs=self._evidence_refs(),
                )
            )
        return actions

    def _evidence_refs(self) -> tuple[str, ...]:
        if self.last_progress_digest is None:
            return ()
        return (f"progress:{self.last_progress_digest[:12]}",)

    def next_wake_seconds(self, now: float | None = None) -> float:
        """距离下一个未触发阈值或截止点的秒数（用于监督器定时器）。"""
        current = self._now(now)
        points: list[float] = [self.deadline_mono]
        for label, frac in BUDGET_THRESHOLDS:
            if label not in self.fired:
                points.append(self.started_mono + (self.budget_ms / 1000.0) * frac)
        if self.wrap_up_mono is not None and "renewal_10" not in self.fired:
            points.append(self.wrap_up_mono)
        return max(0.0, min(points) - current)
