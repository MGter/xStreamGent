"""受限并发执行：20 并发、单点失败隔离、限流与超时分类。"""

from __future__ import annotations

import asyncio
import time

import pytest

from xsgent.agent.parallel import run_bounded
from xsgent.errors import ErrorKind, NeedsHumanError


async def test_runs_twenty_tools_concurrently_and_isolates_failure() -> None:
    """20 个调用真并发；其中一个失败不影响其余 19 个，结果顺序保持不变。"""
    active = 0
    peak = 0

    def make_ok(index: int):
        async def call() -> str:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.05)
                return f"ok-{index}"
            finally:
                active -= 1

        return call

    async def bad_call() -> str:
        raise ValueError("第 7 个坏了")

    calls = [bad_call if index == 7 else make_ok(index) for index in range(20)]
    started = time.monotonic()
    outcomes = await run_bounded(calls, max_concurrency=20, timeout=2.0)
    elapsed = time.monotonic() - started

    assert len(outcomes) == 20
    assert [outcome.index for outcome in outcomes] == list(range(20))
    assert outcomes[7].ok is False
    assert outcomes[7].kind is ErrorKind.NON_RETRYABLE
    assert "第 7 个坏了" in (outcomes[7].error or "")
    assert all(
        outcome.ok and outcome.value == f"ok-{i}"
        for i, outcome in enumerate(outcomes)
        if i != 7
    )
    assert peak == 19  # 19 个成功调用同时在跑，失败的不占并发槽
    assert elapsed < 0.85  # 如果串行至少 19 * 0.05 = 0.95s（留出 xdist 并行调度余量）


async def test_semaphore_limits_concurrency() -> None:
    active = 0
    peak = 0

    async def call() -> str:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.02)
        active -= 1
        return "ok"

    outcomes = await run_bounded([call] * 9, max_concurrency=3)
    assert all(outcome.ok for outcome in outcomes)
    assert peak <= 3


async def test_timeout_and_error_kinds() -> None:
    async def slow() -> str:
        await asyncio.sleep(1.0)
        return "late"

    async def needs_human() -> str:
        raise NeedsHumanError("需要审批")

    async def connection() -> str:
        raise ConnectionError("网络断开")

    outcomes = await run_bounded([slow, needs_human, connection], timeout=0.05)
    assert outcomes[0].ok is False and outcomes[0].kind is ErrorKind.RETRYABLE
    assert outcomes[1].kind is ErrorKind.NEEDS_HUMAN
    assert outcomes[2].kind is ErrorKind.RETRYABLE


async def test_rejects_invalid_concurrency() -> None:
    with pytest.raises(ValueError, match="max_concurrency"):
        await run_bounded([], max_concurrency=0)
