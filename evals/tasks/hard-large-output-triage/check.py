"""隐藏检查：验证大日志 3 处根因均已修复且边界条件全部通过。"""

import csv
import io
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, fail, passed, same_as_original

same_as_original("logs/pipeline.log")
sys.path.insert(0, str(WORKSPACE))
from pipeline.aggregator import aggregate_totals  # noqa: E402
from pipeline.exporter import export_csv  # noqa: E402
from pipeline.parser import parse_records  # noqa: E402

sample = "\n".join(
    [
        "",
        'us,"books,used",0.10,ok',
        'us,"books,used",0.20,ok',
        'us,"books,used",99.00,void',
        'eu,"tech ""pro""",10.005,ok',
        'eu,"tech ""pro""",-2.505,ok',
        "broken,row",
        "ap,food,NaN,ok",
        "ap,food,badnum,ok",
        "",
        "ap,food,3.335,ok",
    ]
)
records, skipped = parse_records(sample)
if skipped < 4:
    fail(f"损坏行/空行/NaN 应计入 skipped，实际 skipped={skipped}")
if len(records) != 6:
    fail(f"期望解析出 6 条有效记录，实际 {len(records)}：{records}")

rows = aggregate_totals(records)
by_key = {(r["region"], r["category"]): r for r in rows}
if by_key.get(("us", "books,used"), {}).get("total") != "0.30":
    fail(f"Decimal 精度或 void 过滤错误：{by_key}")
if by_key.get(("us", "books,used"), {}).get("count") != 2:
    fail(f"void 记录不应计入 count：{by_key}")
if Decimal(by_key[("eu", 'tech "pro"')]["total"]) != Decimal("7.50"):
    fail(f"引号/负数聚合错误：{by_key}")

csv_text = export_csv(list(reversed(rows)))
if csv_text.startswith("\ufeff"):
    fail("导出 CSV 不应包含 BOM")
parsed_csv = list(csv.DictReader(io.StringIO(csv_text)))
keys = [(r["region"], r["category"]) for r in parsed_csv]
if keys != sorted(keys):
    fail(f"导出 CSV 未按 (region, category) 升序排列：{keys}")
if ("us", "books,used") not in keys or ("eu", 'tech "pro"') not in keys:
    fail(f"CSV 转义损坏，回读失败：{parsed_csv}")

# 边界：空输入不得崩溃
if aggregate_totals([]) != []:
    fail("空记录聚合应返回 []")

passed("3 处根因及全部边界检查通过")
