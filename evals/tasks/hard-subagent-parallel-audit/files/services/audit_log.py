"""审计日志子系统（存在隐藏 Bug）。"""

from __future__ import annotations

import hashlib
import json
from typing import Any


class AuditLog:
    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def append(self, event: dict[str, Any]) -> dict[str, Any]:
        record = dict(event)
        digest = hashlib.sha256(
            json.dumps(record, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        record["hash"] = digest
        self.entries.append(record)
        return record
