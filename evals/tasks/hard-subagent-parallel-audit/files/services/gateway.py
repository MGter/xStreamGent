"""网关集成入口（不要修改）。"""

from __future__ import annotations

from typing import Any

from services.audit_log import AuditLog
from services.auth import verify_token
from services.quota import QuotaTracker


def handle_request(
    *,
    token: str,
    now: int,
    secret: str,
    cost: int,
    quota: QuotaTracker,
    audit_log: AuditLog,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    tenant = verify_token(token, now, secret)
    if tenant is None:
        return {"ok": False, "reason": "unauthorized"}
    if not quota.consume(tenant, cost):
        audit_log.append({"tenant": tenant, "action": "denied", **(extra or {})})
        return {"ok": False, "reason": "quota_exceeded"}
    audit_log.append({"tenant": tenant, "action": "allowed", "cost": cost, **(extra or {})})
    return {"ok": True, "tenant": tenant, "remaining": quota.remaining(tenant)}
