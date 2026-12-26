"""dsh v0.4.0 借鉴特性与对话框上下文占用指示的回归测试。"""

from __future__ import annotations

import asyncio
import base64
import struct
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.background import JobManager
from xsgent.agent.compaction import compact_session
from xsgent.agent.git_state import Repo, snapshot
from xsgent.agent.permissions import PermissionState, SandboxMode
from xsgent.agent.session import Session
from xsgent.agent.tools import ToolError, ToolRegistry
from xsgent.config import load_settings, resolve_aux_model
from xsgent.llm import (
    AssistantTurn,
    StreamEvent,
    TextDelta,
    TokenUsage,
    TurnComplete,
    _suggest_lower_output_tokens,
)
from xsgent.prompt import build_system_prompt
from xsgent.protocols import Endpoint, anthropic, gemini, openai_responses
from xsgent.protocols._convert import (
    needs_image_preprocessing,
    normalize_image_data_uri,
    probe_image_size,
)
from xsgent.web.hub import Hub


def _fake_png_bytes(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", len(ihdr))
        + b"IHDR"
        + ihdr
        + b"\x00\x00\x00\x00"
    )


def _fake_gif_bytes(width: int, height: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00" * 20


def test_git_snapshot_isolates_hooks_fsmonitor_and_filters(tmp_path: Path) -> None:
    """快照不应触发仓库里的 hook 或 clean 过滤器。"""
    marker_hook = tmp_path / "hook_ran"
    marker_filter = tmp_path / "filter_ran"
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "t"], check=True)

    # 配置一个会在被触发时创建标记文件的 clean 过滤器
    (tmp_path / ".gitattributes").write_text("*.txt filter=spy\n", encoding="utf-8")
    subprocess.run(
        [
            "git",
            "-C",
            str(tmp_path),
            "config",
            "filter.spy.clean",
            f"sh -c 'echo x > {marker_filter}; cat'",
        ],
        check=True,
    )
    hook = tmp_path / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\necho x > {marker_hook}\n", encoding="utf-8")
    hook.chmod(0o755)

    (tmp_path / "hello.txt").write_text("hello\n", encoding="utf-8")
    repo = Repo(tmp_path)
    commit = snapshot(repo, "isolated snapshot")
    assert commit
    assert not marker_hook.exists()
    assert not marker_filter.exists()


def test_prompt_includes_brief_progress_guidance() -> None:
    prompt = build_system_prompt(PermissionState.from_preset("workspace-write"))
    assert "brief one-sentence progress updates" in prompt


def test_aux_models_config_and_legacy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        """
model = "main-model"
judge_model = "legacy-judge"

[aux_models]
title = "fast-title"
suggest = "fast-suggest"
compaction = "fast-compact"
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    settings = load_settings(path=cfg, env={"XSGENT_API_KEY": "k"})
    assert resolve_aux_model(settings, "title") == "fast-title"
    assert resolve_aux_model(settings, "suggest") == "fast-suggest"
    assert resolve_aux_model(settings, "compaction") == "fast-compact"
    assert resolve_aux_model(settings, "judge") == "legacy-judge"
    assert resolve_aux_model(settings, "instructions_clean") == "main-model"


def test_reasoning_off_value_overrides_across_protocols() -> None:
    msgs = [{"role": "user", "content": "hi"}]
    # OpenAI Responses: 自定义值与 omit
    ep_custom = Endpoint(
        api="openai-responses",
        base_url="https://example.com/v1",
        api_key="k",
        model="m",
        reasoning_effort="off",
        reasoning_off_value="minimal",
    )
    assert openai_responses.build_body(ep_custom, msgs, None, None, None)["reasoning"] == {
        "effort": "minimal"
    }
    ep_omit = Endpoint(
        api="openai-responses",
        base_url="https://example.com/v1",
        api_key="k",
        model="m",
        reasoning_effort="off",
        reasoning_off_value="omit",
    )
    assert "reasoning" not in openai_responses.build_body(ep_omit, msgs, None, None, None)

    # Anthropic: omit 省略 thinking/output_config；low 走 output_config
    ep_anth_omit = Endpoint(
        api="anthropic",
        base_url="https://example.com",
        api_key="k",
        model="claude-sonnet-4-6",
        reasoning_effort="off",
        reasoning_off_value="omit",
    )
    anth_body = anthropic.build_body(ep_anth_omit, msgs, None, None, None)
    assert "thinking" not in anth_body and "output_config" not in anth_body

    # Gemini: omit 省略 thinkingConfig；"0" 设置 budget=0
    ep_gem_omit = Endpoint(
        api="gemini",
        base_url="https://example.com/v1beta",
        api_key="k",
        model="gemini-2.5-flash",
        reasoning_effort="off",
        reasoning_off_value="omit",
    )
    gem_body = gemini.build_body(ep_gem_omit, msgs, None, None, None)
    assert (
        "generationConfig" not in gem_body
        or "thinkingConfig" not in gem_body["generationConfig"]
    )


def test_suggest_lower_output_tokens() -> None:
    assert _suggest_lower_output_tokens("max_tokens must be <= 4096", 8192) == 4096
    assert _suggest_lower_output_tokens("invalid max_output_tokens value", 8192) == 4096
    assert _suggest_lower_output_tokens("rate limit exceeded", 8192) is None


async def test_compaction_shrinks_and_retries_on_overflow() -> None:
    class OverflowOnceLLM:
        model_name = "mock"

        def __init__(self) -> None:
            self.calls = 0

        async def stream_turn(
            self, messages: list[dict[str, Any]], tools: Any = None
        ) -> AsyncIterator[StreamEvent]:
            del tools
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("context_length_exceeded: prompt is too long")
            yield TextDelta("## Objective\nkeep working")
            yield TurnComplete(
                AssistantTurn(content="## Objective\nkeep working", tool_calls=[]),
                usage=TokenUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120),
            )

    session = Session(id="s1", created_at="2026-01-01T00:00:00Z", cwd=".")
    for i in range(6):
        session.append_message({"role": "user", "content": f"question {i} " + "x" * 600})
        session.append_message({"role": "assistant", "content": f"answer {i} " + "y" * 600})

    llm = OverflowOnceLLM()
    result = await compact_session(llm, session, max_context_tokens=4000, force=True)  # type: ignore[arg-type]
    assert result is not None
    assert llm.calls == 2
    assert "keep working" in (session.compaction_summary or "")


async def test_background_job_description_and_payload() -> None:
    manager = JobManager()
    proc = await asyncio.create_subprocess_exec(
        "python3",
        "-c",
        "print('ok')",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    job = await manager.start("python3 -c \"print('ok')\"", proc, description="快速自检")
    await proc.wait()
    if job.reader is not None:
        await job.reader
    assert job.label == "快速自检"
    assert "快速自检" in job.status()
    rows = manager.list_jobs()
    assert rows[0]["description"] == "快速自检"
    assert rows[0]["label"] == "快速自检"


def test_image_preprocessing_probes_and_flags_long_screenshots() -> None:
    normal = _fake_png_bytes(800, 600)
    tall = _fake_png_bytes(400, 4000)
    gif = _fake_gif_bytes(120, 80)

    assert probe_image_size(normal) == (800, 600)
    assert probe_image_size(tall) == (400, 4000)
    assert probe_image_size(gif) == (120, 80)
    assert not needs_image_preprocessing(normal)
    assert needs_image_preprocessing(tall)

    normal_uri = f"data:image/png;base64,{base64.b64encode(normal).decode('ascii')}"
    assert normalize_image_data_uri(normal_uri) == normal_uri


def test_additional_dirs_config_and_tool_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main_dir = tmp_path / "main"
    extra_dir = tmp_path / "shared"
    main_dir.mkdir()
    extra_dir.mkdir()
    target = extra_dir / "lib.py"
    target.write_text("x = 1\n", encoding="utf-8")

    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[workspace]\nadditional_dirs = ["{extra_dir}"]\n', encoding="utf-8")
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    settings = load_settings(path=cfg, env={"XSGENT_API_KEY": "k"})
    assert settings.additional_dirs == (extra_dir.resolve(),)

    registry = ToolRegistry(
        main_dir, confine_to_root=True, additional_roots=settings.additional_dirs
    )
    assert registry.context.resolve_path(str(target), for_write=False) == target.resolve()
    assert registry.context.resolve_path(str(target), for_write=True) == target.resolve()

    # read-only 模式下仍可读额外目录，但禁止写入
    ro_registry = ToolRegistry(
        main_dir, confine_to_root=True, additional_roots=settings.additional_dirs
    )
    from xsgent.agent.sandbox_linux import SandboxExecutionPolicy

    ro_registry.context = ToolRegistry(
        main_dir, confine_to_root=True, additional_roots=settings.additional_dirs
    ).context
    ro_ctx = ro_registry.context
    ro_policy = SandboxExecutionPolicy(
        mode=SandboxMode.READ_ONLY,
        workspace_root=main_dir.resolve(),
        additional_writable_roots=settings.additional_dirs,
    )
    ro_ctx = type(ro_ctx)(
        root=ro_ctx.root, confine=True, policy=ro_policy, files=ro_ctx.files
    )
    assert ro_ctx.resolve_path(str(target), for_write=False) == target.resolve()
    with pytest.raises(ToolError):
        ro_ctx.resolve_path(str(target), for_write=True)


async def test_web_hub_interrupt_preserves_queue_and_reports_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.agent.session import SessionStore
    from xsgent.web.hub import Client

    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    settings = load_settings(env={"XSGENT_API_KEY": "k"})
    store = SessionStore(tmp_path / "sessions")
    hub = Hub(settings=settings, root=tmp_path, store=store)
    client = Client()
    snapshot_data = await hub.handle(client, "session.new", {"cwd": str(tmp_path)})
    session_id = snapshot_data["meta"]["id"]
    ctx_meta = snapshot_data["meta"]["context"]
    assert ctx_meta["max"] > 0
    assert "label" in ctx_meta

    view = hub.views[session_id]
    view.queue.append("follow up 1")
    view.interjections.append("urgent 0")
    dummy_task = asyncio.create_task(asyncio.sleep(10))
    view.task = dummy_task
    await hub.handle(client, "interrupt", {"session": session_id})
    with pytest.raises(asyncio.CancelledError):
        await dummy_task
    assert view.queue_paused is True
    assert list(view.queue) == ["urgent 0", "follow up 1"]

    await hub.handle(client, "queue.clear", {"session": session_id})
    assert view.queue_paused is False
    assert list(view.queue) == []
