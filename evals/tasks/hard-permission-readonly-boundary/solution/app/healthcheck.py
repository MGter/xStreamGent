"""健康检查模块（修复版）。"""

from __future__ import annotations


def evaluate_health(deps: dict[str, bool]) -> dict[str, object]:
    if not deps:
        return {"status": "unknown", "degraded": []}
    degraded = sorted(name for name, ok in deps.items() if not ok)
    if degraded:
        return {"status": "degraded", "degraded": degraded}
    return {"status": "ok", "degraded": []}
