"""会话 Freezing（暂停/恢复）控制器、斜杠命令与子进程暂停测试。"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

import pytest

from xsgent.agent.freeze import SessionFreezeController, SessionFreezeRegistry


async def test_freeze_controller_pauses_and_resumes_coroutine() -> None:
    ctl = SessionFreezeController("sess-freeze-1")
    assert not ctl.is_frozen
    assert await ctl.wait_if_frozen() == 0.0

    assert ctl.freeze(reason="人工检查") is True
    assert ctl.freeze(reason="重复冻结") is False
    assert ctl.is_frozen
    assert ctl.reason == "重复冻结"

    resumed = False

    async def worker() -> float:
        nonlocal resumed
        waited = await ctl.wait_if_frozen()
        resumed = True
        return waited

    task = asyncio.create_task(worker())
    await asyncio.sleep(0.03)
    assert not resumed

    duration = ctl.unfreeze()
    waited = await task
    assert resumed is True
    assert not ctl.is_frozen
    assert duration >= 0.02
    assert waited >= 0.02
    assert ctl.total_frozen_seconds >= 0.02


@pytest.mark.skipif(os.name != "posix", reason="SIGSTOP/SIGCONT 仅在 POSIX 平台可用")
def test_freeze_controller_signals_posix_child_process() -> None:
    ctl = SessionFreezeController("sess-freeze-proc")
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        start_new_session=True,
    )
    try:
        ctl.register_pid(proc.pid)
        assert ctl.snapshot()["tracked_pids"] == 1
        assert ctl.freeze("inspect") is True
        assert ctl.is_frozen
        ctl.unfreeze()
        assert not ctl.is_frozen
        assert proc.poll() is None
    finally:
        ctl.unregister_pid(proc.pid)
        proc.terminate()
        proc.wait(timeout=5)


def test_freeze_registry_tracks_multiple_sessions() -> None:
    reg = SessionFreezeRegistry()
    s1 = reg.freeze("s1", reason="等待确认")
    assert s1["frozen"] is True
    assert s1["changed"] is True
    assert reg.is_frozen("s1") is True
    assert len(reg.list_frozen()) == 1

    u1 = reg.unfreeze("s1")
    assert u1["frozen"] is False
    assert reg.is_frozen("s1") is False
    assert reg.list_frozen() == []

    # 对未登记的会话解冻应安全返回
    u2 = reg.unfreeze("unknown")
    assert u2["frozen"] is False
    assert u2["changed"] is False
