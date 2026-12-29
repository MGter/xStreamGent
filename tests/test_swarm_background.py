"""Swarm 长验证命令自动后台化：识别、显式前台控制、超时与退出回调。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.background import JOBS
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.tools import (
    SWARM_BACKGROUND,
    ToolError,
    _is_long_verify_command,
    build_default_registry,
)

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell")


def _policy(mode: SandboxMode, root: Path) -> SandboxExecutionPolicy:
    return SandboxExecutionPolicy(mode=mode, workspace_root=root, session_id="swarm-test")


def _fake_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    """在 PATH 最前面放一个假 pytest 可执行脚本，便于精确控制运行时长。"""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "pytest"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return script


def _parse_job_id(result: str) -> str:
    assert "已在后台启动 " in result
    return result.split("已在后台启动 ", 1)[1].split("（", 1)[0]


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q",
        "python -m pytest",
        "uv run pytest -q",
        "uv run --no-sync python -m pytest tests/ -q",
        "cargo test --all",
        "cmake --build build --target all",
        "go test ./...",
        "npm test",
        "npm run build",
    ],
)
def test_is_long_verify_command_matches_obvious_verification(command: str) -> None:
    assert _is_long_verify_command(command) is True


@pytest.mark.parametrize(
    "command",
    [
        "echo pytest -q",
        "echo 'cargo test'",
        "git status",
        "ls -la",
        "python script.py",
        "pytest_custom --check",
        "ruff check .",
        "uv run ruff check .",
        "uv run pytest --version",
        "pytest -q && cargo test",
        "pytest -q | tee out.log",
        "pytest -q > out.log",
        "echo hi; pytest",
        "cd sub && make -j4",
    ],
)
def test_is_long_verify_command_ignores_other_commands(command: str) -> None:
    assert _is_long_verify_command(command) is False


async def test_swarm_auto_background_long_verify_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Swarm 上下文且省略 background 时，长验证命令自动转后台并保留原超时。"""
    _fake_command(tmp_path, monkeypatch, "echo started\nsleep 30\n")
    registry = build_default_registry(tmp_path)
    policy = _policy(SandboxMode.DANGER_FULL_ACCESS, tmp_path)
    token = SWARM_BACKGROUND.set(True)
    try:
        result = await registry.execute(
            "run_command",
            json.dumps({"command": "pytest -q", "timeout_seconds": 5}),
            policy=policy,
        )
        job_id = _parse_job_id(result)
        assert "自动转后台" in result and "超时 5 秒" in result
        job = JOBS.get(job_id)
        assert job.timeout == 5
        assert job.timed_out is False
        out = await registry.execute(
            "command_output", json.dumps({"job_id": job_id, "wait_seconds": 2}), policy=policy
        )
        assert "运行中" in out
        await registry.execute("command_kill", json.dumps({"job_id": job_id}), policy=policy)
    finally:
        SWARM_BACKGROUND.reset(token)


async def test_swarm_auto_background_timeout_marks_job_and_kills_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """自动后台保留原超时：超时后标记 timed_out 并终止整棵进程树。"""
    _fake_command(
        tmp_path,
        monkeypatch,
        "echo $$\nsleep 30 &\necho $! > child.pid\nwait\n",
    )
    registry = build_default_registry(tmp_path)
    policy = _policy(SandboxMode.DANGER_FULL_ACCESS, tmp_path)
    token = SWARM_BACKGROUND.set(True)
    job_id: str | None = None
    try:
        result = await registry.execute(
            "run_command",
            json.dumps({"command": "pytest -q", "timeout_seconds": 1}),
            policy=policy,
        )
        job_id = _parse_job_id(result)
        job = JOBS.get(job_id)
        pid_file = tmp_path / "child.pid"
        # The child can write its PID before the asynchronous stdout reader
        # has delivered the shell PID into job.lines. Observe both signals.
        async with asyncio.timeout(5):
            while not (
                job.lines
                and job.lines[0][1].strip()
                and pid_file.exists()
                and pid_file.read_text(encoding="utf-8").strip()
            ):
                await asyncio.sleep(0.02)
        script_pid = int(job.lines[0][1].strip())
        child_pid = int(pid_file.read_text(encoding="utf-8").strip())

        for _ in range(150):
            if job.timed_out and job.returncode is not None:
                break
            await asyncio.sleep(0.02)
        assert job.timed_out is True
        assert job.returncode is not None
        out = await registry.execute(
            "command_output", json.dumps({"job_id": job_id}), policy=policy
        )
        assert "超时终止" in out
        for pid in (script_pid, child_pid):
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
    finally:
        SWARM_BACKGROUND.reset(token)
        if job_id is not None:
            await registry.execute("command_kill", json.dumps({"job_id": job_id}), policy=policy)


async def test_swarm_auto_background_reuses_on_bg_job_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """自动后台任务退出时复用 on_bg_job_exit 回调。"""
    _fake_command(tmp_path, monkeypatch, "echo done\n")
    registry = build_default_registry(tmp_path)
    policy = _policy(SandboxMode.DANGER_FULL_ACCESS, tmp_path)
    exited: list[Any] = []
    done = asyncio.Event()

    def on_exit(job: Any) -> None:
        exited.append(job)
        done.set()

    token = SWARM_BACKGROUND.set(True)
    try:
        result = await registry.execute(
            "run_command",
            json.dumps({"command": "pytest -q", "timeout_seconds": 5}),
            policy=policy,
            on_bg_job_exit=on_exit,
        )
        job_id = _parse_job_id(result)
        await asyncio.wait_for(done.wait(), timeout=5)
        assert exited and exited[0].id == job_id
        assert exited[0].returncode == 0
        assert exited[0].timed_out is False
    finally:
        SWARM_BACKGROUND.reset(token)


async def test_explicit_background_false_stays_foreground_in_swarm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式 background=false 在 Swarm 上下文中仍前台执行。"""
    _fake_command(tmp_path, monkeypatch, "echo foreground\n")
    registry = build_default_registry(tmp_path)
    policy = _policy(SandboxMode.DANGER_FULL_ACCESS, tmp_path)
    token = SWARM_BACKGROUND.set(True)
    try:
        result = await registry.execute(
            "run_command",
            json.dumps({"command": "pytest -q", "background": False, "timeout_seconds": 5}),
            policy=policy,
        )
        assert "已在后台启动" not in result
        assert "退出码：0" in result and "foreground" in result
    finally:
        SWARM_BACKGROUND.reset(token)


async def test_normal_command_in_swarm_or_without_swarm_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """普通命令不被自动后台化；缺少 Swarm 上下文时长验证命令也保持前台。"""
    _fake_command(tmp_path, monkeypatch, "echo ok\n")
    registry = build_default_registry(tmp_path)
    policy = _policy(SandboxMode.DANGER_FULL_ACCESS, tmp_path)
    token = SWARM_BACKGROUND.set(True)
    try:
        plain = await registry.execute(
            "run_command",
            json.dumps({"command": "echo hello", "timeout_seconds": 5}),
            policy=policy,
        )
        assert "已在后台启动" not in plain and "hello" in plain
    finally:
        SWARM_BACKGROUND.reset(token)

    assert SWARM_BACKGROUND.get() is False
    foreground = await registry.execute(
        "run_command",
        json.dumps({"command": "pytest -q", "timeout_seconds": 5}),
        policy=policy,
    )
    assert "已在后台启动" not in foreground
    assert "退出码：0" in foreground


async def test_explicit_background_true_keeps_existing_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """显式 background=true 维持原有行为：立即返回 job id 且不附加自动超时。"""
    _fake_command(tmp_path, monkeypatch, "sleep 30\n")
    registry = build_default_registry(tmp_path)
    policy = _policy(SandboxMode.DANGER_FULL_ACCESS, tmp_path)
    result = await registry.execute(
        "run_command",
        json.dumps({"command": "pytest -q", "background": True}),
        policy=policy,
    )
    job_id = _parse_job_id(result)
    try:
        job = JOBS.get(job_id)
        assert job.timeout is None
        assert "自动转后台" not in result
    finally:
        await registry.execute("command_kill", json.dumps({"job_id": job_id}), policy=policy)


async def test_auto_background_still_respects_sandbox_policy(tmp_path: Path) -> None:
    """自动后台仍在沙箱检查之后发生，没有可用沙箱时拒绝执行且不创建后台任务。"""
    registry = build_default_registry(tmp_path)
    policy = _policy(SandboxMode.WORKSPACE_WRITE, tmp_path)
    before = set(JOBS.jobs)
    token = SWARM_BACKGROUND.set(True)
    try:
        with pytest.raises(ToolError, match="sandbox"):
            await registry.execute(
                "run_command",
                json.dumps({"command": "uv run --no-sync python -m pytest -q"}),
                policy=policy,
            )
        assert set(JOBS.jobs) == before
    finally:
        SWARM_BACKGROUND.reset(token)
