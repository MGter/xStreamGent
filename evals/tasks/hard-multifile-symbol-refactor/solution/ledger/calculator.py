"""账本余额计算器。"""

from __future__ import annotations

from decimal import Decimal

from ledger.models import Entry


def calculate_net_balance(
    entries: list[Entry],
    *,
    include_pending: bool = False,
) -> Decimal:
    """计算净余额；默认只包含已结算条目。"""
    allowed = {"settled", "pending"} if include_pending else {"settled"}
    return sum((e.amount for e in entries if e.status in allowed), Decimal("0"))
