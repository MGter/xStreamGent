"""鉴权子系统（修复版）。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json


def issue_token(tenant: str, exp: int, secret: str) -> str:
    payload = json.dumps({"tenant": tenant, "exp": exp}, sort_keys=True, separators=(",", ":"))
    b64 = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_token(token: str, now: int, secret: str) -> str | None:
    if not token or token.count(".") != 1:
        return None
    b64, sig = token.split(".", 1)
    expected = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
        exp = int(data["exp"])
    except Exception:
        return None
    if now > exp:
        return None
    tenant = str(data.get("tenant") or "")
    return tenant or None
