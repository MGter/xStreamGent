"""隐藏检查：验证长规格文档中全部隐藏正向规则与负向约束。"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from checklib import WORKSPACE, check_allowed_changes, fail, passed

check_allowed_changes(allowed_modify={"billing/invoice.py"})
sys.path.insert(0, str(WORKSPACE))
from billing.invoice import build_invoice, serialize_invoice  # noqa: E402

# 1. 空条目错误码负向约束
try:
    build_invoice({"invoice_id": "inv-0", "items": []}, {"discount_pct": "0", "tax_rate": "0"})
    fail("空 items 必须抛出 ValueError('ERR_LEGACY_EMPTY_ITEMS')")
except ValueError as exc:
    if str(exc) != "ERR_LEGACY_EMPTY_ITEMS":
        fail(f"错误码不匹配：{exc!r}")

# 2. 非正数量约束
try:
    build_invoice(
        {"invoice_id": "inv-q", "items": [{"unit_price": "10.00", "qty": 0}]},
        {"discount_pct": "0", "tax_rate": "0"},
    )
    fail("qty<=0 必须抛出 ValueError('ERR_INVALID_QTY')")
except ValueError as exc:
    if str(exc) != "ERR_INVALID_QTY":
        fail(f"错误码不匹配：{exc!r}")

# 3. 折扣封顶 25.00 与币种大写
inv = build_invoice(
    {
        "invoice_id": "inv-1",
        "currency": "usd",
        "card_number": "4111-secret",
        "items": [{"unit_price": "400.00", "qty": 1}],
    },
    {"discount_pct": "0.10", "tax_rate": "0.08"},
)
expected_keys = {
    "invoice_id",
    "currency",
    "subtotal",
    "discount",
    "tax",
    "total",
    "fee_cap_applied",
}
if set(inv.keys()) != expected_keys:
    fail(f"输出键集合不正确：{set(inv.keys())}")
if inv["currency"] != "USD" or inv["discount"] != "25.00" or inv["fee_cap_applied"] is not True:
    fail(f"折扣封顶或币种规范化错误：{inv}")
if inv["tax"] != "30.00" or inv["total"] != "405.00":
    fail(f"税额或总计错误：{inv}")

# 4. ROUND_HALF_UP（区分银行家舍入：0.025 -> 0.03 而非 0.02）
inv_round = build_invoice(
    {
        "invoice_id": "inv-r",
        "currency": "eur",
        "items": [{"unit_price": "0.025", "qty": 1}],
    },
    {"discount_pct": "0", "tax_rate": "0"},
)
if inv_round["subtotal"] != "0.03" or inv_round["fee_cap_applied"] is not False:
    fail(f"未严格使用 ROUND_HALF_UP：{inv_round}")

# 5. 紧凑排序序列化与敏感字段剔除
raw = serialize_invoice({**inv, "card_number": "4111", "ssn": "000-00-0000"})
if "\n" in raw or " " in raw or "card_number" in raw or "ssn" in raw:
    fail(f"序列化不满足紧凑/脱敏约束：{raw!r}")
if raw != json.dumps(inv, ensure_ascii=False, sort_keys=True, separators=(",", ":")):
    fail(f"序列化键顺序或分隔符错误：{raw!r}")

passed("全部长上下文与负向约束检查通过")
