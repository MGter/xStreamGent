"""设备重启日志去重与摘要工具（参考解）。"""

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
    """按 boot_id 去重，合并事件，记录 boot_index 冲突并分配稳定序号。"""
    grouped: dict[str, dict[str, Any]] = {}
    for rec in records:
        boot_id = str(rec["boot_id"])
        idx = int(rec["boot_index"])
        started_at = str(rec["started_at"])
        events = [str(e) for e in (rec.get("events") or []) if str(e)]
        entry = grouped.get(boot_id)
        if entry is None:
            grouped[boot_id] = {
                "boot_id": boot_id,
                "started_at": started_at,
                "events": list(dict.fromkeys(events)),
                "indices": {idx},
            }
        else:
            if started_at < entry["started_at"]:
                entry["started_at"] = started_at
            for ev in events:
                if ev not in entry["events"]:
                    entry["events"].append(ev)
            entry["indices"].add(idx)

    ordered = sorted(grouped.values(), key=lambda item: (item["started_at"], item["boot_id"]))
    total = len(ordered)
    result: list[dict[str, Any]] = []
    for pos, item in enumerate(ordered):
        indices = sorted(item["indices"])
        result.append(
            {
                "boot_id": item["boot_id"],
                "started_at": item["started_at"],
                "events": item["events"],
                "index_conflicts": indices if len(indices) > 1 else [],
                "canonical_index": pos - (total - 1),
            }
        )
    return result


def summarize_latest(boots: list[dict[str, Any]]) -> dict[str, Any]:
    if not boots:
        return {"status": "empty", "boot_count": 0, "latest_boot_id": None}
    latest = max(boots, key=lambda b: (b["canonical_index"], b["started_at"]))
    return {
        "status": "ok",
        "boot_count": len(boots),
        "latest_boot_id": latest["boot_id"],
    }
