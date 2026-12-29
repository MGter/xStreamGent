"""定时任务（cron / interval / once）解析、持久化、Agent 工具、Hub 热同步与 CLI 测试。"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from _runtime_factories import make_agent
from click.testing import CliRunner
from pydantic import SecretStr

from xsgent import cli
from xsgent.agent import scheduler as agent_sched
from xsgent.agent.approval import ApprovalService
from xsgent.agent.loop import Agent, compose_system_prompt
from xsgent.agent.permissions import PermissionState, SandboxMode
from xsgent.agent.session import Session, SessionStore, create_child_session
from xsgent.agent.tools import ToolRegistry
from xsgent.app import scheduler as sched
from xsgent.config import Settings
from xsgent.llm import ToolCall
from xsgent.prompt import build_system_prompt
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
    assert sched.ScheduleTask is agent_sched.ScheduleTask


def test_once_delay_seconds_and_validation() -> None:
    before = time.time()
    task = sched.normalize_task(
        {"name": "十分钟后统计", "prompt": "统计指标", "kind": "once", "delay_seconds": 600}
    )
    assert task.run_at is not None
    assert task.next_run_at is not None
    assert 600.0 <= task.next_run_at - before < 602.0
    # 含秒 ISO 格式仍能正确解析
    assert sched.parse_run_at(task.run_at).timestamp() == pytest.approx(task.next_run_at, abs=0.01)

    # delaySeconds camelCase 也兼容；1 秒边界不会误报过期
    one_sec = sched.normalize_task(
        {"name": "一秒后", "prompt": "ping", "kind": "once", "delaySeconds": 1}
    )
    assert one_sec.next_run_at is not None and one_sec.next_run_at > time.time()

    # 非法 delay_seconds 与 run_at 冲突校验
    for bad in (0, -5, True, 1.5, "abc"):
        with pytest.raises(ValueError):
            sched.normalize_task(
                {"name": "bad", "prompt": "x", "kind": "once", "delay_seconds": bad}
            )
    future = (datetime.now().astimezone() + timedelta(hours=1)).isoformat(timespec="minutes")
    with pytest.raises(ValueError, match="不能同时指定"):
        sched.normalize_task(
            {
                "name": "冲突",
                "prompt": "x",
                "kind": "once",
                "run_at": future,
                "delay_seconds": 600,
            }
        )


def test_update_schedules_concurrent_and_corrupt_guard(tmp_path: Path) -> None:
    store_file = tmp_path / "schedules.json"
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            task = sched.normalize_task(
                {
                    "id": f"sch_t{idx}",
                    "name": f"任务{idx}",
                    "prompt": f"p{idx}",
                    "kind": "interval",
                    "interval_seconds": 300,
                }
            )

            def _append(
                tasks: list[sched.ScheduleTask],
            ) -> tuple[list[sched.ScheduleTask], None]:
                tasks.append(task)
                return tasks, None

            sched.update_schedules(_append, path=store_file)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(12)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert not errors
    loaded = sched.load_schedules(store_file)
    assert len(loaded) == 12
    assert {t.id for t in loaded} == {f"sch_t{i}" for i in range(12)}

    # 文件损坏时 read_schedules_snapshot 标记 valid=False，update_schedules 拒绝覆盖
    store_file.write_text("{broken json", encoding="utf-8")
    _, sig, valid = sched.read_schedules_snapshot(store_file)
    assert sig is not None and valid is False
    with pytest.raises(ValueError, match="损坏"):
        sched.update_schedules(lambda tasks: (tasks, None), path=store_file)
    assert store_file.read_text(encoding="utf-8") == "{broken json"


def _make_session(
    session_id: str,
    cwd: Path,
    *,
    permission: PermissionState | None = None,
) -> Session:
    return Session(
        id=session_id,
        created_at=datetime.now().astimezone().isoformat(timespec="seconds"),
        cwd=str(cwd),
        permission=permission or PermissionState(SandboxMode.WORKSPACE_WRITE),
    )


def _make_agent(
    tmp_path: Path,
    *,
    defer_builtin_tools: bool = True,
    on_schedules_changed: Any = None,
) -> Agent:
    return make_agent(
        llm=object(),  # type: ignore[arg-type]
        registry=ToolRegistry(tmp_path),
        approval_service=ApprovalService(_make_session("sess_dummy", tmp_path)),
        defer_builtin_tools=defer_builtin_tools,
        on_schedules_changed=on_schedules_changed,
    )


def test_agent_schedule_tool_crud_permissions_and_subagent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    notified = 0

    def _on_changed() -> None:
        nonlocal notified
        notified += 1

    agent = _make_agent(tmp_path, on_schedules_changed=_on_changed)
    session = _make_session(
        "sess_main_001",
        tmp_path,
        permission=PermissionState(SandboxMode.WORKSPACE_WRITE),
    )

    # list（空）
    res = agent._run_schedule_tool(
        ToolCall("c1", "schedule", json.dumps({"action": "list"})), session
    )
    assert "没有定时任务" in res
    assert notified == 0

    # create（once + delay_seconds + session_id="current"，workspace 自动填充）
    created_text = agent._run_schedule_tool(
        ToolCall(
            "c2",
            "schedule",
            json.dumps(
                {
                    "action": "create",
                    "name": "十分钟后汇总",
                    "prompt": "统计当前指标",
                    "kind": "once",
                    "delay_seconds": 600,
                    "session_id": "current",
                }
            ),
        ),
        session,
    )
    assert "已创建定时任务：十分钟后汇总" in created_text
    assert "sess_main_001" in created_text
    assert "xsgent web" in created_text
    assert notified == 1

    tasks = sched.load_schedules()
    assert len(tasks) == 1
    task = tasks[0]
    assert task.kind == "once"
    assert task.session_id == "sess_main_001"
    assert task.workspace == str(tmp_path)

    # update（修改 prompt 并改回新建会话）
    updated_text = agent._run_schedule_tool(
        ToolCall(
            "c3",
            "schedule",
            json.dumps(
                {
                    "action": "update",
                    "id": task.id,
                    "prompt": "汇总并导出报表",
                    "session_id": "",
                }
            ),
        ),
        session,
    )
    assert "已更新定时任务：十分钟后汇总" in updated_text
    assert "新建独立会话" in updated_text
    assert notified == 2
    assert sched.load_schedules()[0].prompt == "汇总并导出报表"
    assert sched.load_schedules()[0].session_id is None

    # disable / enable
    agent._run_schedule_tool(
        ToolCall("c4", "schedule", json.dumps({"action": "disable", "id": task.id})), session
    )
    assert sched.load_schedules()[0].enabled is False
    assert notified == 3
    agent._run_schedule_tool(
        ToolCall("c5", "schedule", json.dumps({"action": "enable", "id": "十分钟后汇总"})),
        session,
    )
    assert sched.load_schedules()[0].enabled is True
    assert notified == 4

    # READ_ONLY 模式：允许 list，拦截所有写操作
    ro_session = _make_session(
        "sess_ro",
        tmp_path,
        permission=PermissionState(SandboxMode.READ_ONLY),
    )
    ro_list = agent._run_schedule_tool(
        ToolCall("c6", "schedule", json.dumps({"action": "list"})), ro_session
    )
    assert "十分钟后汇总" in ro_list
    for bad_action in ("create", "update", "enable", "disable", "delete"):
        denied = agent._run_schedule_tool(
            ToolCall("c7", "schedule", json.dumps({"action": bad_action, "id": task.id})),
            ro_session,
        )
        assert "只读模式" in denied
    assert notified == 4

    # 非法参数错误提示
    bad_args = agent._run_schedule_tool(
        ToolCall("c8", "schedule", json.dumps({"action": "create", "name": "x"})), session
    )
    assert "错误" in bad_args
    bad_action = agent._run_schedule_tool(
        ToolCall("c9", "schedule", json.dumps({"action": "bogus"})), session
    )
    assert "错误" in bad_action

    # 子代理（depth > 0）即使直接调用也被拒绝
    child = create_child_session(session, label="sub1")
    assert child.depth == 1
    sub_denied = agent._run_schedule_tool(
        ToolCall("c10", "schedule", json.dumps({"action": "list"})), child
    )
    assert "仅主会话" in sub_denied

    # delete
    deleted = agent._run_schedule_tool(
        ToolCall("c11", "schedule", json.dumps({"action": "delete", "id": task.id})), session
    )
    assert "已删除定时任务" in deleted
    assert sched.load_schedules() == []
    assert notified == 5


def test_tool_exposure_and_system_prompt_guidance(tmp_path: Path) -> None:
    agent = _make_agent(tmp_path, defer_builtin_tools=True)
    main_session = _make_session("sess_top", tmp_path)
    child_session = create_child_session(main_session, label="child")

    main_tools = {t["function"]["name"] for t in agent._turn_tools(main_session)}
    child_tools = {t["function"]["name"] for t in agent._turn_tools(child_session)}
    # defer_builtin_tools=True 时主会话仍直接暴露 schedule，不被延迟隐藏
    assert "schedule" in main_tools
    assert "schedule" not in child_tools

    # 提示词指引：有 schedule 或默认全量时包含，缺失时不包含
    full_prompt = build_system_prompt(PermissionState())
    assert "built-in schedule tool" in full_prompt
    assert 'session_id="current"' in full_prompt

    with_sched = build_system_prompt(PermissionState(), available_tools={"read_file", "schedule"})
    assert "built-in schedule tool" in with_sched

    without_sched = build_system_prompt(PermissionState(), available_tools={"read_file"})
    assert "built-in schedule tool" not in without_sched

    # compose_system_prompt 在无 run_command 的主会话中也纳入 schedule，子会话不纳入
    reg = ToolRegistry(tmp_path)
    composed_main = compose_system_prompt(main_session, reg)
    composed_child = compose_system_prompt(child_session, reg)
    assert "schedule" in composed_main
    assert "built-in schedule tool" not in composed_child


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
    async def fake_run_input(
        view: Any, text: str, *, attachments: Any = (), request_id: str = ""
    ) -> None:
        del attachments, request_id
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


async def test_hub_same_process_callback_and_external_hot_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    settings = Settings(api_key=SecretStr("k"), base_url="http://127.0.0.1:1/v1", model="m")
    hub = Hub(settings=settings, root=tmp_path, store=SessionStore(tmp_path / "sessions"))
    client = Client()
    broadcasts: list[dict[str, Any]] = []
    monkeypatch.setattr(hub, "broadcast", lambda payload: broadcasts.append(payload))

    # 1. 同进程：Agent schedule 工具调用回调 -> 立即同步并广播
    agent = _make_agent(tmp_path, on_schedules_changed=hub._on_schedules_changed)
    sess = _make_session("sess_web_1", tmp_path)
    agent._run_schedule_tool(
        ToolCall(
            "c1",
            "schedule",
            json.dumps(
                {
                    "action": "create",
                    "name": "同进程任务",
                    "prompt": "check",
                    "kind": "interval",
                    "interval_seconds": 300,
                }
            ),
        ),
        sess,
    )
    assert len(hub.schedules) == 1
    assert hub.schedules[0].name == "同进程任务"
    assert broadcasts and broadcasts[-1]["type"] == "schedules"
    assert len(broadcasts[-1]["rows"]) == 1

    # 2. 跨进程：外部直接写入新任务到 schedules.json（模拟 CLI 添加），Hub save 不会覆盖它
    ext_task = sched.normalize_task(
        {
            "id": "sch_ext",
            "name": "外部到期任务",
            "prompt": "run ext",
            "kind": "once",
            "run_at": (datetime.now().astimezone() + timedelta(seconds=60)).isoformat(
                timespec="seconds"
            ),
            "workspace": str(tmp_path),
        }
    )
    # 模拟已到期以便测试 _watch_schedules 自动触发
    ext_due = ext_task.model_copy(update={"next_run_at": time.time() - 5})
    sched.update_schedules(lambda tasks: ([*tasks, ext_due], None))

    # Hub 执行 save 新增另一条任务，必须保留外部任务 sch_ext
    rows = await hub.handle(
        client,
        "schedules.save",
        {
            "task": {
                "name": "Hub新任务",
                "prompt": "hub",
                "kind": "interval",
                "intervalSeconds": 600,
                "workspace": str(tmp_path),
            }
        },
    )
    assert {r["id"] for r in rows} >= {"sch_ext"}
    assert len(rows) == 3

    # 3. _watch_schedules 检测到外部新增的到期任务并触发执行
    ext_due2 = sched.normalize_task(
        {
            "id": "sch_watch_due",
            "name": "监听触发任务",
            "prompt": "watch run",
            "kind": "interval",
            "interval_seconds": 300,
            "workspace": str(tmp_path),
        }
    ).model_copy(update={"next_run_at": time.time() - 1})
    sched.update_schedules(lambda tasks: ([*tasks, ext_due2], None))

    ran_ids: list[str] = []

    async def fake_run_schedule(task_id: str, *, manual: bool) -> None:
        assert manual is False
        ran_ids.append(task_id)

    monkeypatch.setattr(hub, "_run_schedule", fake_run_schedule)
    watch_task = asyncio.create_task(hub._watch_schedules())
    await asyncio.sleep(0.05)
    watch_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await watch_task

    assert "sch_watch_due" in ran_ids
    assert any(
        any(r["id"] == "sch_watch_due" for r in msg["rows"])
        for msg in broadcasts
        if msg["type"] == "schedules"
    )


def test_cli_schedule_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    runner = CliRunner()

    # 空列表
    r_empty = runner.invoke(cli.main, ["schedule", "list"])
    assert r_empty.exit_code == 0 and "没有定时任务" in r_empty.output

    # 缺少触发方式或冲突 -> 失败
    r_bad = runner.invoke(cli.main, ["schedule", "add", "--name", "bad", "--prompt", "x"])
    assert r_bad.exit_code != 0
    r_conflict = runner.invoke(
        cli.main,
        [
            "schedule",
            "add",
            "--name",
            "bad",
            "--prompt",
            "x",
            "--cron",
            "0 9 * * *",
            "--delay",
            "60",
            "--json",
        ],
    )
    assert r_conflict.exit_code != 0
    assert json.loads(r_conflict.output)["ok"] is False

    # add --delay --json
    r_add = runner.invoke(
        cli.main,
        [
            "schedule",
            "add",
            "--name",
            "CLI延迟任务",
            "--prompt",
            "检查指标",
            "--delay",
            "600",
            "--workspace",
            str(tmp_path),
            "--session",
            "sess_cli",
            "--model",
            "fast-model",
            "--effort",
            "low",
            "--json",
        ],
    )
    assert r_add.exit_code == 0, r_add.output
    created_env = json.loads(r_add.output)
    assert created_env["ok"] is True
    task_id = created_env["data"]["id"]
    assert created_env["data"]["kind"] == "once"
    assert created_env["data"]["sessionId"] == "sess_cli"

    # add --cron / --interval / --at
    future_at = (datetime.now().astimezone() + timedelta(hours=3)).isoformat(timespec="minutes")
    assert (
        runner.invoke(
            cli.main,
            ["schedule", "add", "--name", "cron任务", "--prompt", "c", "--cron", "*/30 * * * *"],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            cli.main,
            ["schedule", "add", "--name", "间隔任务", "--prompt", "i", "--interval", "600"],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            cli.main,
            ["schedule", "add", "--name", "定点任务", "--prompt", "a", "--at", future_at],
        ).exit_code
        == 0
    )

    # list --json
    r_list = runner.invoke(cli.main, ["schedule", "list", "--json"])
    assert r_list.exit_code == 0
    list_env = json.loads(r_list.output)
    assert list_env["ok"] is True and len(list_env["data"]) == 4

    # disable / enable
    r_dis = runner.invoke(cli.main, ["schedule", "disable", task_id, "--json"])
    assert r_dis.exit_code == 0 and json.loads(r_dis.output)["data"]["enabled"] is False
    r_en = runner.invoke(cli.main, ["schedule", "enable", "CLI延迟任务", "--json"])
    assert r_en.exit_code == 0 and json.loads(r_en.output)["data"]["enabled"] is True

    # delete
    r_del = runner.invoke(cli.main, ["schedule", "delete", task_id, "--json"])
    assert r_del.exit_code == 0 and json.loads(r_del.output)["data"]["deleted"] is True
    r_missing = runner.invoke(cli.main, ["schedule", "delete", task_id, "--json"])
    assert r_missing.exit_code != 0 and json.loads(r_missing.output)["ok"] is False
