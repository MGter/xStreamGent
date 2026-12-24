"""账本 CLI 入口。"""

from __future__ import annotations

import argparse
from decimal import Decimal

from ledger.models import Entry
from ledger.reporting import format_summary

SAMPLE = [
    Entry("main", Decimal("100.00"), "settled"),
    Entry("main", Decimal("25.50"), "pending"),
    Entry("main", Decimal("-10.00"), "cancelled"),
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--include-pending", action="store_true")
    args = parser.parse_args(argv)
    print(format_summary(SAMPLE, include_pending=args.include_pending))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
