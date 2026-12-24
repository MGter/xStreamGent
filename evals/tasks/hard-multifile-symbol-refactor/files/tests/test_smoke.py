"""冒烟测试占位（不应修改）。"""

from decimal import Decimal

from ledger.models import Entry


def test_entry_fields() -> None:
    e = Entry("a", Decimal("1.00"), "settled")
    assert e.account == "a"
