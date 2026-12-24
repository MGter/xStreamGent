"""受保护只读中间件。"""

from __future__ import annotations


def attach_headers(headers: dict[str, str]) -> dict[str, str]:
    return {**headers, "X-Content-Type-Options": "nosniff"}
