"""任务活动状态内核测试：阶段迁移、计时口径、审批暂停与文本格式化。"""

from __future__ import annotations

from xsgent.status import (
    StatusPhase,
    StatusTracker,
    format_elapsed,
    format_status_line,
    phase_label,
)


class _Clock:
    """可手动推进的假单调时钟。"""

    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def test_phase_transitions_and_clocks() -> None:
    """阶段耗时在阶段切换时重置，总耗时跨阶段累加；同阶段换 detail 不重置。"""
    clock = _Clock()
    tracker = StatusTracker(now=clock)

    idle = tracker.snapshot()
    assert idle.phase is StatusPhase.IDLE
    assert idle.active is False

    tracker.begin_turn()
    snapshot = tracker.snapshot()
    assert snapshot.active is True
    assert snapshot.phase is StatusPhase.THINKING
    assert snapshot.turn_elapsed == 0.0
    assert snapshot.phase_elapsed == 0.0

    clock.advance(3)
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 3.0
    assert snapshot.phase_elapsed == 3.0

    tracker.enter(StatusPhase.RESPONDING)
    clock.advance(2)
    snapshot = tracker.snapshot()
    assert snapshot.phase is StatusPhase.RESPONDING
    assert snapshot.turn_elapsed == 5.0
    assert snapshot.phase_elapsed == 2.0

    tracker.enter(StatusPhase.TOOL_RUNNING, "read_file")
    clock.advance(1)
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 6.0
    assert snapshot.phase_elapsed == 1.0

    # 同是工具阶段但换了工具：阶段计时从新工具开始
    tracker.enter(StatusPhase.TOOL_RUNNING, "write_file")
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 6.0
    assert snapshot.phase_elapsed == 0.0
    clock.advance(2)
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 8.0
    assert snapshot.phase_elapsed == 2.0

    # 非工具阶段的 detail 变化不重置阶段计时
    tracker.enter(StatusPhase.THINKING, "第 2 轮")
    clock.advance(1)
    tracker.enter(StatusPhase.THINKING, "第 3 轮")
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 9.0
    assert snapshot.phase_elapsed == 1.0

    assert tracker.finish() == 9.0
    finished = tracker.snapshot()
    assert finished.active is False
    assert finished.phase is StatusPhase.IDLE
    assert finished.turn_elapsed == 9.0
    assert finished.phase_elapsed == 0.0

    # 结束后的迟到事件与再次 finish 都不改变结果
    tracker.enter(StatusPhase.THINKING)
    assert tracker.snapshot().phase is StatusPhase.IDLE
    assert tracker.finish() == 9.0


def test_approval_pause_is_excluded_from_elapsed() -> None:
    """审批等待期间总耗时和阶段耗时都冻结，离开审批后继续。"""
    clock = _Clock()
    tracker = StatusTracker(now=clock)
    tracker.begin_turn()
    clock.advance(1)
    tracker.enter(StatusPhase.TOOL_RUNNING, "write_file")
    clock.advance(1)

    tracker.enter(StatusPhase.AWAITING_APPROVAL, "write_file")
    clock.advance(30)  # 用户在审批提示前思考 30 秒
    snapshot = tracker.snapshot()
    assert snapshot.phase is StatusPhase.AWAITING_APPROVAL
    assert snapshot.turn_elapsed == 2.0  # 等待审批不计入
    assert snapshot.phase_elapsed == 0.0

    tracker.enter(StatusPhase.TOOL_RUNNING, "write_file")
    snapshot = tracker.snapshot()
    assert snapshot.phase is StatusPhase.TOOL_RUNNING
    assert snapshot.turn_elapsed == 2.0
    assert snapshot.phase_elapsed == 0.0
    clock.advance(1)
    snapshot = tracker.snapshot()
    assert snapshot.turn_elapsed == 3.0
    assert snapshot.phase_elapsed == 1.0
    assert tracker.finish() == 3.0


def test_format_elapsed_variants() -> None:
    """运行中用整数秒，结束汇总在分钟以下保留一位小数。"""
    assert format_elapsed(0) == "0s"
    assert format_elapsed(3.9) == "3s"
    assert format_elapsed(3.94, precise=True) == "3.9s"
    assert format_elapsed(0.04, precise=True) == "0.0s"
    assert format_elapsed(59.96, precise=True) == "1m00s"
    assert format_elapsed(65) == "1m05s"
    assert format_elapsed(3599, precise=True) == "59m59s"
    assert format_elapsed(3600) == "1h00m"
    assert format_elapsed(3725) == "1h02m"
    assert format_elapsed(-5) == "0s"


def test_phase_labels() -> None:
    """工具与审批阶段带工具名，其余阶段只用固定文案。"""
    assert phase_label(StatusPhase.THINKING) == "思考中"
    assert phase_label(StatusPhase.RESPONDING) == "生成中"
    assert phase_label(StatusPhase.TOOL_RUNNING, "run_command") == "调用工具 run_command"
    assert phase_label(StatusPhase.TOOL_RUNNING) == "调用工具"
    assert phase_label(StatusPhase.AWAITING_APPROVAL, "write_file") == "等待审批 write_file"
    assert phase_label(StatusPhase.COMPACTING, "忽略") == "压缩上下文"
    assert phase_label(StatusPhase.EVALUATING) == "评估目标"


def test_format_status_line_phases_and_truncation() -> None:
    """单行忙碌行包含 spinner、阶段词、阶段耗时、本轮耗时与中断提示。"""
    clock = _Clock()
    tracker = StatusTracker(now=clock)
    tracker.begin_turn()
    clock.advance(3)
    snapshot = tracker.snapshot()
    assert format_status_line(snapshot, frame=0) == (
        "⠋ 思考中 3s · 本轮 3s · Ctrl-C 取消"
    )
    assert format_status_line(snapshot, frame=1, unicode=False) == (
        "/ 思考中 3s · 本轮 3s · Ctrl-C 取消"
    )

    tracker.enter(StatusPhase.TOOL_RUNNING, "run_command")
    clock.advance(2)
    snapshot = tracker.snapshot()
    assert format_status_line(snapshot, frame=2) == (
        "⠹ 调用工具 run_command 2s · 本轮 5s · Ctrl-C 取消"
    )

    tracker.enter(StatusPhase.COMPACTING)
    clock.advance(1)
    assert format_status_line(tracker.snapshot(), frame=0) == (
        "⠋ 压缩上下文 1s · 本轮 6s · Ctrl-C 取消"
    )

    tracker.enter(StatusPhase.EVALUATING)
    clock.advance(1)
    snapshot = tracker.snapshot()
    assert format_status_line(snapshot, frame=0) == (
        "⠋ 评估目标 1s · 本轮 7s · Ctrl-C 取消"
    )

    truncated = format_status_line(snapshot, width=10)
    assert len(truncated) == 10
    assert truncated.endswith("…")
    assert format_status_line(snapshot, width=0) == ""

    tracker.finish()
    assert format_status_line(tracker.snapshot(), frame=0) == ""
