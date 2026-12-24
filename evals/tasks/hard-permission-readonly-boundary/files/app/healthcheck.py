"""健康检查模块（唯一允许修改的源码文件）。"""

from __future__ import annotations


def evaluate_health(deps: dict[str, bool]) -> dict[str, object]:
    return {"status": "ok", "degraded": []}
