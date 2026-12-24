"""账本报表输出。"""

from __future__ import annotations

from ledger.calculator import calculate_net_balance
from ledger.models import Entry


def format_summary(entries: list[Entry], *, include_pending: bool = False) -> str:
    """调用 calculate_net_balance 生成摘要文本。"""
    bal = calculate_net_balance(entries, include_pending=include_pending)
    return f"balance={bal:.2f}"
