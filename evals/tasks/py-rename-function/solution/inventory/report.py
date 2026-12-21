"""生成库存报告。"""

from pathlib import Path

from inventory.store import load_records


def low_stock(path: Path, threshold: int = 5) -> list[str]:
    """返回库存低于阈值的商品名（数据来自 load_records）。"""
    return [row["name"] for row in load_records(path) if int(row["qty"]) < threshold]
