"""H7 后台命令：启动、增量读取、等待与结束。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.tools import build_default_registry

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")


async def test_background_command_lifecycle(tmp_path: Path) -> None:
    registry = build_default_registry(tmp_path)
    policy = SandboxExecutionPolicy(
        mode=SandboxMode.DANGER_FULL_ACCESS, workspace_root=tmp_path, session_id="s"
    )
    script = "for i in 1 2 3; do echo line$i; sleep 0.1; done; echo err >&2; sleep 30"
    started = await registry.execute(
        "run_command", json.dumps({"command": script, "background": True}), policy=policy
    )
    job_id = started.split("已在后台启动 ", 1)[1].split("（", 1)[0]
    out = ""
    first = await registry.execute(
        "command_output", json.dumps({"job_id": job_id, "wait_seconds": 5}), policy=policy
    )
    assert "运行中" in first and "line1" in first
    for _ in range(30):
        await asyncio.sleep(0.1)
        out = await registry.execute(
            "command_output", json.dumps({"job_id": job_id}), policy=policy
        )
        if "[stderr] err" in out:
            break
    assert "line3" in out and "[stderr] err" in out
    since = int(out.rsplit("since=", 1)[1])
    empty = await registry.execute(
        "command_output", json.dumps({"job_id": job_id, "since": since}), policy=policy
    )
    assert "没有新输出" in empty
    killed = await registry.execute("command_kill", json.dumps({"job_id": job_id}), policy=policy)
    assert "已退出" in killed
    with pytest.raises(Exception, match="没有本会话可访问的后台命令"):
        await registry.execute("command_output", json.dumps({"job_id": "job-999"}))
