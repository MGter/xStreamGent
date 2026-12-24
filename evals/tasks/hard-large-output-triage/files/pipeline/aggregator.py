"""流水线聚合器（存在隐藏 Bug）。"""

from __future__ import annotations

from typing import Any


def aggregate_totals(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 (region, category) 聚合总额与平均值。"""
    buckets: dict[tuple[str, str], list[float]] = {}
    for rec in records:
        key = (rec["region"], rec["category"])
        buckets.setdefault(key, []).append(float(rec["amount"]))
    rows: list[dict[str, Any]] = []
    for (region, category), vals in buckets.items():
        total = sum(vals)
        rows.append(
            {
                "region": region,
                "category": category,
                "count": len(vals),
                "total": f"{total:.2f}",
                "avg": f"{total / len(vals):.2f}",
            }
        )
    return rows
