"""配额子系统（存在隐藏 Bug）。"""

from __future__ import annotations


class QuotaTracker:
    def __init__(self, limits: dict[str, int]) -> None:
        self._remaining = dict(limits)

    def remaining(self, tenant: str) -> int:
        return self._remaining.get(tenant, 0)

    def consume(self, tenant: str, cost: int) -> bool:
        """原子扣减租户配额。

        契约：
        - 当 ``cost <= 0`` 时必须抛出 ``ValueError``，且余额保持不变；
        - 当剩余配额不足时返回 ``False``，且余额保持不变；
        - 当合法且足额时扣减 ``cost`` 并返回 ``True``。
        """
        curr = self._remaining.get(tenant, 0)
        self._remaining[tenant] = curr - cost
        return curr >= cost
