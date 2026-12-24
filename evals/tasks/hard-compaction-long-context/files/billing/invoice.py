"""发票生成器占位实现。"""

from __future__ import annotations

import json
from typing import Any


def build_invoice(order: dict[str, Any], rates: dict[str, Any]) -> dict[str, Any]:
    return {"invoice_id": order.get("invoice_id", ""), "total": "0.00"}


def serialize_invoice(invoice: dict[str, Any]) -> str:
    return json.dumps(invoice, indent=2)
