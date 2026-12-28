"""子系统 1（预算侧）：预算与思考调频控制器（BudgetController）。

统一管理回合内的工具失败连击、只读探索批次信号、双向自适应思考调频决策，
避免相关状态散落在主循环中。
"""

from __future__ import annotations

from xsgent.agent.effort_policy import choose_adaptive_effort
from xsgent.agent.kernel.contracts import EffortDecision, StepSignals


class BudgetController:
    """单回合预算信号跟踪与双向思考调频控制器（满足 BudgetControllerProtocol）。"""

    def __init__(self) -> None:
        self._last_tool_failed = False
        self._consecutive_tool_errors = 0
        self._last_tool_names: list[str] = []
        self._turn_prompt_chars = 0

    def reset_turn(self, *, prompt_chars: int = 0) -> None:
        self._last_tool_failed = False
        self._consecutive_tool_errors = 0
        self._last_tool_names = []
        self._turn_prompt_chars = max(0, int(prompt_chars))

    def record_tool_outcome(self, tool_name: str, *, failed: bool) -> None:
        self._last_tool_failed = failed
        if failed:
            self._consecutive_tool_errors += 1
        else:
            self._consecutive_tool_errors = 0
        self._last_tool_names = [*self._last_tool_names[-5:], tool_name]

    @property
    def last_tool_failed(self) -> bool:
        return self._last_tool_failed

    @property
    def consecutive_errors(self) -> int:
        return self._consecutive_tool_errors

    def build_step_signals(self, *, phase: str, step: int) -> StepSignals:
        return StepSignals(
            phase=phase,
            step=step,
            has_new_error=self._last_tool_failed,
            consecutive_errors=self._consecutive_tool_errors,
            last_tool_names=tuple(self._last_tool_names),
            prompt_chars=self._turn_prompt_chars,
        )

    def select_effort(
        self,
        base_effort: str | None,
        signals: StepSignals,
    ) -> EffortDecision:
        decision = choose_adaptive_effort(
            base_effort,
            phase=signals.phase,
            step=signals.step,
            has_new_error=signals.has_new_error,
            consecutive_errors=signals.consecutive_errors,
            constraints_complex=signals.constraints_complex,
            last_tool_names=signals.last_tool_names,
            prompt_chars=signals.prompt_chars,
        )
        return EffortDecision(
            chosen_effort=decision.get("chosen_effort"),
            base_effort=decision.get("base_effort", base_effort),
            direction=str(decision.get("direction") or "hold"),
            reason=str(decision.get("reason") or "base"),
            trigger=decision.get("trigger"),
        )
