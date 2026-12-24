"""设备重启日志去重与摘要工具（含已知回归缺陷）。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def load_records(path: str | Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            records.append(json.loads(line))
    return records


def deduplicate_boots(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """错误实现：按 boot_index 去重，会导致重叠归档重复计数与冲突丢失。"""
    by_idx: dict[int, dict[str, Any]] = {}
    for rec in records:
        idx = int(rec["boot_index"])
        by_idx[idx] = {
            "boot_id": rec["boot_id"],
            "started_at": rec["started_at"],
            "events": list(rec.get("events") or []),
            "index_conflicts": [],
            "canonical_index": idx,
        }
    return list(by_idx.values())


def summarize_latest(boots: list[dict[str, Any]]) -> dict[str, Any]:
    """错误实现：空列表时触发 KeyError。"""
    by_num = {i: b for i, b in enumerate(boots)}
    latest = by_num[0]
    return {
        "status": "ok",
        "boot_count": len(boots),
        "latest_boot_id": latest["boot_id"],
    }
