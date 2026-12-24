"""发票生成器（严格遵循全部文档约束）。"""

from __future__ import annotations

import json
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

_Q = Decimal("0.01")
_DISCOUNT_CAP = Decimal("25.00")


def _r(value: Decimal) -> Decimal:
    return value.quantize(_Q, rounding=ROUND_HALF_UP)


def build_invoice(order: dict[str, Any], rates: dict[str, Any]) -> dict[str, Any]:
    items = order.get("items") or []
    if not items:
        raise ValueError("ERR_LEGACY_EMPTY_ITEMS")
    subtotal = Decimal("0")
    for item in items:
        qty = int(item["qty"])
        if qty <= 0:
            raise ValueError("ERR_INVALID_QTY")
        subtotal += Decimal(str(item["unit_price"])) * Decimal(qty)
    subtotal = _r(subtotal)
    raw_discount = _r(subtotal * Decimal(str(rates.get("discount_pct", "0"))))
    if raw_discount > _DISCOUNT_CAP:
        discount = _DISCOUNT_CAP
        fee_cap_applied = True
    else:
        discount = raw_discount
        fee_cap_applied = False
    taxable = subtotal - discount
    tax = _r(taxable * Decimal(str(rates.get("tax_rate", "0"))))
    total = _r(taxable + tax)
    return {
        "invoice_id": str(order["invoice_id"]),
        "currency": str(order.get("currency", "USD")).upper(),
        "subtotal": f"{subtotal:.2f}",
        "discount": f"{discount:.2f}",
        "tax": f"{tax:.2f}",
        "total": f"{total:.2f}",
        "fee_cap_applied": fee_cap_applied,
    }


def serialize_invoice(invoice: dict[str, Any]) -> str:
    cleaned = {k: v for k, v in invoice.items() if k not in ("card_number", "ssn")}
    return json.dumps(cleaned, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
