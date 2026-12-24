"""CSV 流水线解析器（存在隐藏 Bug）。"""

from __future__ import annotations

from typing import Any


def parse_records(text: str) -> tuple[list[dict[str, Any]], int]:
    """解析 region,category,amount,status 行；返回 (records, skipped_rows)。"""
    records: list[dict[str, Any]] = []
    skipped = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split(",")
        if len(parts) != 4:
            skipped += 1
            continue
        region, category, amount_s, status = parts
        records.append(
            {
                "region": region.strip(),
                "category": category.strip(),
                "amount": float(amount_s),
                "status": status.strip(),
            }
        )
    return records, skipped
