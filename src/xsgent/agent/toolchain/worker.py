"""不可直接取消的线程工作：取消时先结算 worker，再释放资源所有权。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from threading import Event


async def drain_settled_worker[T](worker: asyncio.Task[T]) -> T:
    """调用方已经进入取消/收尾阶段；返回线程实际结果，不让重复取消截断它。"""
    while not worker.done():
        try:
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            continue
    return worker.result()


async def await_settled_worker[T](
    worker: asyncio.Task[T], *, cancel_event: Event | None = None
) -> T:
    """避免取消等待者时遗留仍在写盘的 worker。

    若 worker 接受取消标志，先通知它停止新的副作用；无论是否接受，
    均等待其自然结束。额外取消请求不允许提前释放资源。
    """
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        if cancel_event is not None:
            cancel_event.set()
        with suppress(Exception, asyncio.CancelledError):
            await drain_settled_worker(worker)
        raise


async def run_thread_settled[**P, T](
    func: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    """运行会触碰临时资源的同步步骤；取消不会越过该步骤的结算边界。"""
    worker = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    return await await_settled_worker(worker)
