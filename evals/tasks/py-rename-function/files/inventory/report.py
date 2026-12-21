"""生成库存报告。"""

from pathlib import Path

from inventory.store import fetch_data


def low_stock(path: Path, threshold: int = 5) -> list[str]:
    """返回库存低于阈值的商品名（数据来自 fetch_data）。"""
    return [row["name"] for row in fetch_data(path) if int(row["qty"]) < threshold]
