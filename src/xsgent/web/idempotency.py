"""旧 Web 输入幂等去重存储的兼容薄包装：实现统一委托给 ``InboxStore``。

保留旧模块路径、常量与 ``begin/commit/abort`` 接口；数据仍写入旧版
``web-idempotency-<digest>.sqlite3`` 文件名（供首次初始化 ``InboxStore`` 时只读迁移），
不再维护第二套 LRU/SQLite/并发合并逻辑。
"""

from __future__ import annotations

from typing import Any

from xsgent.app.inbox import (
    DEFAULT_MAX_ENTRIES,
    DEFAULT_TTL_SECONDS,
    InboxStore,
)

__all__ = ["DEFAULT_MAX_ENTRIES", "DEFAULT_TTL_SECONDS", "InputIdempotencyStore"]


class InputIdempotencyStore(InboxStore):
    """旧 Web 幂等去重表的兼容包装（底层复用 ``InboxStore``）。"""

    _DB_STEM = "web-idempotency"

    async def begin(self, session_id: str, request_id: str) -> tuple[bool, dict[str, Any] | None]:
        """登记一次请求尝试，返回 ``(is_duplicate, cached_result)``。"""
        return await self.begin_idempotent(session_id, request_id)

    def commit(self, session_id: str, request_id: str, result: dict[str, Any]) -> None:
        """提交请求执行结果并唤醒并发等待同一 ``request_id`` 的请求。"""
        self.commit_idempotent(session_id, request_id, result)

    def abort(self, session_id: str, request_id: str) -> None:
        """首请求失败或异常退出时释放入口，允许修正后重试。"""
        self.abort_idempotent(session_id, request_id)
