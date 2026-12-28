"""资源边界（特殊文件/大文件上限/无限输出流式有界）与缓存命中率未上报区分回归测试。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from xsgent.agent import tools as tools_mod
from xsgent.agent.tools import (
    ToolError,
    build_default_registry,
    read_process_streams_bounded,
)
from xsgent.llm import TokenUsage, UsageSample, _parse_usage


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="需要 POSIX mkfifo")
async def test_read_file_rejects_fifo_special_file_without_blocking(tmp_path: Path) -> None:
    """read_file 遇到命名管道等特殊文件应立即拒绝，绝不阻塞挂死。"""
    fifo_path = tmp_path / "pipe.fifo"
    os.mkfifo(fifo_path)
    registry = build_default_registry(tmp_path)

    with pytest.raises(ToolError, match="不是普通文件"):
        await asyncio.wait_for(
            registry.execute("read_file", json.dumps({"path": "pipe.fifo"})),
            timeout=2.0,
        )


@pytest.mark.asyncio
async def test_read_file_enforces_deterministic_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """超过确定性字节上限的超大文件直接拒绝，不无界 read_bytes() 撑爆内存。"""
    big = tmp_path / "big.txt"
    big.write_bytes(b"a" * 2048)
    monkeypatch.setattr(tools_mod, "MAX_READ_FILE_BYTES", 1024)
    registry = build_default_registry(tmp_path)

    with pytest.raises(ToolError, match="文件过大"):
        await registry.execute("read_file", json.dumps({"path": "big.txt"}))


@pytest.mark.asyncio
async def test_bounded_subprocess_reader_caps_memory_and_kills_flood_process() -> None:
    """无限输出子进程必须被有界流式读取截断并主动终止，不会耗尽内存或拖满超时。"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        "import sys\nwhile True:\n    sys.stdout.write('x' * 8192)\n    sys.stdout.flush()\n",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **tools_mod._spawn_options(),
    )
    stdout, stderr, truncated = await read_process_streams_bounded(
        proc,
        timeout=10.0,
        max_bytes=16 * 1024,
        hard_limit_bytes=64 * 1024,
    )
    assert truncated is True
    assert len(stdout) == 16 * 1024
    assert "输出超过上限" in stderr.decode("utf-8", errors="replace")
    assert proc.returncode is not None


def test_cache_hit_rate_distinguishes_unreported_from_true_zero() -> None:
    """服务端未上报缓存字段时 cache_hit_rate 为 None；明确上报 0 命中时为 0.0。"""
    unreported_raw = SimpleNamespace(
        prompt_tokens=1000,
        completion_tokens=100,
        total_tokens=1100,
        prompt_tokens_details=None,
        completion_tokens_details=None,
    )
    unreported = _parse_usage(unreported_raw)
    assert unreported.cache_reported is False
    assert unreported.cached_tokens == 0
    assert unreported.cache_hit_rate is None

    zero_raw = SimpleNamespace(
        prompt_tokens=1000,
        completion_tokens=100,
        total_tokens=1100,
        prompt_tokens_details=SimpleNamespace(cached_tokens=0),
        completion_tokens_details=None,
    )
    true_zero = _parse_usage(zero_raw)
    assert true_zero.cache_reported is True
    assert true_zero.cached_tokens == 0
    assert true_zero.cache_hit_rate == 0.0

    hit = TokenUsage(prompt_tokens=1000, cached_tokens=250)
    assert hit.cache_hit_rate == pytest.approx(0.25)

    sample_unreported = UsageSample(prompt_tokens=500, cached_tokens=0, cache_reported=False)
    sample_zero = UsageSample(prompt_tokens=500, cached_tokens=0, cache_reported=True)
    assert sample_unreported.cache_hit_rate is None
    assert sample_zero.cache_hit_rate == 0.0


@pytest.mark.asyncio
async def test_edit_file_enforces_size_limit_and_preserves_crlf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """edit_file 走有界读取：超限文件拒绝，正常文件保留原 CRLF 换行风格。"""
    crlf = tmp_path / "win.txt"
    crlf.write_bytes(b"hello\r\nworld\r\n")
    registry = build_default_registry(tmp_path)

    await registry.execute("read_file", json.dumps({"path": "win.txt"}))
    await registry.execute(
        "edit_file",
        json.dumps({"path": "win.txt", "old_string": "world", "new_string": "xsgent"}),
    )
    assert crlf.read_bytes() == b"hello\r\nxsgent\r\n"

    big = tmp_path / "huge.txt"
    big.write_bytes(b"x" * 2048)
    await registry.execute("read_file", json.dumps({"path": "huge.txt"}))
    monkeypatch.setattr(tools_mod, "MAX_READ_FILE_BYTES", 1024)
    with pytest.raises(ToolError, match="文件过大"):
        await registry.execute(
            "edit_file",
            json.dumps({"path": "huge.txt", "old_string": "xxx", "new_string": "yyy"}),
        )


@pytest.mark.asyncio
async def test_remote_host_exec_bounds_stdout_without_unbounded_communicate(
    tmp_path: Path,
) -> None:
    """remote Host._exec 使用流式有界读取，超限时截断并标记 truncated=True。"""
    import base64
    import subprocess

    from xsgent.remote.host import Host

    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for i in range(40):
        (tmp_path / f"file_{i:02d}.txt").write_text("hello\n", encoding="utf-8")

    host = Host(tmp_path)
    res = await host.handle(
        "exec",
        {"argv": ["git", "status", "--porcelain", "-uall"], "limit": 64, "timeout": 5},
    )
    assert res["code"] == 0
    assert res["truncated"] is True
    assert len(base64.b64decode(res["stdout"])) == 64
