"""流水线聚合器（修复版）。"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from typing import Any

_Q = Decimal("0.01")


def _to_decimal(val: Any) -> Decimal:
    return val if isinstance(val, Decimal) else Decimal(str(val))


def aggregate_totals(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 (region, category) 精确聚合总额与平均值，排除 status=='void'。"""
    buckets: dict[tuple[str, str], list[Decimal]] = {}
    for rec in records:
        if str(rec.get("status", "")).lower() == "void":
            continue
        key = (str(rec["region"]), str(rec["category"]))
        buckets.setdefault(key, []).append(_to_decimal(rec["amount"]))
    rows: list[dict[str, Any]] = []
    for region, category in sorted(buckets):
        vals = buckets[(region, category)]
        if not vals:
            continue
        total = sum(vals, Decimal("0"))
        avg = total / Decimal(len(vals))
        rows.append(
            {
                "region": region,
                "category": category,
                "count": len(vals),
                "total": str(total.quantize(_Q, rounding=ROUND_HALF_UP)),
                "avg": str(avg.quantize(_Q, rounding=ROUND_HALF_UP)),
            }
        )
    return rows
