"""Web 只读接口 Singleflight 并发合并与指纹缓存测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from xsgent.web.read_cache import (
    ReadCacheBusy,
    SingleflightCache,
    sessions_dir_fingerprint,
    single_session_fingerprint,
)


async def test_singleflight_merges_concurrent_calls_and_caches_by_fingerprint() -> None:
    cache = SingleflightCache(max_entries=8)
    calls = 0
    gate = asyncio.Event()

    async def compute() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        await gate.wait()
        return {"count": calls}

    tasks = [
        asyncio.create_task(cache.get_or_compute("audit:multi:14d", "fp-1", compute))
        for _ in range(5)
    ]
    await asyncio.sleep(0.02)
    gate.set()
    results = await asyncio.gather(*tasks)

    assert calls == 1
    assert all(r == {"count": 1} for r in results)

    # 相同指纹再次请求直接命中缓存
    cached = await cache.get_or_compute("audit:multi:14d", "fp-1", compute)
    assert cached == {"count": 1}
    assert calls == 1

    # 指纹变化触发重算
    updated = await cache.get_or_compute("audit:multi:14d", "fp-2", compute)
    assert updated == {"count": 2}
    assert calls == 2

    # force_refresh 显式绕过缓存
    forced = await cache.get_or_compute("audit:multi:14d", "fp-2", compute, force_refresh=True)
    assert forced == {"count": 3}
    assert calls == 3


async def test_singleflight_shield_protects_shared_task_from_single_caller_cancel() -> None:
    cache = SingleflightCache(max_entries=8)
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def compute() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "ok"

    t1 = asyncio.create_task(cache.get_or_compute("k", "fp", compute))
    t2 = asyncio.create_task(cache.get_or_compute("k", "fp", compute))
    await started.wait()

    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1

    release.set()
    assert await t2 == "ok"
    assert calls == 1


async def test_singleflight_invalidate_prefix_and_lru_eviction() -> None:
    cache = SingleflightCache(max_entries=2)
    n = 0

    async def compute() -> int:
        nonlocal n
        n += 1
        return n

    assert await cache.get_or_compute("audit:a", "f1", compute) == 1
    assert await cache.get_or_compute("audit:b", "f1", compute) == 2
    assert await cache.get_or_compute("usage:c", "f1", compute) == 3  # 驱逐 audit:a
    assert await cache.get_or_compute("audit:b", "f1", compute) == 2  # 仍命中
    cache.invalidate_prefix("audit:")
    assert await cache.get_or_compute("audit:b", "f1", compute) == 4  # 失效后重算


def test_session_fingerprints_detect_new_and_modified_files(tmp_path: Path) -> None:
    fp0 = sessions_dir_fingerprint(tmp_path)
    sdir = tmp_path / "sess-001"
    sdir.mkdir()
    ev = sdir / "events.jsonl"
    ev.write_text('{"type":"meta"}\n', encoding="utf-8")
    fp1 = sessions_dir_fingerprint(tmp_path)
    sfp1 = single_session_fingerprint(tmp_path, "sess-001")
    assert fp1 != fp0

    ev.write_text('{"type":"meta"}\n{"type":"message"}\n', encoding="utf-8")
    fp2 = sessions_dir_fingerprint(tmp_path)
    sfp2 = single_session_fingerprint(tmp_path, "sess-001")
    assert fp2 != fp1
    assert sfp2 != sfp1


async def test_singleflight_late_old_fingerprint_cannot_overwrite_new() -> None:
    cache = SingleflightCache()
    entered, release = asyncio.Event(), asyncio.Event()
    calls: list[str] = []

    async def old() -> str:
        calls.append("old")
        entered.set()
        await release.wait()
        return "old"

    async def new() -> str:
        calls.append("new")
        return "new"

    older = asyncio.create_task(cache.get_or_compute("audit:k", "old", old))
    try:
        await entered.wait()
        assert await cache.get_or_compute("audit:k", "new", new) == "new"
    finally:
        release.set()
        assert await older == "old"
    assert await cache.get_or_compute("audit:k", "new", new) == "new"
    assert calls == ["old", "new"]


@pytest.mark.parametrize("clear_all", [False, True])
async def test_singleflight_invalidation_revokes_running_generation(clear_all: bool) -> None:
    cache = SingleflightCache()
    entered, release = asyncio.Event(), asyncio.Event()

    async def old() -> str:
        entered.set()
        await release.wait()
        return "old"

    async def new() -> str:
        return "new"

    older = asyncio.create_task(cache.get_or_compute("audit:k", "same", old))
    try:
        await entered.wait()
        if clear_all:
            cache.clear()
        else:
            cache.invalidate_prefix("audit:")
        # Explicit invalidation starts a new task even for the same fingerprint.
        assert await cache.get_or_compute("audit:k", "same", new) == "new"
    finally:
        release.set()
        assert await older == "old"
    assert await cache.get_or_compute("audit:k", "same", new) == "new"


async def test_singleflight_invalidation_without_new_waiter_never_resurrects() -> None:
    cache = SingleflightCache()
    entered, release = asyncio.Event(), asyncio.Event()

    async def old() -> str:
        entered.set()
        await release.wait()
        return "obsolete"

    async def new() -> str:
        return "fresh"

    older = asyncio.create_task(cache.get_or_compute("audit:k", "same", old))
    await entered.wait()
    cache.invalidate_prefix("audit:")
    release.set()
    assert await older == "obsolete"
    assert await cache.get_or_compute("audit:k", "same", new) == "fresh"


async def test_singleflight_bounds_distinct_running_computations_and_drops_orphan_queue() -> None:
    cache = SingleflightCache(max_inflight=2)
    entered = asyncio.Event()
    release = asyncio.Event()
    running = 0
    peak = 0
    invoked: set[int] = set()

    async def work(i: int) -> int:
        nonlocal running, peak
        invoked.add(i)
        running += 1
        peak = max(peak, running)
        if running == 2:
            entered.set()
        try:
            await release.wait()
            return i
        finally:
            running -= 1

    tasks = [
        asyncio.create_task(cache.get_or_compute(str(i), "f", lambda i=i: work(i)))
        for i in range(7)
    ]
    await entered.wait()
    # FIFO or scheduler order is unimportant; choose a definitely queued task.
    queued = next(i for i in range(7) if i not in invoked)
    tasks[queued].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[queued]
    release.set()
    await asyncio.gather(*[t for i, t in enumerate(tasks) if i != queued])
    assert peak == 2
    assert queued not in invoked


async def test_singleflight_bounds_admission_but_allows_shared_waiter() -> None:
    cache = SingleflightCache(max_inflight=1, max_pending=1)
    gate = asyncio.Event()

    async def compute() -> str:
        await gate.wait()
        return "ok"

    first = asyncio.create_task(cache.get_or_compute("first", "fp", compute))
    second = asyncio.create_task(cache.get_or_compute("second", "fp", compute))
    await asyncio.sleep(0)
    shared = asyncio.create_task(cache.get_or_compute("second", "fp", compute))
    await asyncio.sleep(0)
    with pytest.raises(ReadCacheBusy, match="稍后刷新"):
        await cache.get_or_compute("third", "fp", compute)

    gate.set()
    assert await asyncio.gather(first, second, shared) == ["ok", "ok", "ok"]
    assert await cache.get_or_compute("third", "fp", compute) == "ok"


async def test_shutdown_rejects_new_and_drains_started_not_queued() -> None:
    from xsgent.web.read_cache import ReadCacheBusy, SingleflightCache

    cache = SingleflightCache(max_inflight=1, max_pending=2)
    entered, release = asyncio.Event(), asyncio.Event()
    queued_started = False

    async def running() -> str:
        entered.set()
        await release.wait()
        return "finished"

    async def queued() -> str:
        nonlocal queued_started
        queued_started = True
        return "unexpected"

    first = asyncio.create_task(cache.get_or_compute("started", "fp", running))
    await entered.wait()
    second = asyncio.create_task(cache.get_or_compute("queued", "fp", queued))
    await asyncio.sleep(0)
    closing = asyncio.create_task(cache.aclose())
    try:
        await asyncio.sleep(0)
        assert not closing.done()
        with pytest.raises(ReadCacheBusy, match="停止"):
            await cache.get_or_compute("new", "fp", queued)
        with pytest.raises(asyncio.CancelledError):
            await second
        assert not queued_started
    finally:
        release.set()
        await closing
        assert await first == "finished"
