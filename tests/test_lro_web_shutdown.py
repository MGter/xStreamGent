"""Synthetic fault injection for scheduler and preview resource lifetimes."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest
from pydantic import SecretStr

from xsgent.agent import scheduler as sched
from xsgent.agent.session import SessionStore
from xsgent.config import Settings
from xsgent.web.hub import Hub
from xsgent.web.preview import OfficePdfCache, PreviewError


def test_schedule_recovery_does_not_replay_once_or_touch_live_run(tmp_path, monkeypatch):
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    now = time.time()
    once = sched.normalize_task(
        {
            "name": "once",
            "prompt": "task",
            "kind": "once",
            "runAt": datetime.fromtimestamp(now + 60).isoformat(),
        }
    ).model_copy(update={"enabled": False, "next_run_at": None, "last_status": "running"})
    periodic = sched.normalize_task(
        {"name": "periodic", "prompt": "task", "kind": "interval", "interval_seconds": 60}
    ).model_copy(update={"last_status": "queued"})
    sched.save_schedules([once, periodic])
    with sched.schedule_run_lock(periodic.id) as held:
        assert held
        tasks, _ = sched.recover_interrupted_schedules()
        assert tasks[0].last_status == "interrupted"
        assert not tasks[0].enabled and tasks[0].next_run_at is None
        assert tasks[1].last_status == "queued"
    tasks, _ = sched.recover_interrupted_schedules()
    assert tasks[1].last_status == "interrupted"
    assert tasks[1].next_run_at == periodic.next_run_at


@pytest.mark.asyncio
@pytest.mark.parametrize("end_state", ["done", "failed"])
async def test_schedule_waits_for_real_queued_turn(tmp_path, monkeypatch, end_state):
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    hub = Hub(
        settings=Settings(api_key=SecretStr("test-key"), model="gpt-5"),
        root=tmp_path,
        store=SessionStore(tmp_path / "sessions"),
    )
    view = await hub._open(hub._create(tmp_path).id)
    task = sched.normalize_task(
        {
            "name": "scheduled",
            "prompt": "test",
            "kind": "interval",
            "interval_seconds": 60,
            "session_mode": "session",
            "session_id": view.session.id,
        }
    )
    sched.save_schedules([task])
    hub.schedules = [task]
    busy = asyncio.Event()
    released = asyncio.Event()

    async def execute(view, text, **kwargs):
        if text == "busy":
            await busy.wait()
        else:
            await released.wait()
            view.state = end_state

    monkeypatch.setattr(hub, "_execute_turn", execute)
    monkeypatch.setattr(hub, "_start_suggestions", lambda *_: None)
    hub._start_input(view, "busy")
    scheduled = hub._spawn(hub._run_schedule(task.id, manual=True), "schedule-test")
    try:
        for _ in range(100):
            if view.queue:
                break
            await asyncio.sleep(0.01)
        assert sched.load_schedules()[0].last_status == "queued"
        assert not scheduled.done()
        busy.set()
        for _ in range(100):
            if sched.load_schedules()[0].last_status == "running":
                break
            await asyncio.sleep(0.01)
        assert sched.load_schedules()[0].last_status == "running"
        assert not scheduled.done()
        released.set()
        await asyncio.wait_for(scheduled, 2)
        assert sched.load_schedules()[0].last_status == ("ok" if end_state == "done" else "failed")
    finally:
        await hub.aclose()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="Linux process-group fault injection")
@pytest.mark.parametrize("stop", ["timeout", "cancel", "close"])
async def test_office_preview_kills_descendant_before_cleaning(tmp_path, monkeypatch, stop):
    from xsgent.web import preview

    marker = tmp_path / "descendant"
    fake = tmp_path / "fake-soffice"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"Path({str(marker)!r}).write_text(str(child.pid) + '\\n' + "
        "str(Path(sys.argv[sys.argv.index('--outdir')+1]).parent))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    monkeypatch.setattr(preview, "find_libreoffice", lambda: str(fake))
    monkeypatch.setattr(preview, "OFFICE_PDF_TIMEOUT_SECONDS", 0.7 if stop == "timeout" else 30)
    source = tmp_path / "source.doc"
    source.write_bytes(b"synthetic document")
    cache = OfficePdfCache()
    task = asyncio.create_task(cache.convert(source, 1, source.stat().st_size))
    pid = None
    try:
        for _ in range(200):
            if marker.exists():
                break
            await asyncio.sleep(0.01)
        pid_str, profile = marker.read_text().splitlines()
        pid = int(pid_str)
        if stop == "close":
            await cache.aclose()
        elif stop == "cancel":
            task.cancel()
        with pytest.raises(PreviewError if stop == "timeout" else asyncio.CancelledError):
            await task
        stat = Path(f"/proc/{pid}/stat")
        for _ in range(100):
            if not stat.exists() or stat.read_text().split()[2] == "Z":
                break
            await asyncio.sleep(0.01)
        assert not stat.exists() or stat.read_text().split()[2] == "Z"
        assert not Path(profile).exists()
    finally:
        await cache.aclose()
        if pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, 9)


@pytest.mark.asyncio
async def test_shutdown_retains_queued_input_and_interrupts_schedule(tmp_path, monkeypatch):
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    store = SessionStore(tmp_path / "sessions")
    settings = Settings(api_key=SecretStr("test-key"), model="gpt-5")
    hub = Hub(settings=settings, root=tmp_path, store=store)
    view = await hub._open(hub._create(tmp_path).id)
    task = sched.normalize_task(
        {
            "name": "scheduled",
            "prompt": "pending",
            "kind": "interval",
            "interval_seconds": 60,
            "session_mode": "session",
            "session_id": view.session.id,
        }
    )
    sched.save_schedules([task])
    hub.schedules = [task]
    calls = []

    async def execute(view, text, **kwargs):
        calls.append(text)
        await asyncio.sleep(60)

    monkeypatch.setattr(hub, "_execute_turn", execute)
    hub._start_input(view, "busy")
    hub._spawn(hub._run_schedule(task.id, manual=True), "schedule-test")
    for _ in range(100):
        if view.queue:
            break
        await asyncio.sleep(0.01)
    assert sched.load_schedules()[0].last_status == "queued"
    await asyncio.wait_for(hub.aclose(), 3)
    assert calls == ["busy"]
    assert sched.load_schedules()[0].last_status == "interrupted"
    restarted = Hub(settings=settings, root=tmp_path, store=store)
    try:
        recovered_view = await restarted._open(view.session.id)
        assert [(item.text, item.origin) for item in recovered_view.staged] == [
            ("pending", "recovered")
        ]
    finally:
        await restarted.aclose()
