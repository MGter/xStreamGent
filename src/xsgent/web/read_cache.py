"""Web 只读重计算接口的 Singleflight 并发合并与指纹缓存。

用于跨会话 RSI 审计（`/api/audit/multi`）、单会话审计（`/api/audit/data`）、
队列对比（`/api/audit/compare`）及用量总览（`usage.overview`）等高开销只读接口：
1. 相同 `(key, fingerprint)` 的并发请求复用同一个后台计算任务（singleflight），
   避免多次快速点击触发多次全量扫描。
2. 数据源指纹未变时直接命中内存缓存，支持 `force_refresh=True` 显式强刷。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")


def sessions_dir_fingerprint(sessions_dir: Path) -> str:
    """快速扫描会话根目录元数据，生成轻量内容指纹。

    仅读取目录项与一级子目录的 ``stat``（不解压、不读正文），数百个会话耗时约 1–2ms。
    """
    hasher = hashlib.blake2b(digest_size=16)
    try:
        entries = sorted(os.scandir(sessions_dir), key=lambda e: e.name)
    except OSError:
        return "missing"

    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        hasher.update(f"{entry.name}:{st.st_mtime_ns}:{st.st_size};".encode())
        if entry.is_dir(follow_symlinks=False):
            # 检查常见会话文件（活跃日志、封存清单、人工审计记录）的 mtime/size
            for child_name in (
                "events.jsonl",
                "log.jsonl",
                "manifest.json",
                "audit-review.json",
                "meta.json",
            ):
                child = Path(entry.path) / child_name
                try:
                    cst = child.stat()
                except OSError:
                    continue
                hasher.update(f"{child_name}:{cst.st_mtime_ns}:{cst.st_size};".encode())
    return hasher.hexdigest()


def single_session_fingerprint(sessions_dir: Path, session_id: str) -> str:
    """生成单个会话的快速文件指纹（覆盖目录格式与旧单文件格式）。"""
    hasher = hashlib.blake2b(digest_size=16)
    candidates = [
        sessions_dir / f"{session_id}.jsonl",
        sessions_dir / session_id / "events.jsonl",
        sessions_dir / session_id / "log.jsonl",
        sessions_dir / session_id / "manifest.json",
        sessions_dir / session_id / "audit-review.json",
        sessions_dir / session_id / "meta.json",
    ]
    found = False
    for path in candidates:
        try:
            st = path.stat()
        except OSError:
            continue
        found = True
        hasher.update(f"{path.name}:{st.st_mtime_ns}:{st.st_size}:{st.st_ino};".encode())
    return hasher.hexdigest() if found else f"missing:{session_id}"


class SingleflightCache:
    """带并发合并（singleflight）与指纹校验的有界异步内存缓存。"""

    def __init__(self, *, max_entries: int = 64) -> None:
        self._max_entries = max(1, max_entries)
        self._cache: OrderedDict[str, tuple[str, Any]] = OrderedDict()
        self._inflight: dict[tuple[str, str], asyncio.Task[Any]] = {}

    async def get_or_compute(
        self,
        key: str,
        fingerprint: str,
        compute: Callable[[], Awaitable[T]],
        *,
        force_refresh: bool = False,
    ) -> T:
        """命中同指纹缓存则立即返回；否则合并同键并发请求，仅执行一次计算。"""
        if not force_refresh:
            cached = self._cache.get(key)
            if cached is not None and cached[0] == fingerprint:
                self._cache.move_to_end(key)
                return cached[1]

        inflight_key = (key, fingerprint)
        task = self._inflight.get(inflight_key)
        if task is None or task.done():
            task = asyncio.create_task(self._run_and_store(key, fingerprint, compute))
            self._inflight[inflight_key] = task

        # shield 保证单个调用方断连取消时不会误杀同键其他等待者的共享计算
        return await asyncio.shield(task)

    async def _run_and_store(
        self,
        key: str,
        fingerprint: str,
        compute: Callable[[], Awaitable[T]],
    ) -> T:
        inflight_key = (key, fingerprint)
        try:
            result = await compute()
            self._cache[key] = (fingerprint, result)
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_entries:
                self._cache.popitem(last=False)
            return result
        finally:
            if self._inflight.get(inflight_key) is asyncio.current_task():
                self._inflight.pop(inflight_key, None)

    def invalidate_prefix(self, prefix: str) -> None:
        """使指定前缀的缓存条目失效（不影响正在进行的任务，但下次会重算）。"""
        for k in [k for k in self._cache if k.startswith(prefix)]:
            self._cache.pop(k, None)

    def clear(self) -> None:
        self._cache.clear()
