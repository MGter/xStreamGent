"""Web 输入请求的业务级 ``request_id`` 幂等去重存储。

按 ``(session_id, request_id)`` 维度提供内存 LRU + 可选 SQLite WAL 持久化去重，
并在并发场景下通过 ``asyncio.Future`` 合并同 ``request_id`` 的在途请求。
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import hashlib
import json
import os
import sqlite3
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any

from xsgent.paths import xsgent_home

DEFAULT_TTL_SECONDS = 3600.0
DEFAULT_MAX_ENTRIES = 2048


class InputIdempotencyStore:
    """支持并发合并、TTL 过期、LRU 上限与跨重启持久化的幂等去重表。"""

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
        self._completed: OrderedDict[tuple[str, str], tuple[float, dict[str, Any]]] = OrderedDict()
        self._in_flight: dict[tuple[str, str], asyncio.Future[tuple[bool, dict[str, Any]]]] = {}
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._db_path_str: str = ""

    def _db_path(self) -> Path:
        digest = hashlib.sha256(os.fsencode(str(self._sessions_dir))).hexdigest()[:16]
        return xsgent_home() / "cache" / f"web-idempotency-{digest}.sqlite3"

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
            conn.commit()
            self._conn = conn
            self._db_path_str = target_str
            return conn
        except (OSError, sqlite3.Error):
            return None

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
                    conn.execute(
                        "DELETE FROM input_idempotency WHERE created_at < ?",
                        (cutoff,),
                    )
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
                pass

    def _remember_memory(
        self, key: tuple[str, str], created_at: float, result: dict[str, Any]
    ) -> None:
        self._completed[key] = (created_at, copy.deepcopy(result))
        self._completed.move_to_end(key)
        while len(self._completed) > self._max_entries:
            self._completed.popitem(last=False)

    async def begin(self, session_id: str, request_id: str) -> tuple[bool, dict[str, Any] | None]:
        """登记一次请求尝试。

        返回 ``(is_duplicate, cached_result)``：
        - 命中已完成记录或等待中的并发首请求成功完成 -> ``(True, result)``；
        - 首次登记（或等待的并发首请求失败中止后重新获胜）-> ``(False, None)``。
        """
        key = (session_id, request_id)
        loop = asyncio.get_running_loop()
        while True:
            now = time.time()
            entry = self._completed.get(key)
            if entry is not None:
                created_at, cached = entry
                if not self._is_expired(created_at, now):
                    self._completed.move_to_end(key)
                    return True, copy.deepcopy(cached)
                self._completed.pop(key, None)

            inflight = self._in_flight.get(key)
            if inflight is not None:
                committed, cached = await asyncio.shield(inflight)
                if committed:
                    return True, copy.deepcopy(cached)
                continue  # 首请求已 abort，回到循环顶部重新竞争执行权

            disk_cached = self._lookup_disk(session_id, request_id, now)
            if disk_cached is not None:
                self._remember_memory(key, now, disk_cached)
                return True, copy.deepcopy(disk_cached)

            self._in_flight[key] = loop.create_future()
            return False, None

    def commit(self, session_id: str, request_id: str, result: dict[str, Any]) -> None:
        """提交请求执行结果并唤醒所有并发等待同一 ``request_id`` 的请求。"""
        key = (session_id, request_id)
        now = time.time()
        snapshot = copy.deepcopy(result)
        self._remember_memory(key, now, snapshot)
        self._store_disk(session_id, request_id, snapshot, now)
        fut = self._in_flight.pop(key, None)
        if fut is not None and not fut.done():
            fut.set_result((True, snapshot))

    def abort(self, session_id: str, request_id: str) -> None:
        """首请求校验失败或异常退出时清除在途标记，允许调用方修正后重试。"""
        key = (session_id, request_id)
        fut = self._in_flight.pop(key, None)
        if fut is not None and not fut.done():
            fut.set_result((False, {}))

    def close(self) -> None:
        for key in list(self._in_flight):
            self.abort(key[0], key[1])
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.close()
                self._conn = None
                self._db_path_str = ""
