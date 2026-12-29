"""按比例上下文窗口配额解析与估算校准（设计 0043 A04 / §9.5）。

作者决策与核心契约：
- 新增模型默认上下文额度为十进制 ``256,000`` Token（不覆盖旧用户已显式配置的值）；
- 有效窗口 ``C = min(W_user, W_provider)``（当提供方窗口已知时）；未知时以 ``W_user`` 为保守上限
  并显式标记 ``provider_limit_known=False``，绝不宣称已证实容量；
- 可用输入上限 ``I = min(provider_input_cap, C - output_reserve)``；
- 全部调优阈值（warning/auto_compact/keep_recent/early）按 ``C`` 的百分比计算，
  并做有限数值、区间单调性与固定前缀可行性检查，防止整数下溢或无解压缩忙循环；
- 估算器分层输出 raw/calibrated_display/conservative_budget 三档估算，
  消除工具 Schema 高估导致的提前压缩震荡，同时不放宽硬预算保护。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

DEFAULT_NEW_MODEL_CONTEXT_TOKENS = 256_000
LEGACY_DEFAULT_CONTEXT_TOKENS = 128_000
MIN_EFFECTIVE_WINDOW_TOKENS = 4_096
MIN_HYSTERESIS_GAP_TOKENS = 1_024
DEFAULT_MAX_KEEP_RECENT_PCT = 25.0


class ContextPolicyError(ValueError):
    """上下文窗口或比例策略非法时抛出。"""


@dataclass(frozen=True)
class ContextRatioProfile:
    """以有效窗口 ``C`` 为基数的百分比调优策略。"""

    warning_pct: float = 70.0
    auto_compact_pct: float = 80.0
    keep_recent_pct: float = 15.0
    max_keep_recent_pct: float = DEFAULT_MAX_KEEP_RECENT_PCT
    phase_early_pct: float | None = 35.0
    ordinary_early_pct: float | None = 50.0


@dataclass(frozen=True)
class ResolvedContextBudget:
    """解析后的确定性上下文窗口预算与触发阈值。"""

    configured_window: int
    provider_window: int | None
    provider_limit_known: bool
    effective_window: int
    output_reserve: int
    usable_input_cap: int
    fixed_prefix_tokens: int
    warning_tokens: int
    auto_compact_tokens: int
    keep_recent_tokens: int
    phase_early_tokens: int | None
    ordinary_early_tokens: int | None
    feasible: bool
    infeasible_reason: str | None
    clamped_to_provider: bool
    source: str
    definition_version: str = "context-policy-v2"

    def to_dict(self) -> dict[str, Any]:
        return {
            "definition_version": self.definition_version,
            "configured_window": self.configured_window,
            "provider_window": self.provider_window,
            "provider_limit_known": self.provider_limit_known,
            "effective_window": self.effective_window,
            "output_reserve": self.output_reserve,
            "usable_input_cap": self.usable_input_cap,
            "fixed_prefix_tokens": self.fixed_prefix_tokens,
            "warning_tokens": self.warning_tokens,
            "auto_compact_tokens": self.auto_compact_tokens,
            "keep_recent_tokens": self.keep_recent_tokens,
            "phase_early_tokens": self.phase_early_tokens,
            "ordinary_early_tokens": self.ordinary_early_tokens,
            "feasible": self.feasible,
            "infeasible_reason": self.infeasible_reason,
            "clamped_to_provider": self.clamped_to_provider,
            "source": self.source,
        }


def _check_finite_pct(name: str, val: float) -> float:
    if not isinstance(val, int | float) or isinstance(val, bool) or not math.isfinite(val):
        raise ContextPolicyError(f"{name} 必须是有限数值")
    if val < 0.0 or val > 100.0:
        raise ContextPolicyError(f"{name} 必须在 [0, 100] 区间内，当前为 {val}")
    return float(val)


def validate_ratio_profile(profile: ContextRatioProfile) -> None:
    """校验比例配置合法性与单调性。"""
    warn = _check_finite_pct("warning_pct", profile.warning_pct)
    auto = _check_finite_pct("auto_compact_pct", profile.auto_compact_pct)
    keep = _check_finite_pct("keep_recent_pct", profile.keep_recent_pct)
    max_keep = _check_finite_pct("max_keep_recent_pct", profile.max_keep_recent_pct)

    if warn > auto:
        raise ContextPolicyError(f"warning_pct ({warn}) 不能大于 auto_compact_pct ({auto})")
    if keep > max_keep:
        raise ContextPolicyError(
            f"keep_recent_pct ({keep}) 不能超过 max_keep_recent_pct ({max_keep})"
        )

    phase = (
        _check_finite_pct("phase_early_pct", profile.phase_early_pct)
        if profile.phase_early_pct is not None
        else None
    )
    ordinary = (
        _check_finite_pct("ordinary_early_pct", profile.ordinary_early_pct)
        if profile.ordinary_early_pct is not None
        else None
    )
    if phase is not None and ordinary is not None and phase > ordinary:
        raise ContextPolicyError(
            f"phase_early_pct ({phase}) 不能大于 ordinary_early_pct ({ordinary})"
        )
    if phase is not None and phase > auto:
        raise ContextPolicyError(f"phase_early_pct ({phase}) 不能大于 auto_compact_pct ({auto})")
    if ordinary is not None and ordinary > auto:
        raise ContextPolicyError(
            f"ordinary_early_pct ({ordinary}) 不能大于 auto_compact_pct ({auto})"
        )


def resolve_proportional_context_budget(
    *,
    configured_window: int | None = None,
    provider_window: int | None = None,
    provider_input_cap: int | None = None,
    output_reserve: int = 8_192,
    fixed_prefix_tokens: int = 0,
    ratio_profile: ContextRatioProfile | None = None,
    is_new_model: bool = True,
) -> ResolvedContextBudget:
    """基于有效窗口 ``C = min(W_user, W_provider)`` 按比例解析上下文配额。"""
    profile = ratio_profile if ratio_profile is not None else ContextRatioProfile()
    validate_ratio_profile(profile)

    if configured_window is not None:
        if (
            not isinstance(configured_window, int)
            or isinstance(configured_window, bool)
            or configured_window < MIN_EFFECTIVE_WINDOW_TOKENS
        ):
            raise ContextPolicyError(
                f"configured_window 必须为 >= {MIN_EFFECTIVE_WINDOW_TOKENS} 的整数"
            )
        w_user = configured_window
        source = "user_configured"
    else:
        w_user = DEFAULT_NEW_MODEL_CONTEXT_TOKENS if is_new_model else LEGACY_DEFAULT_CONTEXT_TOKENS
        source = "new_model_default_256k" if is_new_model else "legacy_default_128k"

    if provider_window is not None:
        if (
            not isinstance(provider_window, int)
            or isinstance(provider_window, bool)
            or provider_window < MIN_EFFECTIVE_WINDOW_TOKENS
        ):
            raise ContextPolicyError(
                f"provider_window 必须为 >= {MIN_EFFECTIVE_WINDOW_TOKENS} 的整数"
            )
        provider_known = True
        effective_c = min(w_user, provider_window)
        clamped = w_user > provider_window
    else:
        provider_known = False
        effective_c = w_user
        clamped = False

    if output_reserve < 0 or fixed_prefix_tokens < 0:
        raise ContextPolicyError("output_reserve 与 fixed_prefix_tokens 必须为非负整数")

    usable_after_output = max(0, effective_c - output_reserve)
    if provider_input_cap is not None:
        if provider_input_cap < 0:
            raise ContextPolicyError("provider_input_cap 必须为非负整数")
        usable_input_cap = min(provider_input_cap, usable_after_output)
    else:
        usable_input_cap = usable_after_output

    def _pct_tokens(pct: float) -> int:
        return math.floor(effective_c * (pct / 100.0))

    auto_compact_tokens = min(_pct_tokens(profile.auto_compact_pct), usable_input_cap)
    warning_tokens = min(_pct_tokens(profile.warning_pct), auto_compact_tokens)
    keep_recent_tokens = min(
        _pct_tokens(profile.keep_recent_pct),
        _pct_tokens(profile.max_keep_recent_pct),
        usable_input_cap,
    )
    phase_early_tokens = (
        min(_pct_tokens(profile.phase_early_pct), auto_compact_tokens)
        if profile.phase_early_pct is not None
        else None
    )
    ordinary_early_tokens = (
        min(_pct_tokens(profile.ordinary_early_pct), auto_compact_tokens)
        if profile.ordinary_early_pct is not None
        else None
    )

    feasible = True
    infeasible_reason: str | None = None
    if usable_input_cap <= 0:
        feasible = False
        infeasible_reason = "output_reserve_exceeds_window"
    elif fixed_prefix_tokens >= usable_input_cap:
        feasible = False
        infeasible_reason = "fixed_prefix_exceeds_usable_input_cap"
    elif auto_compact_tokens - fixed_prefix_tokens < MIN_HYSTERESIS_GAP_TOKENS:
        feasible = False
        infeasible_reason = "fixed_prefix_leaves_insufficient_compaction_headroom"

    return ResolvedContextBudget(
        configured_window=w_user,
        provider_window=provider_window,
        provider_limit_known=provider_known,
        effective_window=effective_c,
        output_reserve=output_reserve,
        usable_input_cap=usable_input_cap,
        fixed_prefix_tokens=fixed_prefix_tokens,
        warning_tokens=warning_tokens,
        auto_compact_tokens=auto_compact_tokens,
        keep_recent_tokens=keep_recent_tokens,
        phase_early_tokens=phase_early_tokens,
        ordinary_early_tokens=ordinary_early_tokens,
        feasible=feasible,
        infeasible_reason=infeasible_reason,
        clamped_to_provider=clamped,
        source=source,
    )


@dataclass(frozen=True)
class CalibratedEstimate:
    """分层 Token 估算结果（设计 0043 A04）。"""

    raw_estimate: int
    calibrated_display_estimate: int
    conservative_budget_estimate: int
    calibration_factor: float
    schema_raw_tokens: int
    schema_calibrated_tokens: int
    definition_version: str = "estimator-calibration-v2"


def calibrate_schema_and_prompt_tokens(
    *,
    messages_raw_tokens: int,
    schema_raw_tokens: int,
    observed_ratio: float | None = None,
    schema_overestimate_factor: float = 1.45,
) -> CalibratedEstimate:
    """区分原始估算、展示校准估算与硬预算保守估算。

    - ``observed_ratio`` 为历史 ``estimated / actual`` 均值（如 1.50 表示高估 50%）；
    - ``calibrated_display_estimate`` 供 UI 与早压缩触发评估使用，减少无谓提前压缩；
    - ``conservative_budget_estimate`` 保留 10% 安全缓冲，确保硬上下文上限绝不越界。
    """
    msg_tok = max(0, int(messages_raw_tokens))
    sch_tok = max(0, int(schema_raw_tokens))
    raw_total = msg_tok + sch_tok

    if observed_ratio is not None and math.isfinite(observed_ratio) and observed_ratio > 0.0:
        # 将观测偏差夹紧到 [0.65, 2.0] 防止极端异常点破坏预算
        clamped_ratio = max(0.65, min(2.0, float(observed_ratio)))
        cal_factor = 1.0 / clamped_ratio
        schema_cal = round(sch_tok * cal_factor)
        calibrated = max(1 if raw_total > 0 else 0, round(raw_total * cal_factor))
    else:
        safe_sch_factor = max(1.0, min(2.0, float(schema_overestimate_factor)))
        schema_cal = round(sch_tok / safe_sch_factor)
        calibrated = msg_tok + schema_cal
        cal_factor = round(calibrated / raw_total, 4) if raw_total > 0 else 1.0

    # 硬预算保守估算：取 calibrated * 1.10 与 raw_total 的较小值（当 raw 高估时），
    # 但在 raw 低估（cal_factor > 1.0）时取 calibrated * 1.05 保护上限
    if cal_factor <= 1.0:
        conservative = min(raw_total, math.ceil(calibrated * 1.10))
    else:
        conservative = math.ceil(calibrated * 1.05)

    return CalibratedEstimate(
        raw_estimate=raw_total,
        calibrated_display_estimate=calibrated,
        conservative_budget_estimate=conservative,
        calibration_factor=round(cal_factor, 4),
        schema_raw_tokens=sch_tok,
        schema_calibrated_tokens=schema_cal,
    )
