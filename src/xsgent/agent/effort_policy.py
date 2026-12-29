"""设计 0030 P2-2：推理档位配对实验与无进展短提示（L1 纯策略）。

默认不启用；在固定任务集配对比较推理档位，先试定位与常规验证阶段；
遇到新错误或复杂约束才升档；连续 3 步无新证据先由程序检查是否等待、
重复失败或读同一范围，再给一次短提示；禁止每轮强制反思；质量下降立即回滚。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

EFFORT_LADDER: tuple[str, ...] = ("off", "low", "medium", "high", "xhigh")
EXPERIMENT_PHASES: tuple[str, ...] = ("locate", "verify")
NO_PROGRESS_STEP_THRESHOLD = 3
NO_PROGRESS_HINTS: dict[str, str] = {
    "waiting": "程序仍在等待中，请先查看任务状态，不要重复调用。",
    "repeated_failure": "连续失败且无新证据：先核对失败签名，再决定是否重试。",
    "same_range": "已重复读取相同范围：复用已有结果或换一个范围。",
}


def choose_effort(
    base_effort: str | None,
    *,
    phase: str,
    has_new_error: bool = False,
    constraints_complex: bool = False,
    candidate_effort: str | None = None,
) -> dict[str, Any]:
    """选择本轮思考档位，返回 chosen_effort 与 reason；只在实验相位调整。"""
    base = (base_effort or "").strip().lower() or "medium"
    if phase not in EXPERIMENT_PHASES:
        return {"chosen_effort": base_effort, "reason": "phase_not_in_experiment"}
    trigger = (
        "new_error_and_complex_constraints"
        if has_new_error and constraints_complex
        else (
            "new_error"
            if has_new_error
            else ("complex_constraints" if constraints_complex else None)
        )
    )
    if trigger is not None:
        if base in EFFORT_LADDER:
            idx = EFFORT_LADDER.index(base)
            chosen = EFFORT_LADDER[min(idx + 1, len(EFFORT_LADDER) - 1)]
        else:
            # 未知档位（如 auto）遇到明确触发时给高一档 medium，不强制每轮反思
            chosen = "medium"
        return {"chosen_effort": chosen, "reason": f"escalate:{trigger}", "trigger": trigger}
    candidate = (candidate_effort or "").strip().lower() or None
    if candidate and candidate in EFFORT_LADDER:
        if base in EFFORT_LADDER:
            target = EFFORT_LADDER.index(candidate)
            base_idx = EFFORT_LADDER.index(base)
            # 配对实验档位不得低于基准档
            chosen = EFFORT_LADDER[max(base_idx, target)]
        else:
            chosen = candidate
        return {"chosen_effort": chosen, "reason": "experiment_phase_candidate"}
    return {"chosen_effort": base_effort, "reason": "base"}


def choose_adaptive_effort(
    base_effort: str | None,
    *,
    phase: str,
    step: int = 0,
    has_new_error: bool = False,
    consecutive_errors: int = 0,
    constraints_complex: bool = False,
    last_tool_names: Sequence[str] = (),
    prompt_chars: int = 0,
) -> dict[str, Any]:
    """双向自适应思考档位：早期定位主动降档，连续错误或复杂约束逐步升档。

    该策略供 Kernel BudgetController 使用；主线仍可通过 choose_effort 保持旧语义。
    """
    del last_tool_names, prompt_chars
    base = (base_effort or "").strip().lower() or "medium"
    ladder = EFFORT_LADDER
    # Auto and vendor-specific levels have no verified relative ordering. In
    # particular, treating max/ultra/persistent as medium can downgrade verify.
    if base_effort is None or base not in ladder:
        return {
            "chosen_effort": base_effort,
            "base_effort": base_effort,
            "direction": "hold",
            "reason": "baseline_not_in_ladder",
            "trigger": None,
        }
    index = ladder.index(base)
    delta = 0
    reason = "hold"
    trigger: str | None = None
    if consecutive_errors > 0 or has_new_error or constraints_complex:
        bump = max(
            1,
            min(2, consecutive_errors),
            2 if constraints_complex and has_new_error else 1,
        )
        target = min(index + bump, len(ladder) - 1)
        delta = target - index
        reason = "escalate_errors_or_complexity"
        trigger = "new_error" if has_new_error else "consecutive_errors"
    elif phase == "locate" and step <= 1 and index >= ladder.index("high"):
        delta = -1
        reason = "early_locate_downgrade"
        trigger = "locate"
    chosen = ladder[index + delta]
    return {
        "chosen_effort": chosen,
        "base_effort": base_effort,
        "direction": "up" if delta > 0 else ("down" if delta < 0 else "hold"),
        "reason": reason,
        "trigger": trigger,
    }


class NoProgressHintPolicy:
    """连续 3 步无新证据时，先由程序判定等待/重复失败/同范围，再给一次短提示。"""

    def __init__(self, threshold: int = NO_PROGRESS_STEP_THRESHOLD) -> None:
        self._threshold = max(1, int(threshold))
        self._last_evidence: str | None = None
        self._streak = 0
        self._hinted = False

    def observe(
        self,
        evidence_key: str,
        *,
        waiting: bool = False,
        repeated_failure: bool = False,
        same_range: bool = False,
    ) -> dict[str, Any]:
        """观察一步证据；返回是否需要短提示与提示文本（每段无进展只提示一次）。"""
        if evidence_key != self._last_evidence:
            self._last_evidence = evidence_key
            self._streak = 1
            self._hinted = False
        else:
            self._streak += 1
        if self._hinted or self._streak < self._threshold:
            return {"hint": None, "steps_without_new_evidence": self._streak, "emitted": False}
        reason: str | None = None
        if waiting:
            reason = "waiting"
        elif repeated_failure:
            reason = "repeated_failure"
        elif same_range:
            reason = "same_range"
        if reason is None:
            return {
                "hint": None,
                "steps_without_new_evidence": self._streak,
                "emitted": False,
                "reason": "no_program_signal",
            }
        self._hinted = True
        return {
            "hint": NO_PROGRESS_HINTS[reason],
            "steps_without_new_evidence": self._streak,
            "emitted": True,
            "reason": reason,
        }

    def reset(self) -> None:
        self._last_evidence = None
        self._streak = 0
        self._hinted = False


def evaluate_paired_effort_experiment(
    samples: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """固定任务集配对比较：质量下降（候选通过数低于基准）立即回滚。"""
    by_task: dict[str, dict[str, Mapping[str, Any]]] = {}
    for sample in samples:
        if not isinstance(sample, Mapping):
            continue
        task_id = str(sample.get("task_id") or "").strip()
        mode = str(sample.get("mode") or sample.get("arm") or "").strip().lower()
        if not task_id or mode not in ("baseline", "candidate"):
            continue
        by_task.setdefault(task_id, {})[mode] = sample
    paired = [
        (task_id, pair)
        for task_id, pair in by_task.items()
        if "baseline" in pair and "candidate" in pair
    ]
    if not paired:
        return {
            "paired_tasks": 0,
            "rollback": False,
            "action": "insufficient_pairs",
            "note": "没有配对样本，不据此下结论也不回滚。",
        }
    baseline_passed = sum(1 for _, pair in paired if bool(pair["baseline"].get("quality_passed")))
    candidate_passed = sum(1 for _, pair in paired if bool(pair["candidate"].get("quality_passed")))
    regressions = [
        task_id
        for task_id, pair in paired
        if bool(pair["baseline"].get("quality_passed"))
        and not bool(pair["candidate"].get("quality_passed"))
    ]
    quality_delta = round((candidate_passed - baseline_passed) / len(paired), 4)
    rollback = candidate_passed < baseline_passed or bool(regressions)
    baseline_tokens = sum(int(pair["baseline"].get("tokens", 0) or 0) for _, pair in paired)
    candidate_tokens = sum(int(pair["candidate"].get("tokens", 0) or 0) for _, pair in paired)
    return {
        "paired_tasks": len(paired),
        "baseline_passed": baseline_passed,
        "candidate_passed": candidate_passed,
        "quality_delta": quality_delta,
        "regression_tasks": regressions,
        "baseline_tokens": baseline_tokens,
        "candidate_tokens": candidate_tokens,
        "rollback": rollback,
        "action": "rollback" if rollback else "continue_experiment",
        "note": (
            "候选档位出现质量下降，立即回滚到基准档位。"
            if rollback
            else "未观察到质量下降，可继续配对实验。"
        ),
        "token_delta": candidate_tokens - baseline_tokens,
    }


def label_distribution(labels: Sequence[str]) -> dict[str, int]:
    """辅助统计标签分布（用于实验报告）。"""
    counter = Counter(str(label) for label in labels)
    return {key: int(counter[key]) for key in sorted(counter)}
