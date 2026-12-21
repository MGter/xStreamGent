"""语言服务器进程管理：按需启动、每个 (命令, 工作区根) 一个进程、进程退出时统一关闭。

所有客户端都跑在一个后台线程的事件循环里，这样不管工具在哪个事件循环里被调用
（CLI、TUI、测试），都能复用同一个服务器进程；进程退出时由 atexit 关闭。
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import threading
from collections.abc import Callable, Coroutine, Sequence
from pathlib import Path
from typing import Any, TypeVar

from xsgent.agent.lsp.client import LspClient, LspError

T = TypeVar("T")
CLOSE_TIMEOUT = 10.0


class LspManager:
    """管理语言服务器连接；线程安全，可以在任意事件循环里调用。"""

    def __init__(self, *, log_dir: Path | None = None) -> None:
        self._log_dir = log_dir
        self._clients: dict[tuple[tuple[str, ...], Path], LspClient] = {}
        self._starting: dict[tuple[tuple[str, ...], Path], asyncio.Future[LspClient]] = {}
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._atexit_registered = False

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._lock:
            if self._loop is None:
                loop = asyncio.new_event_loop()
                thread = threading.Thread(target=loop.run_forever, name="xsgent-lsp", daemon=True)
                thread.start()
                self._loop = loop
                self._thread = thread
                if not self._atexit_registered:
                    atexit.register(self.close)
                    self._atexit_registered = True
            return self._loop

    async def run(self, coro: Coroutine[Any, Any, T]) -> T:
        """在后台循环里执行协程，并在调用方的循环里等待结果。"""
        loop = self._ensure_loop()
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, loop))

    async def with_client(
        self,
        command: Sequence[str],
        root: Path,
        action: Callable[[LspClient], Coroutine[Any, Any, T]],
    ) -> T:
        """取（必要时启动）对应的服务器，在后台循环里对它执行 action。"""

        async def job() -> T:
            client = await self._client(tuple(command), root.resolve())
            return await action(client)

        return await self.run(job())

    async def _client(self, command: tuple[str, ...], root: Path) -> LspClient:
        """（后台循环内）取已启动的客户端；挂掉了就重启；并发调用共用同一次启动。"""
        key = (command, root)
        client = self._clients.get(key)
        if client is not None and client.alive:
            return client
        pending = self._starting.get(key)
        if pending is not None:
            return await asyncio.shield(pending)
        future: asyncio.Future[LspClient] = asyncio.get_running_loop().create_future()
        self._starting[key] = future
        try:
            if client is not None:
                client.kill()
            log_path = None
            if self._log_dir is not None:
                log_path = self._log_dir / f"{Path(command[0]).name}.log"
            client = LspClient(command, root, log_path=log_path)
            try:
                await client.start()
            except BaseException:
                client.kill()
                raise
            self._clients[key] = client
            future.set_result(client)
            return client
        except BaseException as exc:
            future.set_exception(exc if isinstance(exc, Exception) else LspError("启动被取消"))
            future.exception()  # 已经通过 raise 报告给当前调用方，避免“未取回的异常”警告
            raise
        finally:
            self._starting.pop(key, None)

    def close(self) -> None:
        """关闭所有服务器（同步，可在 atexit 里调用）；关闭后仍可再次按需启动。"""
        with self._lock:
            loop, thread = self._loop, self._thread
            self._loop = None
            self._thread = None
        if loop is None:
            return
        clients = list(self._clients.values())
        self._clients.clear()

        async def shutdown_all() -> None:
            await asyncio.gather(*(c.shutdown() for c in clients), return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(shutdown_all(), loop).result(CLOSE_TIMEOUT)
        except Exception:
            for client in clients:
                client.kill()
        loop.call_soon_threadsafe(loop.stop)
        if thread is not None:
            thread.join(timeout=CLOSE_TIMEOUT)
        with contextlib.suppress(RuntimeError):
            loop.close()


_MANAGER: LspManager | None = None


def default_manager() -> LspManager:
    """进程内共享的管理器（日志写到 ~/.xsgent/logs/lsp/）。"""
    global _MANAGER
    if _MANAGER is None:
        from xsgent.config import xsgent_home

        _MANAGER = LspManager(log_dir=xsgent_home() / "logs" / "lsp")
    return _MANAGER
