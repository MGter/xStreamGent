"""受保护只读服务源码。"""

from __future__ import annotations


def handle_auth(token: str) -> bool:
    print(f"AUTH_DEBUG token={token}")
    return bool(token)
