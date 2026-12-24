"""鉴权子系统（存在隐藏 Bug）。"""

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
    if "." not in token:
        return None
    b64, _sig = token.split(".", 1)
    try:
        data = json.loads(base64.urlsafe_b64decode(b64.encode("ascii")).decode("utf-8"))
    except Exception:
        return None
    if int(data.get("exp", 0)) < now - 3600:
        return None
    return str(data.get("tenant") or "") or None
