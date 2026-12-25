"""Web 暂存区的轻量 SQLite 持久化存储。

按 ``sessions_dir`` 哈希隔离数据库文件，跨服务重启恢复各会话的暂存消息（文本与附件），
绝不在恢复时自动执行；附件文件丢失时优雅跳过损坏附件而保留文本。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xsgent.attachments import Attachment, attachment_from_dict
from xsgent.logs import get_logger
from xsgent.paths import xsgent_home

_log = get_logger(__name__)
_STAGED_ID_NUM_RE = re.compile(r"^stg_(\d+)$")


@dataclass(frozen=True)
class StagedRecord:
    """从持久化存储还原的一条暂存消息记录。"""

    id: str
    text: str
    attachments: tuple[Attachment, ...] = ()


def max_staged_seq(items: Sequence[Any]) -> int:
    """从已恢复的暂存条目中提取 ``stg_<N>`` 的最大序号，避免后续 id 冲突。"""
    highest = 0
    for item in items:
        item_id = getattr(item, "id", "")
        if not isinstance(item_id, str):
            continue
        match = _STAGED_ID_NUM_RE.match(item_id)
        if match:
            highest = max(highest, int(match.group(1)))
    return highest


def _serialize_item(item: Any) -> dict[str, Any]:
    attachments = getattr(item, "attachments", ()) or ()
    return {
        "id": str(getattr(item, "id", "")),
        "text": str(getattr(item, "text", "")),
        "attachments": [att.payload() for att in attachments],
    }


def _summary_from_raw(raw: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": str(raw.get("id", "")),
        "text": str(raw.get("text", "")),
    }
    raw_atts = raw.get("attachments")
    if isinstance(raw_atts, list) and raw_atts:
        atts = [att for att in raw_atts if isinstance(att, dict)]
        if atts:
            data["attachmentCount"] = len(atts)
            data["attachmentNames"] = [str(att.get("name", "")) for att in atts]
            data["attachmentKinds"] = [str(att.get("kind", "file")) for att in atts]
    return data


class WebStagedStore:
    """进程内线程安全、跨重启持久化的 Web 会话暂存区存储。"""

    def __init__(self, sessions_dir: Path) -> None:
        self._sessions_dir = sessions_dir
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._db_path_str: str = ""

    def _db_path(self) -> Path:
        digest = hashlib.sha256(os.fsencode(str(self._sessions_dir))).hexdigest()[:16]
        return xsgent_home() / "cache" / f"web-staged-{digest}.sqlite3"

    def _ensure_conn_locked(self) -> sqlite3.Connection | None:
        target = self._db_path()
        target_str = str(target)
        if self._conn is not None and self._db_path_str == target_str:
            return self._conn
        if self._conn is not None:
            with contextlib.suppress(sqlite3.Error):
                self._conn.close()
            self._conn = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(target_str, check_same_thread=False, timeout=1.0)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS staged_messages (
                    session_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.commit()
            self._conn = conn
            self._db_path_str = target_str
            return conn
        except (OSError, sqlite3.Error):
            return None

    def _read_raw(self, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return []
            try:
                row = conn.execute(
                    "SELECT payload_json FROM staged_messages WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            except sqlite3.Error:
                return []
        if not row:
            return []
        try:
            parsed = json.loads(row[0])
        except ValueError:
            return []
        if not isinstance(parsed, list):
            return []
        return [entry for entry in parsed if isinstance(entry, dict)]

    def save(self, session_id: str, items: Sequence[Any]) -> None:
        """保存会话当前暂存列表；列表为空时删除对应记录。"""
        if not items:
            self.delete(session_id)
            return
        try:
            encoded = json.dumps(
                [_serialize_item(item) for item in items],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        except (TypeError, ValueError):
            _log.warning("序列化暂存区失败 session=%s", session_id)
            return
        now = time.time()
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO staged_messages (
                        session_id, payload_json, updated_at
                    ) VALUES (?, ?, ?)
                    """,
                    (session_id, encoded, now),
                )
                conn.commit()
            except sqlite3.Error:
                _log.warning("保存暂存区失败 session=%s", session_id, exc_info=True)

    def load(
        self,
        session_id: str,
        *,
        uploads_dir: Path | None = None,
        root: Path | None = None,
    ) -> list[StagedRecord]:
        """还原指定会话的暂存消息；单个附件损坏或丢失时跳过该附件并保留文本。"""
        raw_items = self._read_raw(session_id)
        if not raw_items:
            return []
        records: list[StagedRecord] = []
        for idx, raw in enumerate(raw_items, start=1):
            item_id = str(raw.get("id") or f"stg_{idx}")
            text = str(raw.get("text") or "")
            attachments: list[Attachment] = []
            raw_atts = raw.get("attachments")
            if isinstance(raw_atts, list):
                for raw_att in raw_atts:
                    if not isinstance(raw_att, dict):
                        continue
                    try:
                        attachments.append(
                            attachment_from_dict(raw_att, uploads_dir=uploads_dir, root=root)
                        )
                    except (ValueError, OSError) as exc:
                        _log.warning(
                            "恢复暂存附件失败 session=%s item=%s name=%s：%s",
                            session_id,
                            item_id,
                            raw_att.get("name", ""),
                            exc,
                        )
            if text or attachments:
                records.append(
                    StagedRecord(id=item_id, text=text, attachments=tuple(attachments))
                )
        return records

    def load_summary(self, session_id: str) -> list[dict[str, Any]]:
        """零上传目录 IO 返回前端展示所需的暂存摘要（供磁盘快照快路径合并）。"""
        raw_items = self._read_raw(session_id)
        return [_summary_from_raw(raw) for raw in raw_items]

    def delete(self, session_id: str) -> None:
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return
            with contextlib.suppress(sqlite3.Error):
                conn.execute("DELETE FROM staged_messages WHERE session_id = ?", (session_id,))
                conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.close()
                self._conn = None
                self._db_path_str = ""
