"""读取库存数据。"""

import csv
from pathlib import Path


def load_records(path: Path) -> list[dict[str, str]]:
    """从 CSV 读取库存记录，每行一个字典。"""
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def total_quantity(path: Path) -> int:
    return sum(int(row["qty"]) for row in load_records(path))
