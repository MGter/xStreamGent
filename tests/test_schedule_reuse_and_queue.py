"""验证定时任务专属会话复用（reuse）与目标会话繁忙时自动入队。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent import scheduler as sched
from xsgent.agent.session import SessionStore
from xsgent.config import Settings
from xsgent.web.hub import Hub


def test_normalize_task_defaults_to_reuse_and_preserves_legacy_json(tmp_path: Path) -> None:
    new_task = sched.normalize_task(
        {"name": "巡检", "prompt": "check logs", "kind": "interval", "interval_seconds": 600}
    )
    assert new_task.session_mode == "reuse"
    assert new_task.session_id is None

    # 旧版 schedules.json 没有 session_mode 字段：无 session_id 保持 new，有 session_id 保持 session
    legacy_path = tmp_path / "schedules.json"
    legacy_path.write_text(
        json.dumps(
            {
                "schedules": [
                    {
                        "id": "sch_legacy1",
                        "name": "legacy-new",
                        "prompt": "p1",
                        "kind": "interval",
                        "interval_seconds": 600,
                    },
                    {
                        "id": "sch_legacy2",
                        "name": "legacy-sess",
                        "prompt": "p2",
                        "kind": "interval",
                        "interval_seconds": 600,
                        "session_id": "sess_abc",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    loaded = sched.load_schedules(legacy_path)
    assert [t.session_mode for t in loaded] == ["new", "session"]


def test_reuse_mode_binds_dedicated_session_and_enqueues_when_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    settings = Settings(api_key=SecretStr("test-key"), model="gpt-5")
    store = SessionStore(tmp_path / "sessions")
    hub = Hub(settings=settings, root=tmp_path, store=store)

    task = sched.normalize_task(
        {
            "name": "日报复用",
            "prompt": "生成今日状态",
            "kind": "interval",
            "interval_seconds": 600,
            "workspace": str(tmp_path),
            "session_mode": "reuse",
        }
    )
    sched.save_schedules([task])
    hub.schedules = [task]

    started_calls: list[tuple[str, str]] = []

    def _fake_start_input(view: Any, text: str, **kwargs: Any) -> None:
        started_calls.append((view.session.id, text))
        view.state = "done"
        view.task = None

    monkeypatch.setattr(hub, "_start_input", _fake_start_input)

    async def _run() -> None:
        # 第 1 次触发：自动新建专属会话并写回 task.session_id
        await hub._run_schedule(task.id, manual=True)
        saved_after_1 = sched.load_schedules()[0]
        assert saved_after_1.session_mode == "reuse"
        assert saved_after_1.session_id is not None
        first_sid = saved_after_1.session_id
        assert started_calls == [(first_sid, "生成今日状态")]

        # 第 2 次触发：直接复用同一条专属会话，不再新建
        await hub._run_schedule(task.id, manual=True)
        assert len(started_calls) == 2
        assert started_calls[1] == (first_sid, "生成今日状态")

        # 第 3 次触发时目标会话正在运行：入队等待而不是跳过
        view = await hub._open(first_sid)
        busy_task: asyncio.Task[None] = asyncio.create_task(asyncio.sleep(10))
        view.task = busy_task
        try:
            scheduled = asyncio.create_task(hub._run_schedule(task.id, manual=True))
            for _ in range(100):
                if view.queue:
                    break
                await asyncio.sleep(0.01)
            assert list(view.queue) == ["生成今日状态"]
            saved_after_3 = sched.load_schedules()[0]
            assert saved_after_3.last_status == "queued"
            assert not scheduled.done()
            # Clearing a queued input does not count as a successful turn.
            hub._clear_queue(view)
            await asyncio.wait_for(scheduled, 2)
            assert sched.load_schedules()[0].last_status == "skipped"
        finally:
            busy_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await busy_task

    asyncio.run(_run())
