"""L3 持久化收件箱：跨 TUI / Web / CLI 共用的暂存区、排队与 request_id 幂等准入。

原 Web 专属的 ``web/staged_store.py`` 与 ``web/idempotency.py`` 能力统一下沉到这里：
- SQLite WAL 单库保存在 ``~/.xsgent/cache/inbox-<sessions_dir 摘要>.sqlite3``；
- 覆盖 staged / queued / claimed 三态，崩溃后由 ``recover_to_staged`` 统一降级为待用户确认的恢复条；
- 首次打开空库时只读迁移旧版 ``web-staged-*.sqlite3`` 与 ``web-idempotency-*.sqlite3``
  （旧库保留不删）。

安全底线：任何恢复都只生成 ``staged`` 待确认条目，绝不自动执行副作用。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from xsgent.attachments import Attachment, attachment_from_dict
from xsgent.logs import get_logger
from xsgent.paths import xsgent_home

if TYPE_CHECKING:
    from xsgent.agent.session import TurnClaim

_log = get_logger(__name__)

DEFAULT_TTL_SECONDS = 3600.0
DEFAULT_MAX_ENTRIES = 2048
RECOVERED_ITEM_NOTE = "上次回合在执行期间意外中断，请确认后重新发送或丢弃"


class InboxState(StrEnum):
    """收件箱条目生命周期状态。"""

    STAGED = "staged"
    QUEUED = "queued"
    CLAIMED = "claimed"


@dataclass(frozen=True)
class InboxItem:
    """持久化收件箱里的一条消息。"""

    id: str
    state: InboxState
    origin: Literal["user", "recovered"]
    text: str
    attachments: tuple[Attachment, ...] = ()
    request_id: str = ""
    turn_id: str = ""
    note: str = ""
    created_at: float = 0.0

    def payload(self) -> dict[str, Any]:
        """前端/快照展示用的摘要；附件只给名字与计数，不内联大图数据。"""
        data: dict[str, Any] = {"id": self.id, "text": self.text, "origin": self.origin}
        if self.note:
            data["note"] = self.note
        if self.attachments:
            data["attachmentCount"] = len(self.attachments)
            data["attachmentNames"] = [item.name for item in self.attachments]
            data["attachmentKinds"] = [item.kind for item in self.attachments]
        return data


def max_staged_seq(items: Sequence[Any]) -> int:
    """从已恢复的暂存条目中提取 ``stg_<N>`` 的最大序号，避免后续 id 冲突。"""
    highest = 0
    for item in items:
        item_id = getattr(item, "id", None)
        if item_id is None and isinstance(item, dict):
            item_id = item.get("id", "")
        if not isinstance(item_id, str) or not item_id.startswith("stg_"):
            continue
        tail = item_id[4:]
        if tail.isdigit():
            highest = max(highest, int(tail))
    return highest


def _item_field(item: Any, name: str, default: Any) -> Any:
    value = item.get(name, default) if isinstance(item, dict) else getattr(item, name, default)
    return default if value is None else value


def _item_has_field(item: Any, name: str) -> bool:
    """判断条目是否显式提供了某字段（用于区分“没传”和“传了空值”）。"""
    if isinstance(item, dict):
        return name in item
    return hasattr(item, name)


def _serialize_attachment(item: Any) -> dict[str, Any]:
    if isinstance(item, Attachment):
        data = item.payload()
        if item.text_content is not None:
            data["textContent"] = item.text_content
        return data
    if isinstance(item, dict):
        return dict(item)
    payload = getattr(item, "payload", None)
    if callable(payload):
        data = payload()
        return data if isinstance(data, dict) else {}
    return {}


def _summary_from_attachments(raw: Any) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if isinstance(raw, list) and raw:
        atts = [att for att in raw if isinstance(att, dict)]
        if atts:
            data["attachmentCount"] = len(atts)
            data["attachmentNames"] = [str(att.get("name", "")) for att in atts]
            data["attachmentKinds"] = [str(att.get("kind", "file")) for att in atts]
    return data


def _parse_attachments(
    raw_json: str,
    session_id: str,
    *,
    uploads_dir: Path | None = None,
    root: Path | None = None,
) -> tuple[Attachment, ...]:
    try:
        parsed = json.loads(raw_json or "[]")
    except ValueError:
        return ()
    if not isinstance(parsed, list):
        return ()
    target_uploads = (
        uploads_dir if uploads_dir is not None else xsgent_home() / "uploads" / session_id
    )
    attachments: list[Attachment] = []
    for raw in parsed:
        if not isinstance(raw, dict):
            continue
        try:
            attachments.append(attachment_from_dict(raw, uploads_dir=target_uploads, root=root))
            continue
        except (ValueError, OSError) as exc:
            # 上传文件丢失：仅当不是上传文件（无 uploadName）时尝试用本地路径/内联文本还原
            if (
                raw.get("kind") == "file"
                and not raw.get("uploadName")
                and (raw.get("textContent") is not None or raw.get("path"))
            ):
                text_content = raw.get("textContent")
                attachments.append(
                    Attachment(
                        name=str(raw.get("name") or "file"),
                        media_type=str(raw.get("mediaType") or "application/octet-stream"),
                        kind="file",
                        path=raw.get("path") if isinstance(raw.get("path"), str) else None,
                        size=int(raw.get("size") or 0)
                        if isinstance(raw.get("size"), int | float)
                        else 0,
                        text_content=text_content if isinstance(text_content, str) else None,
                        upload_name=None,
                    )
                )
                continue
            _log.warning(
                "恢复收件箱附件失败 session=%s name=%s：%s",
                session_id,
                raw.get("name", ""),
                exc,
            )
    return tuple(attachments)


class InboxStore:
    """线程安全的持久化收件箱 + request_id 幂等存储（SQLite WAL）。"""

    # 数据库文件名前缀；旧 ``web/staged_store.py`` 等兼容包装通过覆盖它复用同一实现。
    _DB_STEM: str = "inbox"

    def __init__(
        self,
        sessions_dir: Path,
        *,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        persist: bool = True,
    ) -> None:
        self._sessions_dir = sessions_dir
        self._ttl_seconds = ttl_seconds
        self._max_entries = max(1, max_entries)
        self._persist = persist
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._db_path_str = ""
        self._completed: OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]] = OrderedDict()
        self._in_flight: dict[tuple[str, str], asyncio.Future[tuple[bool, dict[str, Any]]]] = {}

    # ---- SQLite 连接与旧库迁移 ------------------------------------------------------

    def _digest(self) -> str:
        return hashlib.sha256(os.fsencode(str(self._sessions_dir))).hexdigest()[:16]

    def _db_path(self) -> Path:
        return xsgent_home() / "cache" / f"{self._DB_STEM}-{self._digest()}.sqlite3"

    @staticmethod
    def _rollback_locked(conn: sqlite3.Connection) -> None:
        with contextlib.suppress(sqlite3.Error):
            conn.rollback()

    def _ensure_conn_locked(self) -> sqlite3.Connection | None:
        if not self._persist:
            return None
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
            existing_tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
            }
            first_time = not bool(existing_tables & {"inbox_items", "input_idempotency"})
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS inbox_items (
                    session_id TEXT NOT NULL,
                    item_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    origin TEXT NOT NULL DEFAULT 'user',
                    text TEXT NOT NULL,
                    attachments_json TEXT NOT NULL DEFAULT '[]',
                    request_id TEXT NOT NULL DEFAULT '',
                    turn_id TEXT NOT NULL DEFAULT '',
                    seq INTEGER NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (session_id, item_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_inbox_session_state
                    ON inbox_items(session_id, state, seq)
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS input_idempotency (
                    session_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (session_id, request_id)
                )
                """
            )
            if first_time:
                self._migrate_legacy_locked(conn)
            conn.commit()
            self._conn = conn
            self._db_path_str = target_str
            return conn
        except (OSError, sqlite3.Error):
            _log.warning("初始化收件箱数据库失败 path=%s", target, exc_info=True)
            return None

    def _migrate_legacy_locked(self, conn: sqlite3.Connection) -> None:
        """首次建库时只读导入旧版 web-staged / web-idempotency 库中的有效数据。"""
        digest = self._digest()
        cache_dir = xsgent_home() / "cache"
        staged_old = cache_dir / f"web-staged-{digest}.sqlite3"
        idem_old = cache_dir / f"web-idempotency-{digest}.sqlite3"
        now = time.time()
        if staged_old.is_file():
            try:
                old = sqlite3.connect(f"{staged_old.as_uri()}?mode=ro", uri=True, timeout=1.0)
                try:
                    tables = {
                        str(row[0])
                        for row in old.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        ).fetchall()
                    }
                    if "staged_messages" in tables:
                        rows = old.execute(
                            "SELECT session_id, payload_json, updated_at FROM staged_messages"
                        ).fetchall()
                    elif "inbox_items" in tables:
                        rows = old.execute(
                            """
                            SELECT session_id, item_id, state, origin, text, attachments_json,
                                   request_id, turn_id, seq, note, created_at, updated_at
                            FROM inbox_items WHERE state = 'staged'
                            """
                        ).fetchall()
                    else:
                        rows = []
                finally:
                    old.close()
                if rows and len(rows[0]) == 12:
                    for row in rows:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO inbox_items (
                                session_id, item_id, state, origin, text, attachments_json,
                                request_id, turn_id, seq, note, created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            row,
                        )
                else:
                    for session_id, payload_json, updated_at in rows:
                        try:
                            parsed = json.loads(payload_json)
                        except ValueError:
                            continue
                        if not isinstance(parsed, list):
                            continue
                        created = float(updated_at) if isinstance(updated_at, int | float) else now
                        for seq, raw in enumerate(parsed, start=1):
                            if not isinstance(raw, dict):
                                continue
                            item_id = str(raw.get("id") or f"stg_{seq}")
                            text = str(raw.get("text") or "")
                            atts = raw.get("attachments")
                            encoded = json.dumps(
                                atts if isinstance(atts, list) else [],
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO inbox_items (
                                    session_id, item_id, state, origin, text, attachments_json,
                                    request_id, turn_id, seq, note, created_at, updated_at
                                ) VALUES (?, ?, 'staged', 'user', ?, ?, '', '', ?, '', ?, ?)
                                """,
                                (
                                    str(session_id),
                                    item_id,
                                    text,
                                    encoded,
                                    seq,
                                    created,
                                    created,
                                ),
                            )
            except sqlite3.Error:
                _log.warning("迁移旧暂存库失败 path=%s", staged_old, exc_info=True)
        if idem_old.is_file():
            try:
                old = sqlite3.connect(f"{idem_old.as_uri()}?mode=ro", uri=True, timeout=1.0)
                try:
                    tables = {
                        str(row[0])
                        for row in old.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table'"
                        ).fetchall()
                    }
                    rows = (
                        old.execute(
                            "SELECT session_id, request_id, result_json, created_at "
                            "FROM input_idempotency"
                        ).fetchall()
                        if "input_idempotency" in tables
                        else []
                    )
                finally:
                    old.close()
                for session_id, request_id, result_json, created_at in rows:
                    try:
                        created = float(created_at)
                    except (TypeError, ValueError):
                        continue
                    if self._ttl_seconds > 0 and (now - created) > self._ttl_seconds:
                        continue
                    try:
                        parsed_result = json.loads(result_json)
                    except ValueError:
                        continue
                    if not isinstance(parsed_result, dict):
                        continue
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO input_idempotency (
                            session_id, request_id, result_json, created_at
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (str(session_id), str(request_id), result_json, created),
                    )
            except sqlite3.Error:
                _log.warning("迁移旧幂等库失败 path=%s", idem_old, exc_info=True)

    # ---- 幂等准入（并发 Future 合并 + TTL/LRU + 磁盘持久化） ---------------------------

    def _is_expired(self, created_at: float, now: float) -> bool:
        return self._ttl_seconds > 0 and (now - created_at) > self._ttl_seconds

    def _lookup_disk(self, session_id: str, request_id: str, now: float) -> dict[str, Any] | None:
        if not self._persist:
            return None
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    """
                    SELECT result_json, created_at FROM input_idempotency
                    WHERE session_id = ? AND request_id = ?
                    """,
                    (session_id, request_id),
                ).fetchone()
                if not row:
                    return None
                raw_json, created_at = row
                if self._is_expired(float(created_at), now):
                    conn.execute(
                        "DELETE FROM input_idempotency WHERE session_id = ? AND request_id = ?",
                        (session_id, request_id),
                    )
                    conn.commit()
                    return None
            except sqlite3.Error:
                self._rollback_locked(conn)
                return None
        try:
            parsed = json.loads(raw_json)
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None

    def _store_disk(
        self, session_id: str, request_id: str, result: dict[str, Any], now: float
    ) -> None:
        if not self._persist:
            return
        try:
            encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return
        cutoff = now - self._ttl_seconds if self._ttl_seconds > 0 else 0.0
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO input_idempotency (
                        session_id, request_id, result_json, created_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (session_id, request_id, encoded, now),
                )
                if cutoff > 0:
                    conn.execute("DELETE FROM input_idempotency WHERE created_at < ?", (cutoff,))
                count_row = conn.execute("SELECT COUNT(*) FROM input_idempotency").fetchone()
                if count_row and count_row[0] > self._max_entries:
                    conn.execute(
                        """
                        DELETE FROM input_idempotency WHERE rowid IN (
                            SELECT rowid FROM input_idempotency
                            ORDER BY created_at ASC
                            LIMIT ?
                        )
                        """,
                        (count_row[0] - self._max_entries,),
                    )
                conn.commit()
            except sqlite3.Error:
                self._rollback_locked(conn)
                _log.warning("写入幂等缓存失败 session=%s", session_id, exc_info=True)

    def _remember_memory(
        self, key: tuple[str, str], created_at: float, result: dict[str, Any]
    ) -> None:
        self._completed[key] = (created_at, copy.deepcopy(result))
        self._completed.move_to_end(key)
        while len(self._completed) > self._max_entries:
            self._completed.popitem(last=False)

    async def begin_idempotent(
        self, session_id: str, request_id: str
    ) -> tuple[bool, dict[str, Any] | None]:
        """登记一次请求尝试，返回 ``(is_duplicate, cached_result)``。"""
        key = (session_id, request_id)
        loop = asyncio.get_running_loop()
        while True:
            now = time.time()
            inflight: asyncio.Future[tuple[bool, dict[str, Any]]] | None
            with self._lock:
                entry = self._completed.get(key)
                if entry is not None:
                    created_at, cached = entry
                    if not self._is_expired(created_at, now):
                        self._completed.move_to_end(key)
                        return True, copy.deepcopy(cached)
                    self._completed.pop(key, None)

                inflight = self._in_flight.get(key)
                if inflight is None:
                    disk_cached = self._lookup_disk(session_id, request_id, now)
                    if disk_cached is not None:
                        self._remember_memory(key, now, disk_cached)
                        return True, copy.deepcopy(disk_cached)
                    self._in_flight[key] = loop.create_future()
                    return False, None

            committed, cached = await asyncio.shield(inflight)
            if committed:
                return True, copy.deepcopy(cached)

    def commit_idempotent(self, session_id: str, request_id: str, result: dict[str, Any]) -> None:
        """提交请求执行结果并唤醒所有并发等待同一 ``request_id`` 的请求。"""
        key = (session_id, request_id)
        now = time.time()
        snapshot = copy.deepcopy(result)
        with self._lock:
            self._remember_memory(key, now, snapshot)
        self._store_disk(session_id, request_id, snapshot, now)
        with self._lock:
            fut = self._in_flight.pop(key, None)
        if fut is not None and not fut.done():
            fut.set_result((True, snapshot))

    def abort_idempotent(self, session_id: str, request_id: str) -> None:
        """首请求校验失败或异常退出时清除在途标记，允许调用方修正后重试。"""
        key = (session_id, request_id)
        with self._lock:
            fut = self._in_flight.pop(key, None)
        if fut is not None and not fut.done():
            fut.set_result((False, {}))

    # ---- 收件箱操作 ---------------------------------------------------------------

    @staticmethod
    def _row_to_item(
        row: tuple[Any, ...],
        *,
        uploads_dir: Path | None = None,
        root: Path | None = None,
    ) -> InboxItem:
        (
            session_id,
            item_id,
            state,
            origin,
            text,
            attachments_json,
            request_id,
            turn_id,
            _seq,
            note,
            created_at,
            _updated_at,
        ) = row
        try:
            parsed_state = InboxState(str(state))
        except ValueError:
            parsed_state = InboxState.STAGED
        parsed_origin: Literal["user", "recovered"] = (
            "recovered" if str(origin) == "recovered" else "user"
        )
        return InboxItem(
            id=str(item_id),
            state=parsed_state,
            origin=parsed_origin,
            text=str(text),
            attachments=_parse_attachments(
                str(attachments_json), str(session_id), uploads_dir=uploads_dir, root=root
            ),
            request_id=str(request_id),
            turn_id=str(turn_id),
            note=str(note),
            created_at=float(created_at),
        )

    def list_items(
        self,
        session_id: str,
        *,
        states: Sequence[InboxState] | None = None,
        uploads_dir: Path | None = None,
        root: Path | None = None,
    ) -> list[InboxItem]:
        """按会话列出收件箱条目（按 seq 升序）；可按状态过滤。"""
        if states is not None and not states:
            return []
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return []
            try:
                sql = (
                    "SELECT session_id, item_id, state, origin, text, attachments_json, "
                    "request_id, turn_id, seq, note, created_at, updated_at "
                    "FROM inbox_items WHERE session_id = ?"
                )
                params: list[Any] = [session_id]
                if states is not None:
                    values = [InboxState(state).value for state in states]
                    marks = ",".join("?" for _ in values)
                    sql += f" AND state IN ({marks})"
                    params.extend(values)
                sql += " ORDER BY seq ASC, created_at ASC, item_id ASC"
                rows = conn.execute(sql, params).fetchall()
            except sqlite3.Error:
                return []
        return [self._row_to_item(row, uploads_dir=uploads_dir, root=root) for row in rows]

    def save_staged(self, session_id: str, items: Sequence[Any]) -> None:
        """整表保存会话当前 staged 列表（不影响 queued / claimed 条目）。"""
        now = time.time()
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return
            try:
                existing_rows = conn.execute(
                    """
                    SELECT item_id, created_at, request_id, turn_id, note, origin
                    FROM inbox_items
                    WHERE session_id = ? AND state = 'staged'
                    """,
                    (session_id,),
                ).fetchall()
                existing = {
                    str(row[0]): (
                        float(row[1]),
                        str(row[2] or ""),
                        str(row[3] or ""),
                        str(row[4] or ""),
                        str(row[5] or "user"),
                    )
                    for row in existing_rows
                }
                conn.execute(
                    "DELETE FROM inbox_items WHERE session_id = ? AND state = 'staged'",
                    (session_id,),
                )
                for seq, item in enumerate(items, start=1):
                    item_id = str(_item_field(item, "id", "") or f"stg_{seq}")
                    previous = existing.get(item_id)
                    text = str(_item_field(item, "text", "") or "")
                    attachments = _item_field(item, "attachments", ()) or ()
                    if _item_has_field(item, "origin"):
                        origin_raw = str(_item_field(item, "origin", "user") or "user")
                        origin = "recovered" if origin_raw == "recovered" else "user"
                    else:
                        origin = previous[4] if previous is not None else "user"
                    if _item_has_field(item, "note"):
                        note = str(_item_field(item, "note", "") or "")
                    else:
                        note = previous[3] if previous is not None else ""
                    request_id = str(
                        _item_field(item, "request_id", "")
                        or (previous[1] if previous is not None else "")
                    )
                    turn_id = str(
                        _item_field(item, "turn_id", "")
                        or (previous[2] if previous is not None else "")
                    )
                    created_at = previous[0] if previous is not None else now
                    encoded = json.dumps(
                        [_serialize_attachment(att) for att in attachments],
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO inbox_items (
                            session_id, item_id, state, origin, text, attachments_json,
                            request_id, turn_id, seq, note, created_at, updated_at
                        ) VALUES (?, ?, 'staged', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session_id,
                            item_id,
                            origin,
                            text,
                            encoded,
                            request_id,
                            turn_id,
                            seq,
                            note,
                            created_at,
                            now,
                        ),
                    )
                conn.commit()
            except sqlite3.Error:
                self._rollback_locked(conn)
                _log.warning("保存暂存区失败 session=%s", session_id, exc_info=True)

    def enqueue(
        self,
        session_id: str,
        *,
        text: str,
        attachments: Sequence[Attachment] = (),
        request_id: str = "",
    ) -> InboxItem:
        """新增一条 queued 排队消息并返回持久化条目。"""
        now = time.time()
        item_id = f"req_{secrets.token_hex(6)}"
        encoded = json.dumps(
            [_serialize_attachment(att) for att in attachments],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        with self._lock:
            conn = self._ensure_conn_locked()
            seq = 1
            if conn is not None:
                try:
                    row = conn.execute(
                        "SELECT COALESCE(MAX(seq), 0) + 1 FROM inbox_items WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
                    seq = int(row[0]) if row and row[0] is not None else 1
                    conn.execute(
                        """
                        INSERT INTO inbox_items (
                            session_id, item_id, state, origin, text, attachments_json,
                            request_id, turn_id, seq, note, created_at, updated_at
                        ) VALUES (?, ?, 'queued', 'user', ?, ?, ?, '', ?, '', ?, ?)
                        """,
                        (
                            session_id,
                            item_id,
                            text,
                            encoded,
                            request_id,
                            seq,
                            now,
                            now,
                        ),
                    )
                    conn.commit()
                except sqlite3.Error:
                    self._rollback_locked(conn)
                    _log.warning("入队收件箱失败 session=%s", session_id, exc_info=True)
        return InboxItem(
            id=item_id,
            state=InboxState.QUEUED,
            origin="user",
            text=text,
            attachments=tuple(attachments),
            request_id=request_id,
            created_at=now,
        )

    def _claim_row(self, session_id: str, item_id: str, *, turn_id: str) -> InboxItem | None:
        now = time.time()
        updated: tuple[Any, ...] | None = None
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    """
                    SELECT session_id, item_id, state, origin, text, attachments_json,
                           request_id, turn_id, seq, note, created_at, updated_at
                    FROM inbox_items WHERE session_id = ? AND item_id = ?
                    """,
                    (session_id, item_id),
                ).fetchone()
                if row is None:
                    return None
                conn.execute(
                    """
                    UPDATE inbox_items SET state = 'claimed', turn_id = ?, updated_at = ?
                    WHERE session_id = ? AND item_id = ?
                    """,
                    (turn_id, now, session_id, item_id),
                )
                conn.commit()
                updated = conn.execute(
                    """
                    SELECT session_id, item_id, state, origin, text, attachments_json,
                           request_id, turn_id, seq, note, created_at, updated_at
                    FROM inbox_items WHERE session_id = ? AND item_id = ?
                    """,
                    (session_id, item_id),
                ).fetchone()
            except sqlite3.Error:
                self._rollback_locked(conn)
                return None
        return self._row_to_item(updated) if updated is not None else None

    def claim_item(self, session_id: str, item_id: str, *, turn_id: str = "") -> InboxItem | None:
        """把指定条目（staged/queued）标记为 claimed；用于把暂存/队列消息投入运行。"""
        return self._claim_row(session_id, item_id, turn_id=turn_id)

    def claim_next(self, session_id: str, *, turn_id: str) -> InboxItem | None:
        """取最早一条 queued 消息并标记为 claimed。"""
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    """
                    SELECT item_id FROM inbox_items
                    WHERE session_id = ? AND state = 'queued'
                    ORDER BY seq ASC, created_at ASC, item_id ASC LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
            except sqlite3.Error:
                return None
        if row is None:
            return None
        return self._claim_row(session_id, str(row[0]), turn_id=turn_id)

    def complete(self, session_id: str, item_id: str) -> None:
        """完成并移除一条已消费条目（claimed/staged/queued 均可清理）。"""
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return
            try:
                conn.execute(
                    "DELETE FROM inbox_items WHERE session_id = ? AND item_id = ?",
                    (session_id, item_id),
                )
                conn.commit()
            except sqlite3.Error:
                self._rollback_locked(conn)

    def remove(self, session_id: str, item_id: str) -> bool:
        """删除单条收件箱条目，返回是否确有删除。"""
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return False
            try:
                cursor = conn.execute(
                    "DELETE FROM inbox_items WHERE session_id = ? AND item_id = ?",
                    (session_id, item_id),
                )
                conn.commit()
                return cursor.rowcount > 0
            except sqlite3.Error:
                self._rollback_locked(conn)
                return False

    def clear_queue(self, session_id: str) -> int:
        """删除会话所有 queued 条目，返回清理条数。"""
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return 0
            try:
                cursor = conn.execute(
                    "DELETE FROM inbox_items WHERE session_id = ? AND state = 'queued'",
                    (session_id,),
                )
                conn.commit()
                return cursor.rowcount
            except sqlite3.Error:
                self._rollback_locked(conn)
                return 0

    def blocks_session_deletion(self, session_id: str) -> bool:
        """Fail closed if pending inbox state cannot be checked."""
        with self._lock:
            if any(key[0] == session_id for key in self._in_flight):
                return True
            conn = self._ensure_conn_locked()
            if conn is None:
                return self._persist
            try:
                return (
                    conn.execute(
                        "SELECT 1 FROM inbox_items WHERE session_id = ? LIMIT 1",
                        (session_id,),
                    ).fetchone()
                    is not None
                )
            except sqlite3.Error:
                return True

    def delete_session(self, session_id: str) -> None:
        """删除会话的全部收件箱条目与幂等缓存。"""
        pending_keys: list[tuple[str, str]] = []
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return
            try:
                conn.execute("DELETE FROM inbox_items WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM input_idempotency WHERE session_id = ?", (session_id,))
                conn.commit()
            except sqlite3.Error:
                self._rollback_locked(conn)
            for key in [key for key in self._completed if key[0] == session_id]:
                self._completed.pop(key, None)
            pending_keys = [key for key in self._in_flight if key[0] == session_id]
        for key in pending_keys:
            self.abort_idempotent(*key)

    def has_unsettled(self, session_id: str) -> bool:
        """会话是否存在 queued / claimed 状态条目（用于快照快路径判断是否必须先恢复）。"""
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return False
            try:
                row = conn.execute(
                    """
                    SELECT 1 FROM inbox_items
                    WHERE session_id = ? AND state IN ('queued', 'claimed') LIMIT 1
                    """,
                    (session_id,),
                ).fetchone()
                return row is not None
            except sqlite3.Error:
                return False

    def list_staged_summaries(self, session_id: str) -> list[dict[str, Any]]:
        """零上传目录 IO 返回暂存条目的前端摘要（供磁盘快照快路径使用）。"""
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return []
            try:
                rows = conn.execute(
                    """
                    SELECT item_id, text, origin, note, attachments_json
                    FROM inbox_items
                    WHERE session_id = ? AND state = 'staged'
                    ORDER BY seq ASC, created_at ASC, item_id ASC
                    """,
                    (session_id,),
                ).fetchall()
            except sqlite3.Error:
                return []
        summaries: list[dict[str, Any]] = []
        for item_id, text, origin, note, attachments_json in rows:
            try:
                raw_atts = json.loads(attachments_json or "[]")
            except ValueError:
                raw_atts = []
            data: dict[str, Any] = {
                "id": str(item_id),
                "text": str(text),
                "origin": "recovered" if str(origin) == "recovered" else "user",
            }
            if note:
                data["note"] = str(note)
            data.update(_summary_from_attachments(raw_atts))
            summaries.append(data)
        return summaries

    # ---- 崩溃降级恢复（绝不自动执行） -------------------------------------------------

    def recover_to_staged(
        self,
        session_id: str,
        *,
        interrupted_claim: TurnClaim | None = None,
    ) -> list[InboxItem]:
        """把残留 queued / claimed 条目降级为待确认的 staged 恢复条（绝不自动执行）。

        同时把会话里已有的 staged 条目标记为 origin='recovered'：重启后任何幸存条目都需用户确认，
        不能再被后续回合自动发送。若存在 interrupted_claim 且尚未有对应恢复条，补写一条提示条目。
        """
        now = time.time()
        claim_preview = ""
        claim_request_id = ""
        claim_turn_id = ""
        if interrupted_claim is not None:
            claim_preview = " ".join((interrupted_claim.user_preview or "").split())[:200]
            claim_request_id = interrupted_claim.request_id or ""
            claim_turn_id = interrupted_claim.turn_id or ""

        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return []
            try:
                conn.execute(
                    """
                    UPDATE inbox_items
                    SET state = 'staged', origin = 'recovered',
                        note = CASE WHEN note = '' THEN ? ELSE note END,
                        updated_at = ?
                    WHERE session_id = ? AND state IN ('queued', 'claimed')
                    """,
                    (RECOVERED_ITEM_NOTE, now, session_id),
                )
                conn.execute(
                    """
                    UPDATE inbox_items
                    SET origin = 'recovered',
                        note = CASE WHEN note = '' THEN ? ELSE note END,
                        updated_at = ?
                    WHERE session_id = ? AND state = 'staged'
                    """,
                    (RECOVERED_ITEM_NOTE, now, session_id),
                )
                if interrupted_claim is not None:
                    rows = conn.execute(
                        """
                        SELECT item_id, origin, text, request_id
                        FROM inbox_items WHERE session_id = ? AND state = 'staged'
                        """,
                        (session_id,),
                    ).fetchall()
                    duplicate = False
                    for _item_id, origin, text, request_id in rows:
                        if str(origin) != "recovered":
                            continue
                        if claim_request_id and str(request_id) == claim_request_id:
                            duplicate = True
                            break
                        if (
                            not claim_request_id
                            and claim_preview
                            and " ".join(str(text).split())[:200] == claim_preview
                        ):
                            duplicate = True
                            break
                    if not duplicate and (claim_preview or claim_request_id):
                        seq_row = conn.execute(
                            "SELECT COALESCE(MAX(seq), 0) + 1 FROM inbox_items "
                            "WHERE session_id = ?",
                            (session_id,),
                        ).fetchone()
                        seq = int(seq_row[0]) if seq_row and seq_row[0] is not None else 1
                        text_value = claim_preview or "（上次中断的输入）"
                        conn.execute(
                            """
                            INSERT INTO inbox_items (
                                session_id, item_id, state, origin, text, attachments_json,
                                request_id, turn_id, seq, note, created_at, updated_at
                            ) VALUES (?, ?, 'staged', 'recovered', ?, '[]', ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                session_id,
                                f"req_{secrets.token_hex(6)}",
                                text_value,
                                claim_request_id,
                                claim_turn_id,
                                seq,
                                RECOVERED_ITEM_NOTE,
                                now,
                                now,
                            ),
                        )
                conn.commit()
            except sqlite3.Error:
                self._rollback_locked(conn)
                _log.warning("恢复收件箱失败 session=%s", session_id, exc_info=True)
                return []
        return self.list_items(session_id, states=[InboxState.STAGED])

    def close(self) -> None:
        for key in list(self._in_flight):
            self.abort_idempotent(key[0], key[1])
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.close()
                self._conn = None
                self._db_path_str = ""
