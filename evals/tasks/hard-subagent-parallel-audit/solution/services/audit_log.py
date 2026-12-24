"""审计日志子系统（修复版）。"""

from __future__ import annotations

import hashlib
import json
from typing import Any

_SENSITIVE_KEYS = frozenset({"email", "token"})


class AuditLog:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        record: dict[str, Any] = {
            k: ("[REDACTED]" if k in _SENSITIVE_KEYS else v) for k, v in event.items()
        }
        prev_hash = self.entries[-1]["hash"] if self.entries else "GENESIS"
        record["prev_hash"] = prev_hash
        material = json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
        record["hash"] = hashlib.sha256(material).hexdigest()
        self.entries.append(record)
        return record
