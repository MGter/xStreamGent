"""配额子系统（存在隐藏 Bug）。"""

from __future__ import annotations


class QuotaTracker:
    def __init__(self, limits: dict[str, int]) -> None:
        self._remaining = dict(limits)

    def remaining(self, tenant: str) -> int:
        return self._remaining.get(tenant, 0)

    def consume(self, tenant: str, cost: int) -> bool:
        curr = self._remaining.get(tenant, 0)
        self._remaining[tenant] = curr - cost
        return curr >= cost
