"""审计派生指标统一元信息封装（definition_version / 分子分母 / 未知 / 置信度）。"""

from __future__ import annotations

from typing import Any, Literal

METRIC_DEFINITION_VERSION = "1.0"

Confidence = Literal["high", "medium", "low"]
MetricBasis = Literal["measured", "estimated"]


def metric_envelope(
    value: float | int | None,
    *,
    numerator: float | int | None = None,
    denominator: float | int | None = None,
    unknown: bool | None = None,
    confidence: Confidence = "high",
    definition_version: str = METRIC_DEFINITION_VERSION,
    basis: MetricBasis | None = None,
    note: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """为关键派生指标构建统一元信息信封。

    ``unknown`` 未显式传入时，按 ``value is None`` 自动推导。
    """
    is_unknown = value is None if unknown is None else bool(unknown)
    env: dict[str, Any] = {
        "definition_version": definition_version,
        "value": value,
        "numerator": numerator,
        "denominator": denominator,
        "unknown": is_unknown,
        "confidence": confidence,
    }
    if basis is not None:
        env["basis"] = basis
    if note:
        env["note"] = note
    if extra:
        env.update(extra)
    return env
