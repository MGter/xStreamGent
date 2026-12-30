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
from dataclasses import dataclass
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


@dataclass(eq=False)
class _Flight:
    fingerprint: str
    task: asyncio.Task[Any] | None = None
    waiters: int = 0
    # A queued computation can safely be discarded when nobody needs it.
    # Once running, a to_thread worker may still execute after cancellation.
    started: bool = False


class ReadCacheBusy(RuntimeError):
    """有界计算队列已满；调用者可稍后重试。"""


class SingleflightCache:
    """带代际提交守卫的异步单飞缓存；不同计算由全局槽位限并发。

    每个 key 的最新 _Flight 对象就是提交权令牌。旧任务仍可向原等待者
    返回结果，但在新代启动或显式失效后不得再填充缓存。
    """

    def __init__(
        self, *, max_entries: int = 64, max_inflight: int = 4, max_pending: int = 16
    ) -> None:
        self._max_entries = max(1, max_entries)
        self._cache: OrderedDict[str, tuple[str, Any]] = OrderedDict()
        self._latest: dict[str, _Flight] = {}
        self._tasks: dict[asyncio.Task[Any], _Flight] = {}
        self._closed = False
        self._slots = asyncio.Semaphore(max(1, max_inflight))
        self._max_tasks = max(1, max_inflight) + max(0, max_pending)

    async def get_or_compute(
        self,
        key: str,
        fingerprint: str,
        compute: Callable[[], Awaitable[T]],
        *,
        force_refresh: bool = False,
    ) -> T:
        """相同且有效的计算合并；不同代共享有界 worker 槽位。"""
        if self._closed:
            raise ReadCacheBusy("服务正在停止，无法接纳新的统计任务")
        if not force_refresh:
            cached = self._cache.get(key)
            if cached is not None and cached[0] == fingerprint:
                self._cache.move_to_end(key)
                return cached[1]

        flight = self._latest.get(key)
        if (
            flight is None
            or flight.fingerprint != fingerprint
            or flight.task is None
            or flight.task.done()
        ):
            if len(self._tasks) >= self._max_tasks:
                raise ReadCacheBusy("统计任务较多，请稍后刷新")
            flight = _Flight(fingerprint)
            task = asyncio.create_task(self._run_and_store(key, flight, compute))
            flight.task = task
            self._tasks[task] = flight
            self._latest[key] = flight
            task.add_done_callback(lambda done, owner=flight: self._finish(key, owner, done))
        else:
            task = flight.task

        flight.waiters += 1
        try:
            # 共享的实际 worker 不随任何一个 HTTP 客户端断连而取消。
            return await asyncio.shield(task)
        finally:
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.started and not task.done():
                # 尚未进入工作槽位，没有必须等待结算的底层 worker。
                # 先解除提交权，避免后来的同键请求加入已取消的队列。
                if self._latest.get(key) is flight:
                    self._latest.pop(key, None)
                task.cancel()

    async def _run_and_store(
        self,
        key: str,
        flight: _Flight,
        compute: Callable[[], Awaitable[T]],
    ) -> T:
        async with self._slots:
            flight.started = True
            result = await compute()
            if self._latest.get(key) is flight:
                self._cache[key] = (flight.fingerprint, result)
                self._cache.move_to_end(key)
                while len(self._cache) > self._max_entries:
                    self._cache.popitem(last=False)
            return result

    def _finish(self, key: str, flight: _Flight, task: asyncio.Task[Any]) -> None:
        # 取消发生在 coroutine 开始前时 finally 不会运行，统一在
        # done callback 回收提交权并取走无人等待的异常。
        self._tasks.pop(task, None)
        if self._latest.get(key) is flight:
            self._latest.pop(key, None)
        if not task.cancelled():
            task.exception()

    def invalidate_prefix(self, prefix: str) -> None:
        """使缓存与在途提交权同时失效，旧等待者仍可得到其原结果。"""
        for k in [k for k in self._cache if k.startswith(prefix)]:
            self._cache.pop(k, None)
        for k in [k for k in self._latest if k.startswith(prefix)]:
            self._latest.pop(k, None)

    def clear(self) -> None:
        self._cache.clear()
        self._latest.clear()

    def stop_admission(self) -> None:
        """关闭入口并取消尚未执行的计算；不提前释放运行中的线程资源。"""
        self._closed = True
        self.clear()
        for task, flight in list(self._tasks.items()):
            if not flight.started:
                task.cancel()

    async def aclose(self) -> None:
        """关闭后等待已执行的共享计算结算，包括不可直接取消的线程 worker。"""
        self.stop_admission()
        if not self._tasks:
            return
        drain = asyncio.gather(*self._tasks, return_exceptions=True)
        try:
            await asyncio.shield(drain)
        except asyncio.CancelledError:
            while not drain.done():
                try:
                    await asyncio.shield(drain)
                except asyncio.CancelledError:
                    continue
            raise
