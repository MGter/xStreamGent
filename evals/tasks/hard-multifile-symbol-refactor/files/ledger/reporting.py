"""账本报表输出。"""

from __future__ import annotations

from ledger.calculator import compute_balance
from ledger.models import Entry


def format_summary(entries: list[Entry]) -> str:
    """调用 compute_balance 生成摘要文本。"""
    bal = compute_balance(entries)
    return f"balance={bal:.2f}"
