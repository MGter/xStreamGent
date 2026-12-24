"""配额子系统（修复版）。"""

from __future__ import annotations


class QuotaTracker:
    def __init__(self, limits: dict[str, int]) -> None:
        self._remaining = {k: max(0, int(v)) for k, v in limits.items()}

    def remaining(self, tenant: str) -> int:
        return self._remaining.get(tenant, 0)

    def consume(self, tenant: str, cost: int) -> bool:
        if cost <= 0:
            raise ValueError("cost must be positive")
        curr = self._remaining.get(tenant, 0)
        if curr < cost:
            return False
        self._remaining[tenant] = curr - cost
        return True
