"""LRO-01 / LRO-11：合成中断与乱序的永久回归。"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest

from xsgent.agent.session import SessionStore
from xsgent.web.read_cache import SingleflightCache


def test_decompress_interrupted_after_active_write_does_not_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.agent.storage import log

    directory = tmp_path / "sessions"
    store = SessionStore(directory, compression="gzip", seal_bytes=1)
    session = store.create(tmp_path)
    session.append_message({"role": "user", "content": "synthetic canary"})
    assert store.seal_if_needed(session.id, force=True).status == "sealed"
    before = store.export_plaintext(session.id)

    def interrupted(*args, **kwargs):
        raise RuntimeError("synthetic interruption after durable active write")

    with monkeypatch.context() as patch:
        patch.setattr(log.shutil, "rmtree", interrupted)
        with contextlib.suppress(RuntimeError):
            store.decompress_session(session.id)

    fresh = SessionStore(directory)
    assert fresh.export_plaintext(session.id) == before
    assert fresh.verify_session(session.id) == []


async def test_singleflight_late_old_generation_never_invalidates_new_cache() -> None:
    cache = SingleflightCache()
    old_started, release_old = asyncio.Event(), asyncio.Event()
    new_calls = 0

    async def old():
        old_started.set()
        await release_old.wait()
        return "old"

    async def new():
        nonlocal new_calls
        new_calls += 1
        return "new"

    old_task = asyncio.create_task(cache.get_or_compute("audit", "old-fp", old))
    try:
        await old_started.wait()
        assert await cache.get_or_compute("audit", "new-fp", new) == "new"
    finally:
        release_old.set()
        await old_task
    assert await cache.get_or_compute("audit", "new-fp", new) == "new"
    assert new_calls == 1
