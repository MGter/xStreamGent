"""执行边界回归：任务所有权、资源、落盘、候选证据、远端与计量。"""
from __future__ import annotations

import asyncio
import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from xsgent.agent import background
from xsgent.agent.file_state import FileStateTracker
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.session import SessionStore
from xsgent.agent.toolchain.baseline import compute_snapshot
from xsgent.agent.tools import ToolError, build_default_registry, spawn_options
from xsgent.llm import TokenUsage
from xsgent.remote.host import Host


async def test_background_owner_and_log_bounds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    jobs = background.JobManager()
    monkeypatch.setattr(background, "JOBS", jobs)
    monkeypatch.setattr(background, "MAX_LOG_BYTES", 8192)
    ra, rb = build_default_registry(a), build_default_registry(b)
    pa = SandboxExecutionPolicy(SandboxMode.DANGER_FULL_ACCESS, a, session_id="a")
    pb = SandboxExecutionPolicy(SandboxMode.DANGER_FULL_ACCESS, b, session_id="b")
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", "print('x'*80000)",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **spawn_options(),
    )
    try:
        job = await jobs.start("test", proc, session_id="a", workspace_root=a)
        args = json.dumps({"job_id": job.id})
        with pytest.raises(ToolError, match="没有本会话"):
            await rb.execute("command_output", args, policy=pb)
        with pytest.raises(ToolError, match="没有本会话"):
            await rb.execute("command_kill", args, policy=pb)
        assert job.reader is not None
        await asyncio.wait_for(job.reader, 5)
        assert job.returncode == 0
        assert job.output_error is None
        assert job.log_truncated
        assert job.log_path.stat().st_size <= 8192
        assert job.buffer_chars <= background.MAX_BUFFER_CHARS
        assert "日志已达到" in await ra.execute("command_output", args, policy=pa)
    finally:
        await jobs.close()


async def test_failed_fsync_leaves_existing_file_unchanged(tmp_path: Path, monkeypatch):
    path = tmp_path / "original.txt"
    path.write_text("before")
    registry = build_default_registry(tmp_path)
    await registry.execute("read_file", json.dumps({"path": path.name}))

    def fail(fd: int) -> None:
        raise OSError(errno.EIO, "simulated fsync failure")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(ToolError, match="simulated fsync failure"):
        await registry.execute("write_file", json.dumps({"path": path.name, "content": "after"}))
    assert path.read_text() == "before"
    assert not list(tmp_path.glob("*.xsgent.tmp"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable mode")
def test_snapshot_includes_file_mode(tmp_path: Path):
    path = tmp_path / "script.sh"
    path.write_text("# fixture\n")
    before = compute_snapshot(tmp_path)
    path.chmod(0o755)
    assert compute_snapshot(tmp_path) != before


async def test_remote_auxiliary_exec_disallows_mutation(tmp_path: Path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    host = Host(tmp_path)
    with pytest.raises(ValueError, match="不允许"):
        await host.handle("exec", {"argv": ["git", "config", "--local", "test.x", "y"]})
    with pytest.raises(ValueError, match="不允许"):
        await host.handle("exec", {"argv": ["git", "diff", "--output=outside"]})
    assert (await host.handle("exec", {"argv": ["git", "status", "--porcelain"]}))["code"] == 0


def test_mixed_cache_coverage_survives_replay(tmp_path: Path):
    reported = TokenUsage(
        prompt_tokens=100, total_tokens=100, cached_tokens=50, cache_reported=True
    )
    missing = TokenUsage(prompt_tokens=100, total_tokens=100)
    result = reported + missing
    assert result.cache_hit_rate is None
    assert result.cache_coverage == 0.5
    assert result.observed_cache_hit_rate == 0.5
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.record_usage(reported)
    session.record_usage(missing)
    loaded = store.load(session.id)
    assert loaded.usage.cache_hit_rate is None
    assert loaded.usage.cache_coverage == 0.5


async def test_same_tick_cache_rechecks_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from xsgent.agent.kernel.workspace_state import WorkspaceState
    path = tmp_path / "file.txt"
    path.write_text("aaaa\n")
    registry = build_default_registry(tmp_path)
    tracker = registry.files
    workspace = WorkspaceState(root=tmp_path, tracker=tracker)
    raw = json.dumps({"path": path.name})
    await registry.execute("read_file", raw)
    resolved = workspace.resolve_read_call("read_file", raw)
    assert resolved is not None
    req, stamp = resolved
    workspace.record_read_cache(req, stamp, "first", range_end=1, total_lines=1)
    rec = tracker.lookup(path, root=tmp_path)
    assert rec is not None
    rec.recorded_wall_ns = rec.ctime_ns  # 模拟同一文件系统时钟 tick
    path.write_text("bbbb\n")
    monkeypatch.setattr(FileStateTracker, "_version", staticmethod(lambda p: stamp.as_version()))
    visibility = workspace.inspect_read_visibility(req, stamp, is_in_context=lambda _: True)
    assert not visibility.can_short_circuit
