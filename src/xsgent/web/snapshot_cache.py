"""Web 会话快照的本地 SQLite 缓存：按文件 (mtime_ns, size, ino) 与设置指纹校验新鲜度。

仅存储纯 JSON（安全可序列化、无 pickle），让冷重启后打开数 MB 的大历史会话也能亚毫秒命中，
同时后台异步加载完整 ``View`` 以供展开工具详情或发起新回合。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from xsgent.paths import xsgent_home

_SCHEMA_VERSION = 4
_MAX_ROWS = 256


def _create_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS snapshots (
            session_id TEXT PRIMARY KEY,
            mtime_ns INTEGER NOT NULL,
            size INTEGER NOT NULL,
            ino INTEGER NOT NULL,
            manifest_mtime_ns INTEGER NOT NULL DEFAULT 0,
            manifest_size INTEGER NOT NULL DEFAULT 0,
            manifest_ino INTEGER NOT NULL DEFAULT 0,
            schema_v INTEGER NOT NULL,
            settings_sig TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )


class WebSnapshotCache:
    """进程安全、跨重启持久化的 Web 会话快照缓存。"""

    def __init__(self, sessions_dir: Path) -> None:
        self._sessions_dir = sessions_dir
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        self._db_path_str: str = ""

    def _db_path(self) -> Path:
        digest = hashlib.sha256(os.fsencode(str(self._sessions_dir))).hexdigest()[:16]
        return xsgent_home() / "cache" / f"web-snapshots-{digest}.sqlite3"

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
            _create_table(conn)
            cols = {row[1] for row in conn.execute("PRAGMA table_info(snapshots)")}
            if "manifest_mtime_ns" not in cols:
                # 旧缓存的表结构缺少封存清单列：缓存可丢弃，直接重建
                conn.execute("DROP TABLE snapshots")
                _create_table(conn)
            conn.commit()
            self._conn = conn
            self._db_path_str = target_str
            return conn
        except (OSError, sqlite3.Error):
            return None

    def get(
        self,
        session_id: str,
        *,
        mtime_ns: int,
        size: int,
        ino: int,
        settings_sig: str,
        manifest_mtime_ns: int = 0,
        manifest_size: int = 0,
        manifest_ino: int = 0,
    ) -> dict[str, Any] | None:
        """若磁盘会话日志指纹与设置签名完全匹配，返回缓存的快照字典，否则返回 None。"""
        with self._lock:
            if (self._sessions_dir / f"{session_id}.deleted").exists():
                return None
            conn = self._ensure_conn_locked()
            if conn is None:
                return None
            try:
                row = conn.execute(
                    """
                    SELECT payload_json FROM snapshots
                    WHERE session_id = ?
                      AND mtime_ns = ?
                      AND size = ?
                      AND ino = ?
                      AND manifest_mtime_ns = ?
                      AND manifest_size = ?
                      AND manifest_ino = ?
                      AND schema_v = ?
                      AND settings_sig = ?
                    """,
                    (
                        session_id,
                        mtime_ns,
                        size,
                        ino,
                        manifest_mtime_ns,
                        manifest_size,
                        manifest_ino,
                        _SCHEMA_VERSION,
                        settings_sig,
                    ),
                ).fetchone()
            except sqlite3.Error:
                return None
        if not row:
            return None
        try:
            parsed = json.loads(row[0])
            return parsed if isinstance(parsed, dict) else None
        except ValueError:
            return None

    def put(
        self,
        session_id: str,
        *,
        mtime_ns: int,
        size: int,
        ino: int,
        settings_sig: str,
        snapshot: dict[str, Any],
        manifest_mtime_ns: int = 0,
        manifest_size: int = 0,
        manifest_ino: int = 0,
    ) -> None:
        """写入或覆盖一条快照缓存，并按 LRU 裁剪超额旧记录。"""
        try:
            encoded = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return
        now = time.time()
        with self._lock:
            marker = self._sessions_dir / f"{session_id}.deleted"
            if marker.exists():
                return
            conn = self._ensure_conn_locked()
            if conn is None:
                return
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO snapshots (
                        session_id, mtime_ns, size, ino,
                        manifest_mtime_ns, manifest_size, manifest_ino,
                        schema_v, settings_sig, payload_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session_id,
                        mtime_ns,
                        size,
                        ino,
                        manifest_mtime_ns,
                        manifest_size,
                        manifest_ino,
                        _SCHEMA_VERSION,
                        settings_sig,
                        encoded,
                        now,
                    ),
                )
                count_row = conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()
                if count_row and count_row[0] > _MAX_ROWS:
                    conn.execute(
                        """
                        DELETE FROM snapshots WHERE session_id IN (
                            SELECT session_id FROM snapshots
                            ORDER BY updated_at ASC
                            LIMIT ?
                        )
                        """,
                        (count_row[0] - _MAX_ROWS,),
                    )
                conn.commit()
                if marker.exists():
                    conn.execute("DELETE FROM snapshots WHERE session_id = ?", (session_id,))
                    conn.commit()
            except sqlite3.Error:
                pass

    def delete(self, session_id: str) -> None:
        with self._lock:
            conn = self._ensure_conn_locked()
            if conn is None:
                return
            with contextlib.suppress(sqlite3.Error):
                conn.execute("DELETE FROM snapshots WHERE session_id = ?", (session_id,))
                conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.close()
                self._conn = None
                self._db_path_str = ""
