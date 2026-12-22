"""任务活动状态内核：阶段、计时与单行状态文本。

这里只做纯状态与纯文本格式化，不碰终端，也不依赖 agent / render / llm。
行模式渲染器、未来的 TUI 状态栏都可以复用同一份状态快照：

- `StatusPhase`：当前在等什么或在做什么；
- `StatusTracker`：单调时钟计时，审批等待期间暂停并排除出耗时；
- `format_elapsed` / `format_status_line`：把快照变成纯文本。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

# 每帧一个字符；10 Hz 刷新时刚好轮转一圈
SPINNER_UNICODE = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNER_ASCII = "|/-\\"


class StatusPhase(StrEnum):
    """任务活动阶段（展示派生状态，不写入会话）。"""

    IDLE = "idle"
    THINKING = "thinking"  # 请求已发出，尚未输出可见正文
    RESPONDING = "responding"  # 正在输出正文文本
    TOOL_RUNNING = "tool_running"  # 工具执行中
    AWAITING_APPROVAL = "awaiting_approval"  # 阻塞在用户审批（暂停计时与动画）
    COMPACTING = "compacting"  # 压缩上下文
    EVALUATING = "evaluating"  # 评估长任务目标


_PHASE_LABELS = {
    StatusPhase.THINKING: "思考中",
    StatusPhase.RESPONDING: "生成中",
    StatusPhase.TOOL_RUNNING: "调用工具",
    StatusPhase.AWAITING_APPROVAL: "等待审批",
    StatusPhase.COMPACTING: "压缩上下文",
    StatusPhase.EVALUATING: "评估目标",
    StatusPhase.IDLE: "空闲",
}

# 只有这些阶段会在标签后附加 detail（工具名）
_DETAIL_PHASES = frozenset({StatusPhase.TOOL_RUNNING, StatusPhase.AWAITING_APPROVAL})


def spinner_glyph(frame: int, *, unicode: bool = True) -> str:
    """按帧号取 spinner 字符；不支持的终端用 ASCII 帧。"""
    frames = SPINNER_UNICODE if unicode else SPINNER_ASCII
    return frames[frame % len(frames)]


def phase_label(phase: StatusPhase, detail: str = "") -> str:
    """阶段标签：工具阶段附带工具名，思考中附带思考过程的最新一行，其余只用固定文案。"""
    label = _PHASE_LABELS[phase]
    if phase in _DETAIL_PHASES and detail:
        return f"{label} {detail}"
    if phase is StatusPhase.THINKING and detail:  # 推理模型思考过程的最新一行
        return f"{label} · 💭 {detail}"
    return label


def format_elapsed(seconds: float, *, precise: bool = False) -> str:
    """把秒数格式化为耗时文本。

    - 运行中 `precise=False`：`3s`（整数秒，避免每秒刷新抖动）；
    - 结束汇总 `precise=True`：`<60s` 保留一位小数（`4.2s`）；`>=60s` 统一 `1m05s`，
      `>=1h` 统一 `1h02m`。
    """
    if seconds < 0:
        seconds = 0.0
    if precise and seconds < 59.95:
        return f"{seconds:.1f}s"
    total = round(seconds) if precise else int(seconds)
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, mins = divmod(minutes, 60)
    return f"{hours}h{mins:02d}m"


def format_status_line(
    snapshot: StatusSnapshot,
    *,
    frame: int = 0,
    unicode: bool = True,
    width: int | None = None,
) -> str:
    """把一个状态快照格式化成单行忙碌行纯文本（不含颜色与光标控制）。"""
    if not snapshot.active or snapshot.phase is StatusPhase.IDLE:
        return ""
    spinner = spinner_glyph(frame, unicode=unicode)
    label = phase_label(snapshot.phase, snapshot.detail)
    text = (
        f"{spinner} {label} {format_elapsed(snapshot.phase_elapsed)}"
        f" · 本轮 {format_elapsed(snapshot.turn_elapsed)} · Ctrl-C 取消"
    )
    if width is not None:
        if width <= 0:
            return ""
        if len(text) > width:
            text = text[: max(0, width - 1)] + "…"
    return text


@dataclass(frozen=True)
class StatusSnapshot:
    """某一时刻的状态快照；冻结对象可在渲染线程安全读取。"""

    phase: StatusPhase = StatusPhase.IDLE
    detail: str = ""
    turn_elapsed: float = 0.0  # 本轮主动耗时（排除审批等待）
    phase_elapsed: float = 0.0  # 当前阶段耗时（排除审批等待）
    active: bool = False  # 是否处于一个正在运行的回合


class StatusTracker:
    """状态迁移与计时；写入在主事件循环，读取可来自渲染线程。

    耗时用单调时钟现算，不靠业务代码累加秒数；审批等待期间调用方进入
    `AWAITING_APPROVAL`，时钟暂停，离开该阶段后继续，审批等待不计入耗时。
    """

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._phase = StatusPhase.IDLE
        self._detail = ""
        self._active = False
        self._turn_started = 0.0
        self._phase_started = 0.0  # 阶段开始时已经走过的主动耗时
        self._paused_at: float | None = None  # 进入审批等待时的墙钟时间
        self._paused_total = 0.0  # 累计被暂停的墙钟时间
        self._final_elapsed = 0.0  # 结束后保留的最终主动耗时

    @property
    def active(self) -> bool:
        """当前是否处于运行中的回合。"""
        return self._active

    def begin_turn(self) -> None:
        """开始一轮用户任务：重置计时并进入“思考中”。"""
        now = self._now()
        self._active = True
        self._phase = StatusPhase.THINKING
        self._detail = ""
        self._turn_started = now
        self._phase_started = 0.0
        self._paused_at = None
        self._paused_total = 0.0
        self._final_elapsed = 0.0

    def enter(self, phase: StatusPhase, detail: str = "") -> None:
        """切换到指定阶段；回合未开始或已结束时忽略。"""
        if not self._active or phase is StatusPhase.IDLE:
            return
        now = self._now()

        if phase is StatusPhase.AWAITING_APPROVAL:
            if self._phase is not phase:
                self._phase = phase
                self._detail = detail
                self._phase_started = self._active_elapsed(now)
            else:
                self._detail = detail
            if self._paused_at is None:
                self._paused_at = now
            return

        # 任何非审批阶段都表示离开审批等待，继续计时
        if self._paused_at is not None:
            self._paused_total += max(0.0, now - self._paused_at)
            self._paused_at = None

        if phase is self._phase:
            if detail == self._detail:
                return  # 同阶段同细节：不重置阶段时钟
            self._detail = detail
            if phase is StatusPhase.TOOL_RUNNING:
                # 换了一个工具：工具阶段重新计时
                self._phase_started = self._active_elapsed(now)
            return

        self._phase = phase
        self._detail = detail
        self._phase_started = self._active_elapsed(now)

    def finish(self) -> float:
        """结束当前回合，冻结最终主动耗时并回到空闲；返回最终耗时。"""
        if self._active:
            self._final_elapsed = self._active_elapsed(self._now())
        self._active = False
        self._phase = StatusPhase.IDLE
        self._detail = ""
        self._phase_started = 0.0
        self._paused_at = None
        self._paused_total = 0.0
        return self._final_elapsed

    def snapshot(self, now: float | None = None) -> StatusSnapshot:
        """取当前状态快照；`now` 可传入渲染帧时间避免重复取钟。"""
        if not self._active:
            return StatusSnapshot(
                phase=StatusPhase.IDLE,
                detail="",
                turn_elapsed=self._final_elapsed,
                phase_elapsed=0.0,
                active=False,
            )
        current = self._now() if now is None else now
        elapsed = self._active_elapsed(current)
        return StatusSnapshot(
            phase=self._phase,
            detail=self._detail,
            turn_elapsed=elapsed,
            phase_elapsed=max(0.0, elapsed - self._phase_started),
            active=True,
        )

    def _active_elapsed(self, now: float) -> float:
        """主动耗时 = 墙钟 - 累计暂停 - 当前正在暂停的时间。"""
        if not self._active:
            return self._final_elapsed
        elapsed = now - self._turn_started - self._paused_total
        if self._paused_at is not None:
            elapsed -= max(0.0, now - self._paused_at)
        return max(0.0, elapsed)
