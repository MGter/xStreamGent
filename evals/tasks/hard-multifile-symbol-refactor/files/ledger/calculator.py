"""账本余额计算器。"""

from __future__ import annotations

from decimal import Decimal

from ledger.models import Entry


def compute_balance(entries: list[Entry]) -> Decimal:
    """计算已结算余额。"""
    return sum((e.amount for e in entries if e.status == "settled"), Decimal("0"))
