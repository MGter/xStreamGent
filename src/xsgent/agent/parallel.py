"""受限并发执行：信号量限流、单调用超时、单点失败隔离。

用于一次并发调用多个异步工具（例如 20 个），要求：

- 同时运行的数量不超过 ``max_concurrency``；
- 单个调用抛异常或超时不影响其他调用，结果仍按输入顺序返回；
- 每个失败结果带上统一的三分类 ``ErrorKind``。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from xsgent.errors import ErrorKind, classify_error

AsyncTool = Callable[[], Awaitable[str]]


@dataclass(frozen=True)
class ToolOutcome:
    """一次并发工具调用的结果。"""

    index: int
    ok: bool
    value: str = ""
    error: str | None = None
    kind: ErrorKind | None = None
    seconds: float = 0.0


async def run_bounded(
    calls: Sequence[AsyncTool],
    *,
    max_concurrency: int = 20,
    timeout: float | None = None,
) -> list[ToolOutcome]:
    """并发执行一组无参异步调用，返回与输入等长、顺序一致的结果列表。"""
    if max_concurrency < 1:
        raise ValueError("max_concurrency 必须是正整数")
    semaphore = asyncio.Semaphore(max_concurrency)

    async def run_one(index: int, call: AsyncTool) -> ToolOutcome:
        started = time.monotonic()
        try:
            async with semaphore:
                value = await (asyncio.wait_for(call(), timeout) if timeout is not None else call())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # 单点失败只记录，不取消同批其他调用
            return ToolOutcome(
                index=index,
                ok=False,
                error=f"{type(exc).__name__}: {exc}",
                kind=classify_error(exc),
                seconds=time.monotonic() - started,
            )
        return ToolOutcome(index=index, ok=True, value=value, seconds=time.monotonic() - started)

    return list(await asyncio.gather(*(run_one(index, call) for index, call in enumerate(calls))))
