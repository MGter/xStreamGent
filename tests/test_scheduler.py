"""定时任务（cron / interval / once）解析、持久化与 Hub RPC 测试。"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.agent.session import SessionStore
from xsgent.app import scheduler as sched
from xsgent.config import Settings
from xsgent.web.hub import Client, Hub, HubError


def test_parse_cron_and_next_time() -> None:
    base = datetime(2026, 12, 24, 10, 14, 30).astimezone()  # 周四
    nxt = sched.next_cron_time("*/15 * * * *", base)
    assert (nxt.hour, nxt.minute) == (10, 15)

    nxt2 = sched.next_cron_time("0 9 * * 1-5", base)
    assert nxt2.date() == (base + timedelta(days=1)).date()
    assert (nxt2.hour, nxt2.minute) == (9, 0)

    # 周日 0 和 7 等价
    spec_zero = sched.parse_cron("30 8 * * 0")
    spec_seven = sched.parse_cron("30 8 * * 7")
    assert spec_zero.weekdays == spec_seven.weekdays == frozenset({0})

    # DOM 和 DOW 同时限制时按 OR 匹配
    spec_or = sched.parse_cron("0 0 15 * 1")
    assert spec_or.matches(datetime(2026, 12, 15, 0, 0).astimezone())  # 周二，命中 15 日
    assert spec_or.matches(datetime(2026, 12, 14, 0, 0).astimezone())  # 周一，命中周 1
    assert not spec_or.matches(datetime(2026, 12, 16, 0, 0).astimezone())  # 周三，都不命中

    # 5/15 表示从 5 开始每隔 15 分钟到 59
    spec_step = sched.parse_cron("5/15 * * * *")
    assert spec_step.minutes == frozenset({5, 20, 35, 50})


@pytest.mark.parametrize(
    "expr",
    [
        "",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "0 24 * * *",
        "0 0 0 * *",
        "0 0 * 13 *",
        "*/0 * * * *",
        "10-5 * * * *",
    ],
)
def test_parse_cron_rejects_invalid(expr: str) -> None:
    with pytest.raises(ValueError):
        sched.parse_cron(expr)


def test_normalize_task_modes_and_persistence(tmp_path: Path) -> None:
    cron_task = sched.normalize_task(
        {
            "name": "每日巡检",
            "prompt": "检查日志",
            "kind": "cron",
            "expr": "0 9 * * *",
            "model": "fast-model",
            "reasoningEffort": "low",
        }
    )
    assert cron_task.enabled and cron_task.next_run_at is not None
    assert cron_task.model == "fast-model" and cron_task.reasoning_effort == "low"
    assert sched.describe_schedule(cron_task) == "0 9 * * *"

    iv_task = sched.normalize_task(
        {"name": "心跳", "prompt": "check", "kind": "interval", "intervalSeconds": 1800}
    )
    assert sched.describe_schedule(iv_task) == "每 30 分钟"
    assert iv_task.next_run_at is not None

    future = (datetime.now().astimezone() + timedelta(hours=2)).isoformat(timespec="minutes")
    once_task = sched.normalize_task(
        {"name": "一次", "prompt": "run once", "kind": "once", "runAt": future}
    )
    assert once_task.next_run_at is not None

    past = (datetime.now().astimezone() - timedelta(hours=2)).isoformat(timespec="minutes")
    with pytest.raises(ValueError):
        sched.normalize_task({"name": "过期", "prompt": "x", "kind": "once", "runAt": past})

    store_file = tmp_path / "schedules.json"
    sched.save_schedules([cron_task, iv_task, once_task], store_file)
    loaded = sched.load_schedules(store_file)
    assert [t.id for t in loaded] == [cron_task.id, iv_task.id, once_task.id]


async def test_hub_schedules_crud_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    settings = Settings(api_key=SecretStr("k"), base_url="http://127.0.0.1:1/v1", model="m")
    hub = Hub(settings=settings, root=tmp_path, store=SessionStore(tmp_path / "sessions"))
    client = Client()

    rows = await hub.handle(
        client,
        "schedules.save",
        {
            "task": {
                "name": "定时检查",
                "prompt": "汇报状态",
                "kind": "interval",
                "intervalSeconds": 300,
                "workspace": str(tmp_path),
            }
        },
    )
    assert len(rows) == 1
    task_id = rows[0]["id"]
    assert rows[0]["enabled"] is True

    rows = await hub.handle(client, "schedules.toggle", {"id": task_id, "enabled": False})
    assert rows[0]["enabled"] is False and rows[0]["nextRunAt"] is None

    rows = await hub.handle(client, "schedules.toggle", {"id": task_id, "enabled": True})
    assert rows[0]["enabled"] is True and rows[0]["nextRunAt"] is not None

    # 模拟执行回合，验证 _run_schedule 会新建会话并更新状态
    async def fake_run_input(view: Any, text: str, *, attachments: Any = ()) -> None:
        del attachments
        assert text == "汇报状态"
        view.state = "done"
        view.task = None
        hub._turn_finished(view)

    monkeypatch.setattr(hub, "_run_input", fake_run_input)
    await hub._run_schedule(task_id, manual=True)
    after = await hub.handle(client, "schedules.list", {})
    assert after[0]["lastStatus"] == "ok"
    assert after[0]["lastSessionId"] is not None

    rows = await hub.handle(client, "schedules.delete", {"id": task_id})
    assert rows == []
    with pytest.raises(HubError):
        await hub.handle(client, "schedules.delete", {"id": task_id})
