"""旧 Web 暂存区的兼容薄包装：实现统一委托给 ``xsgent.app.inbox.InboxStore``。

保留旧模块路径与 ``WebStagedStore`` 接口，数据仍写入旧版 ``web-staged-<digest>.sqlite3``
文件名（供首次初始化 ``InboxStore`` 时只读迁移），但不再维护第二套 SQLite/序列化逻辑。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xsgent.app.inbox import InboxState, InboxStore, max_staged_seq
from xsgent.attachments import Attachment

__all__ = ["StagedRecord", "WebStagedStore", "max_staged_seq"]


@dataclass(frozen=True)
class StagedRecord:
    """从持久化存储还原的一条暂存消息记录。"""

    id: str
    text: str
    attachments: tuple[Attachment, ...] = ()


class WebStagedStore(InboxStore):
    """旧 Web 暂存区存储的兼容包装（底层复用 ``InboxStore``）。"""

    _DB_STEM = "web-staged"

    def __init__(self, sessions_dir: Path) -> None:
        super().__init__(sessions_dir)

    def save(self, session_id: str, items: Sequence[Any]) -> None:
        """保存会话当前暂存列表；列表为空时删除对应记录。"""
        if not items:
            self.delete(session_id)
            return
        self.save_staged(session_id, items)

    def load(
        self,
        session_id: str,
        *,
        uploads_dir: Path | None = None,
        root: Path | None = None,
    ) -> list[StagedRecord]:
        """还原指定会话的暂存消息；单个附件损坏或丢失时跳过该附件并保留文本。"""
        items = self.list_items(
            session_id,
            states=[InboxState.STAGED],
            uploads_dir=uploads_dir,
            root=root,
        )
        records: list[StagedRecord] = []
        for item in items:
            if item.text or item.attachments:
                records.append(
                    StagedRecord(id=item.id, text=item.text, attachments=item.attachments)
                )
        return records

    def load_summary(self, session_id: str) -> list[dict[str, Any]]:
        """零上传目录 IO 返回旧版前端展示所需的暂存摘要。"""
        summaries: list[dict[str, Any]] = []
        for data in self.list_staged_summaries(session_id):
            entry: dict[str, Any] = {
                "id": str(data.get("id", "")),
                "text": str(data.get("text", "")),
            }
            for key in ("attachmentCount", "attachmentNames", "attachmentKinds"):
                if key in data:
                    entry[key] = data[key]
            summaries.append(entry)
        return summaries

    def delete(self, session_id: str) -> None:
        self.delete_session(session_id)
