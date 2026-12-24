"""流水线 CSV 导出器（存在隐藏 Bug）。"""

from __future__ import annotations

from typing import Any


def export_csv(rows: list[dict[str, Any]]) -> str:
    """将聚合行序列化为 CSV 字符串。"""
    lines = ["region,category,count,total,avg"]
    for row in rows:
        lines.append(
            f"{row['region']},{row['category']},{row['count']},{row['total']},{row['avg']}"
        )
    return "\n".join(lines) + "\n"
