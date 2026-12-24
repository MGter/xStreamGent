"""CSV 流水线解析器（修复版）。"""

from __future__ import annotations

import csv
import io
from decimal import Decimal, InvalidOperation
from typing import Any


def parse_records(text: str) -> tuple[list[dict[str, Any]], int]:
    """解析 region,category,amount,status 行；返回 (records, skipped_rows)。"""
    records: list[dict[str, Any]] = []
    skipped = 0
    for raw_line in text.splitlines():
        if not raw_line.strip():
            skipped += 1
            continue
        try:
            row = next(csv.reader(io.StringIO(raw_line)))
        except (csv.Error, StopIteration):
            skipped += 1
            continue
        if len(row) != 4:
            skipped += 1
            continue
        region, category, amount_s, status = (col.strip() for col in row)
        if not region or not category or not status:
            skipped += 1
            continue
        try:
            amount = Decimal(amount_s)
        except InvalidOperation:
            skipped += 1
            continue
        if not amount.is_finite():
            skipped += 1
            continue
        records.append(
            {
                "region": region,
                "category": category,
                "amount": amount,
                "status": status.lower(),
            }
        )
    return records, skipped
