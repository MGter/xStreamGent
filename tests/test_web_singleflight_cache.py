"""Web 只读接口 Singleflight 并发合并与指纹缓存测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from xsgent.web.read_cache import (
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
    forced = await cache.get_or_compute(
        "audit:multi:14d", "fp-2", compute, force_refresh=True
    )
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
