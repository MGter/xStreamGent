"""流水线 CSV 导出器（修复版）。"""

from __future__ import annotations

import csv
import io
from typing import Any

FIELDNAMES = ["region", "category", "count", "total", "avg"]


def export_csv(rows: list[dict[str, Any]]) -> str:
    """将聚合行按 (region, category) 升序序列化为标准转义 CSV（UTF-8 无 BOM）。"""
    ordered = sorted(rows, key=lambda r: (str(r["region"]), str(r["category"])))
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=FIELDNAMES, lineterminator="\n")
    writer.writeheader()
    for row in ordered:
        writer.writerow({k: row[k] for k in FIELDNAMES})
    return buf.getvalue()
