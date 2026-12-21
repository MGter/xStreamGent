from pathlib import Path

from inventory import store
from inventory.report import low_stock

DATA = Path(__file__).parent / "data.csv"

if __name__ == "__main__":
    rows = store.load_records(DATA)
    print(f"items={len(rows)}")
    print(f"total={store.total_quantity(DATA)}")
    print("low=" + ",".join(low_stock(DATA)))
