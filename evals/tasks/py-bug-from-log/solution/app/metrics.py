"""指标汇总。"""

from __future__ import annotations


def average(samples: list[float]) -> float:
    if not samples:
        return 0.0
    return sum(samples) / len(samples)


def percentile(samples: list[float], p: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    index = min(len(ordered) - 1, round(p / 100 * (len(ordered) - 1)))
    return ordered[index]


def summarize(report: dict[str, list[float]]) -> dict[str, dict[str, float]]:
    """每个指标的平均值与 p95。"""
    return {
        name: {"avg": average(samples), "p95": percentile(samples, 95)}
        for name, samples in report.items()
    }
