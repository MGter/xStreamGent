"""账本数据模型。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class Entry:
    """单条账本记录，用于 compute_balance 汇总。"""

    account: str
    amount: Decimal
    status: str = "settled"
