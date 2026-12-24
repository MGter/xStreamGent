"""设计 0013 Phase 1（L0 与 L1）遥测采集与底层透传单元测试。"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx2
import pytest
from openai import APIConnectionError, APIStatusError
from pydantic import SecretStr

from xsgent import __version__, protocols
from xsgent.agent.board import TaskBoard
from xsgent.agent.loop import Agent
from xsgent.agent.mcp_discovery import (
    CALL,
    SEARCH,
    discovery_registry,
    resolve_mcp_call_with_meta,
)
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.search_tools import register_search_tools
from xsgent.agent.session import SessionStore
from xsgent.agent.swarm import SwarmRuntime
from xsgent.agent.symbols.tools import register_symbol_tools
from xsgent.agent.telemetry import (
    CommandMeta,
    ToolExecMeta,
    TurnAccumulator,
    _read_git_sha_from_dir,
    harness_fingerprint,
)
from xsgent.agent.tools import (
    Tool,
    ToolContext,
    ToolError,
    ToolRegistry,
    _compact_command_output,
    build_default_registry,
)
from xsgent.agent.worktrees import WorktreeStore
from xsgent.config import Settings
from xsgent.llm import (
    _HTTP_RETRY_TRACKER,
    LLM,
    AssistantTurn,
    LLMError,
    TokenUsage,
    ToolCall,
    TurnComplete,
    _HttpRetryTracker,
    _on_http_request,
    _on_http_response,
    normalize_finish_reason,
)
from xsgent.protocols import Endpoint, openai_responses
from xsgent.protocols._convert import TurnCollector
from xsgent.protocols._http import send


def _settings(model: str = "test-model") -> Settings:
    return Settings(
        api_key=SecretStr("sk-test"),
        base_url="https://example.test/v1",
        model=model,
    )


def _policy(root: Path, mode: SandboxMode = SandboxMode.WORKSPACE_WRITE) -> SandboxExecutionPolicy:
    return SandboxExecutionPolicy(mode=mode, workspace_root=root)


def _read_events(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


# ---------------------------------------------------------------- L0: finish_reason & retry


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("stop", "stop"),
        ("END_TURN", "stop"),
        ("stop_sequence", "stop"),
        ("completed", "stop"),
        ("tool_calls", "tool_calls"),
        ("tool_use", "tool_calls"),
        ("function_call", "tool_calls"),
        ("length", "length"),
        ("max_tokens", "length"),
        ("MAX_OUTPUT_TOKENS", "length"),
        ("content_filter", "content_filter"),
        ("SAFETY", "content_filter"),
        ("recitation", "content_filter"),
        ("blocklist", "content_filter"),
        ("prohibited_content", "content_filter"),
        ("refusal", "refusal"),
        ("custom_reason", "custom_reason"),
        ("", None),
        ("   ", None),
        (None, None),
    ],
)
def test_normalize_finish_reason(raw: str | None, expected: str | None) -> None:
    assert normalize_finish_reason(raw) == expected


def test_llm_properties_and_http_retry_hooks() -> None:
    llm = LLM(_settings(), client=SimpleNamespace())  # type: ignore[arg-type]
    assert llm.api_kind == "openai-chat"
    assert llm.provider_id == "default"
    assert llm.last_retry_stats == (0, 0)


async def test_http_retry_tracker_accumulates_requests_and_backoff() -> None:
    tracker = _HttpRetryTracker()
    token = _HTTP_RETRY_TRACKER.set(tracker)
    try:
        await _on_http_request(object())
        await _on_http_response(object())
        time.sleep(0.015)
        await _on_http_request(object())
        await _on_http_response(object())
    finally:
        _HTTP_RETRY_TRACKER.reset(token)
    assert tracker.requests == 2
    assert tracker.backoff_ms >= 10


async def test_openai_chat_finish_reason_and_400_retry_count() -> None:
    class _ChunkStream:
        def __init__(self, chunks: list[Any]) -> None:
            self._chunks = list(chunks)

        def __aiter__(self) -> AsyncIterator[Any]:
            return self._gen()

        async def _gen(self) -> AsyncIterator[Any]:
            for chunk in self._chunks:
                yield chunk

        async def close(self) -> None:
            return None

    class _FakeCompletions:
        def __init__(self) -> None:
            self.calls = 0

        async def create(self, **kwargs: Any) -> _ChunkStream:
            self.calls += 1
            if self.calls == 1:
                req = httpx2.Request("POST", "https://example.test/v1/chat/completions")
                resp = httpx2.Response(400, request=req)
                raise APIStatusError(
                    "unknown parameter parallel_tool_calls",
                    response=resp,  # type: ignore[arg-type]
                    body={"error": {"message": "parallel_tool_calls"}},
                )
            chunk1 = SimpleNamespace(
                usage=None,
                choices=[
                    SimpleNamespace(
                        finish_reason=None,
                        delta=SimpleNamespace(content="ok", tool_calls=None),
                    )
                ],
            )
            chunk2 = SimpleNamespace(
                usage=None,
                choices=[
                    SimpleNamespace(
                        finish_reason="stop",
                        delta=SimpleNamespace(content="", tool_calls=None),
                    )
                ],
            )
            return _ChunkStream([chunk1, chunk2])

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    llm = LLM(_settings(), client=fake_client)  # type: ignore[arg-type]
    tools: Any = [{"type": "function", "function": {"name": "read_file", "parameters": {}}}]
    events = [e async for e in llm.stream_turn([{"role": "user", "content": "hi"}], tools=tools)]
    done = events[-1]
    assert isinstance(done, TurnComplete)
    assert done.finish_reason == "stop"
    assert done.retry_count == 0
    assert done.retry_backoff_ms == 0
    assert done.param_fallback_count == 1
    assert llm.last_retry_stats == (0, 0)
    assert llm.last_param_fallback_count == 1


async def test_stream_interrupted_updates_retry_stats_and_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("xsgent.llm.asyncio.sleep", fast_sleep)

    class _BoomStream:
        def __aiter__(self) -> AsyncIterator[Any]:
            return self._gen()

        async def _gen(self) -> AsyncIterator[Any]:
            raise APIConnectionError(request=httpx2.Request("POST", "https://example.test"))  # type: ignore[arg-type]
            yield  # pragma: no cover

        async def close(self) -> None:
            return None

    class _FakeCompletions:
        async def create(self, **_kwargs: Any) -> _BoomStream:
            return _BoomStream()

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    llm = LLM(_settings(), client=fake_client)  # type: ignore[arg-type]
    with pytest.raises(LLMError):
        async for _ in llm.stream_turn([{"role": "user", "content": "hi"}]):
            pass
    # STREAM_RETRIES = 2, base=1.0 -> delays 1.0s + 2.0s = 3000ms
    assert llm.last_retry_stats == (2, 3000)


async def test_protocols_send_records_retry_stats(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("xsgent.protocols._http._sleep", fast_sleep)
    attempts = 0

    def handler(_request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx2.Response(503, json={"error": {"message": "busy"}})
        return httpx2.Response(200, text="ok")

    transport = httpx2.MockTransport(handler)
    endpoint = Endpoint(
        api="anthropic",
        base_url="https://example.test",
        api_key="sk",
        model="claude",
        max_retries=2,
    )
    stats = {"retry_count": 0, "retry_backoff_ms": 0}
    async with httpx2.AsyncClient(transport=transport) as client:
        resp = await send(
            client,
            endpoint,
            "POST",
            "https://example.test/v1/messages",
            headers={},
            body={"a": 1},
            retry_stats=stats,
        )
        await resp.aclose()
    assert stats == {"retry_count": 1, "retry_backoff_ms": 500}


def test_turn_collector_and_responses_finish_reason() -> None:
    collector = TurnCollector()
    done = collector.complete([], finish_reason="end_turn")
    assert done.finish_reason == "stop"

    ep = Endpoint(api="openai-responses", base_url="https://x.test", api_key="k", model="m")
    p_len = openai_responses.Parser(ep, None)
    p_len.feed(
        "response.completed",
        {
            "type": "response.completed",
            "response": {
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
            },
        },
    )
    assert p_len.finish().finish_reason == "length"

    p_none = openai_responses.Parser(ep, None)
    p_none.feed("response.output_text.delta", {"type": "response.output_text.delta", "delta": "hi"})
    assert p_none.finish().finish_reason is None

    # protocols.stream_turn 签名接受 retry_stats
    assert "retry_stats" in protocols.stream_turn.__code__.co_varnames


# ---------------------------------------------------------------- L1: fingerprint & session meta


def test_harness_fingerprint_and_git_sha_reader(tmp_path: Path) -> None:
    fp1 = harness_fingerprint()
    fp2 = harness_fingerprint()
    assert fp1["xsgent_version"] == __version__
    assert fp1 == fp2
    # 返回副本，外部改动不影响缓存
    fp1["xsgent_version"] = "mutated"
    assert harness_fingerprint()["xsgent_version"] == __version__

    # ref 文件
    repo1 = tmp_path / "repo1"
    (repo1 / ".git" / "refs" / "heads").mkdir(parents=True)
    (repo1 / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (repo1 / ".git" / "refs" / "heads" / "main").write_text("abcdef1234567890\n", encoding="utf-8")
    assert _read_git_sha_from_dir(repo1) == "abcdef1"

    # detached HEAD
    repo2 = tmp_path / "repo2"
    (repo2 / ".git").mkdir(parents=True)
    (repo2 / ".git" / "HEAD").write_text("1234567890abcdef\n", encoding="utf-8")
    assert _read_git_sha_from_dir(repo2) == "1234567"

    # worktree gitdir 文件 + packed-refs
    common = tmp_path / "common_git"
    common.mkdir()
    (common / "packed-refs").write_text(
        "# pack-refs\nfedcba9876543210 refs/heads/wt\n", encoding="utf-8"
    )
    wt_git = common / "worktrees" / "w1"
    wt_git.mkdir(parents=True)
    (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
    (wt_git / "HEAD").write_text("ref: refs/heads/wt\n", encoding="utf-8")
    repo3 = tmp_path / "repo3"
    repo3.mkdir()
    (repo3 / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
    assert _read_git_sha_from_dir(repo3) == "fedcba9"

    # 无 .git
    assert _read_git_sha_from_dir(tmp_path / "empty") is None


def test_session_create_records_harness_version_and_sha(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    assert session.path is not None
    events = _read_events(session.path)
    meta = events[0]
    assert meta["type"] == "meta"
    assert meta["xsgent_version"] == __version__
    assert "harness_git_sha" in meta


# ---------------------------------------------------------------- L1: tools / search / symbols


async def test_tools_record_target_paths_edit_lines_and_compacted_chars(tmp_path: Path) -> None:
    target = tmp_path / "demo.py"
    target.write_text("a = 1\nb = 2\n", encoding="utf-8")

    registry = build_default_registry(tmp_path)
    policy = _policy(tmp_path)

    # read_file
    read_meta = ToolExecMeta()
    await registry.execute(
        "read_file", json.dumps({"path": "demo.py"}), policy=policy, telemetry=read_meta
    )
    assert read_meta.target_paths == ["demo.py"]

    # edit_file 成功 -> 精确行 diff
    edit_meta = ToolExecMeta()
    await registry.execute(
        "edit_file",
        json.dumps({"path": "demo.py", "old_string": "b = 2", "new_string": "b = 3\nc = 4"}),
        policy=policy,
        telemetry=edit_meta,
    )
    assert edit_meta.target_paths == ["demo.py"]
    assert edit_meta.edit_lines_added == 2
    assert edit_meta.edit_lines_removed == 1

    # edit_file 失败（未命中）也记录尝试路径
    fail_meta = ToolExecMeta()
    with pytest.raises(ToolError, match="没有找到 old_string"):
        await registry.execute(
            "edit_file",
            json.dumps({"path": "demo.py", "old_string": "NOT_EXIST", "new_string": "x"}),
            policy=policy,
            telemetry=fail_meta,
        )
    assert fail_meta.target_paths == ["demo.py"]

    # write_file 覆盖
    write_meta = ToolExecMeta()
    await registry.execute(
        "write_file",
        json.dumps({"path": "demo.py", "content": "a = 1\n"}),
        policy=policy,
        telemetry=write_meta,
    )
    assert write_meta.target_paths == ["demo.py"]
    assert write_meta.edit_lines_added == 0
    assert write_meta.edit_lines_removed == 2

    # CommandMeta & _compact_command_output
    cmd_meta = ToolExecMeta(cmd=CommandMeta(command_prefix="pytest"))
    cmd_policy = SandboxExecutionPolicy(
        mode=SandboxMode.WORKSPACE_WRITE, workspace_root=tmp_path, session_id="s1"
    )
    cmd_ctx = ToolContext(root=tmp_path, policy=cmd_policy, telemetry=cmd_meta)
    long_text = "\n".join(f"line {i}" for i in range(400))
    _compact_command_output(long_text, "pytest", cmd_ctx)
    assert cmd_meta.cmd is not None
    assert cmd_meta.cmd.output_compacted is True
    assert cmd_meta.cmd.output_compacted_chars > 0
    assert cmd_meta.cmd.output_compacted_chars < cmd_meta.cmd.output_raw_chars
    d = cmd_meta.cmd.to_dict()
    assert "output_compacted_chars" in d
    assert "filter_fallback_reason" in d


def test_tool_exec_meta_target_paths_cap_and_dedup() -> None:
    meta = ToolExecMeta()
    meta.add_target_path("./a\\b.py")
    meta.add_target_path("a/b.py")
    for i in range(25):
        meta.add_target_path(f"f{i}.py")
    assert meta.target_paths[0] == "a/b.py"
    assert len(meta.target_paths) == 20


async def test_search_and_symbol_tools_record_target_paths(tmp_path: Path) -> None:
    src = tmp_path / "mod.py"
    src.write_text("def hello():\n    return 42\n", encoding="utf-8")
    registry = ToolRegistry(tmp_path)
    register_search_tools(registry)
    register_symbol_tools(registry)
    policy = _policy(tmp_path)

    grep_meta = ToolExecMeta()
    await registry.execute(
        "grep",
        json.dumps({"pattern": "hello", "path": "mod.py"}),
        policy=policy,
        telemetry=grep_meta,
    )
    assert grep_meta.target_paths == ["mod.py"]

    out_meta = ToolExecMeta()
    await registry.execute(
        "outline",
        json.dumps({"path": "mod.py"}),
        policy=policy,
        telemetry=out_meta,
    )
    assert out_meta.target_paths == ["mod.py"]

    sym_meta = ToolExecMeta()
    await registry.execute(
        "read_symbol",
        json.dumps({"path": "mod.py", "name": "hello"}),
        policy=policy,
        telemetry=sym_meta,
    )
    assert sym_meta.target_paths == ["mod.py"]


async def test_mcp_discovery_records_search_and_call_meta(tmp_path: Path) -> None:
    from pydantic import BaseModel

    class EmptyArgs(BaseModel):
        pass

    async def noop(_args: EmptyArgs, _ctx: ToolContext) -> str:
        return "ok"

    base = ToolRegistry(tmp_path)
    base.register(Tool("calculate", "math calc", EmptyArgs, noop, read_only=True))
    base.register(Tool("outline", "code outline", EmptyArgs, noop, read_only=True))
    base.register(
        Tool("srv_echo", "echo tool", EmptyArgs, noop, read_only=True, source="mcp:srv")
    )
    visible = discovery_registry(base, defer_builtin=True)
    policy = _policy(tmp_path)

    search_meta = ToolExecMeta()
    await visible.execute(
        SEARCH,
        json.dumps({"query": "calculate"}),
        policy=policy,
        telemetry=search_meta,
    )
    assert search_meta.discovery == {
        "action": "search",
        "query": "calculate",
        "total_matches": 1,
        "returned": 1,
        "deferred_builtin_hits": 1,
    }

    wrapped = ToolCall(
        id="c1",
        name=CALL,
        arguments=json.dumps({"name": "calculate", "arguments": {}}),
    )
    resolved, disc = resolve_mcp_call_with_meta(base, wrapped)
    assert resolved.name == "calculate"
    assert disc == {
        "action": "call",
        "target_tool": "calculate",
        "target_source": "builtin",
        "is_deferred_builtin": True,
    }


# ---------------------------------------------------------------- L1: loop.py telemetry & worktree


async def test_agent_loop_emits_v2_telemetry_and_git_net_diff(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    # 初始化本地 git 仓库以便触发 checkpoint 与 git_net_diff
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    f = repo / "a.txt"
    f.write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)

    class _FakeLLM:
        model_name = "fake-model"
        api_kind = "anthropic"
        provider_id = "test-prov"
        last_retry_stats = (0, 0)

        def __init__(self) -> None:
            self.step = 0

        async def stream_turn(
            self, _messages: Any, tools: Any = None, **_kw: Any
        ) -> AsyncIterator[Any]:
            self.step += 1
            if self.step == 1:
                self.last_retry_stats = (1, 250)
                yield TurnComplete(
                    AssistantTurn(
                        content="",
                        tool_calls=[
                            ToolCall("r1", "read_file", json.dumps({"path": "a.txt"})),
                        ],
                    ),
                    usage=TokenUsage(10, 5, 15),
                    finish_reason="tool_calls",
                    retry_count=1,
                    retry_backoff_ms=250,
                )
            elif self.step == 2:
                self.last_retry_stats = (0, 0)
                yield TurnComplete(
                    AssistantTurn(
                        content="",
                        tool_calls=[
                            ToolCall(
                                "e1",
                                "edit_file",
                                json.dumps(
                                    {"path": "a.txt", "old_string": "one", "new_string": "one\ntwo"}
                                ),
                            )
                        ],
                    ),
                    usage=TokenUsage(20, 5, 25),
                    finish_reason="tool_calls",
                )
            else:
                self.last_retry_stats = (0, 0)
                yield TurnComplete(
                    AssistantTurn(content="done"),
                    usage=TokenUsage(30, 5, 35),
                    finish_reason="stop",
                )

    interjections = ["顺便加一行注释"]

    def take_interjections() -> list[str]:
        out = list(interjections)
        interjections.clear()
        return out

    from xsgent.agent.approval import ApprovalService

    store = SessionStore(tmp_path / "sessions")
    session = store.create(repo)
    registry = build_default_registry(repo)
    agent = Agent(
        llm=_FakeLLM(),  # type: ignore[arg-type]
        registry=registry,
        approval_service=ApprovalService(session),
        checkpoints=True,
        take_interjections=take_interjections,
    )
    await agent.run(session, "edit a.txt")

    assert session.path is not None
    events = _read_events(session.path)
    started = next(e for e in events if e["type"] == "turn/started")
    completed = next(e for e in events if e["type"] == "turn/completed")
    assert started["harness"]["protocol"] == "anthropic"
    assert started["harness"]["provider"] == "test-prov"
    assert started["harness"]["xsgent_version"] == __version__
    assert completed["harness"]["prompt_hash"] is not None
    assert completed["harness"]["tools_hash"] is not None
    assert completed["counts"]["interjections"] == 1
    assert completed["timing_ms"]["llm_retry"] == 250
    assert completed["git_net_diff"] == {"files": 1, "added": 1, "removed": 0}

    interj_events = [e for e in events if e["type"] == "turn/interjection"]
    assert len(interj_events) == 1
    assert interj_events[0]["chars"] == len("顺便加一行注释")

    llm_calls = [e for e in events if e["type"] == "llm/call" and e["purpose"] == "main"]
    assert len(llm_calls) == 3
    assert llm_calls[0]["gap_ms"] is None
    assert llm_calls[0]["retry_count"] == 1
    assert llm_calls[0]["retry_backoff_ms"] == 250
    assert llm_calls[0]["finish_reason"] == "tool_calls"
    assert llm_calls[0]["protocol"] == "anthropic"
    assert llm_calls[0]["provider"] == "test-prov"
    assert isinstance(llm_calls[1]["gap_ms"], int) and llm_calls[1]["gap_ms"] >= 0
    assert llm_calls[2]["finish_reason"] == "stop"

    tool_events = [e for e in events if e["type"] == "tool/executed"]
    read_ev = next(e for e in tool_events if e["tool"] == "read_file")
    assert read_ev["target_paths"] == ["a.txt"]
    edit_ev = next(e for e in tool_events if e["tool"] == "edit_file")
    assert edit_ev["target_paths"] == ["a.txt"]
    assert edit_ev["edit"] == {"added_lines": 1, "removed_lines": 0}


async def test_worktree_close_and_apply_telemetry(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True)
    (tmp_path / "base.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "base.txt"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)

    wt_store = WorktreeStore(tmp_path)
    rec = wt_store.create("t1")
    (Path(rec.path) / "new.txt").write_text("hello\n", encoding="utf-8")

    from xsgent.agent.approval import ApprovalService

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    registry = build_default_registry(tmp_path)
    agent = Agent(
        llm=SimpleNamespace(model_name="m"),  # type: ignore[arg-type]
        registry=registry,
        approval_service=ApprovalService(session),
    )

    note, summary = await agent._close_worktree(rec, "worker", "add new file")
    assert "worktree_id=" in note
    assert summary is not None
    assert summary["id"] == rec.id
    assert summary["state"] == "committed"
    assert summary["changed_files"] == 1
    assert summary["merged"] is False
    assert summary["conflict"] is False
    assert summary["empty_discarded"] is False

    # worktree_apply emits worktree/applied
    await agent._run_worktree_tool(
        ToolCall("wa1", "worktree_apply", json.dumps({"worktree_id": rec.id, "check_only": True})),
        session,
    )
    assert session.path is not None
    events = _read_events(session.path)
    applied = [e for e in events if e["type"] == "worktree/applied"]
    assert len(applied) == 1
    assert applied[0]["worktree_id"] == rec.id
    assert applied[0]["check_only"] is True
    assert applied[0]["ok"] is True
    assert applied[0]["conflict"] is False


# ---------------------------------------------------------------- L1: board & swarm metrics


async def test_board_and_swarm_summary_metrics(tmp_path: Path) -> None:
    board = TaskBoard()
    t1 = await board.create("task one")
    t2 = await board.create("task two")
    assert t1.created_mono > 0
    assert t1.first_claimed_mono is None
    assert t1.rejected_count == 0

    time.sleep(0.01)
    claimed = await board.claim(t1.id, "w1")
    first_ts = claimed.first_claimed_mono
    assert first_ts is not None
    await board.complete(t1.id, "w1", "r1", attempt=1, review=True)
    await board.review(t1.id, "v1", approve=False, feedback="fix")
    assert t1.rejected_count == 1
    await board.claim(t1.id, "w1")
    assert t1.first_claimed_mono == first_ts  # 首次领取时间不覆盖
    await board.complete(t1.id, "w1", "r2", attempt=2, review=True)
    await board.review(t1.id, "v1", approve=True, feedback="ok")

    await board.claim(t2.id, "w1")
    await board.complete(t2.id, "w1", "done", attempt=1, review=False)

    async def noop_factory(*_args: Any) -> Any:
        raise AssertionError("not called")

    rt = SwarmRuntime(
        board=board,
        registry=ToolRegistry(tmp_path),
        experts={},
        factory=noop_factory,
    )
    metrics = rt.summary_metrics()
    assert metrics["tasks_total"] == 2
    assert metrics["tasks_completed"] == 2
    assert metrics["queue_wait_ms_total"] >= 10
    assert metrics["queue_wait_ms_avg"] >= 5
    assert metrics["tasks_rejected_once"] == 1
    assert metrics["tasks_reapproved"] == 1
    assert metrics["reapproval_rate"] == 1.0
    assert metrics["avg_attempts_per_task"] == 1.5
    assert metrics["worker_idle_ratio"] == 0.0

    # TurnAccumulator interjections
    acc = TurnAccumulator(
        turn_id="t1", trigger="user", agent="main", model="m", reasoning_effort=None
    )
    acc.interjections += 2
    assert acc.counts_dict()["interjections"] == 2
