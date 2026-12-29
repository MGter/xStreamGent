"""Phase D 异步网页搜索与抓取回注（wait=false）单元测试。"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import pytest
from _runtime_factories import make_agent, make_branch_engine
from pydantic import SecretStr

from xsgent.agent import web_fetch, web_search
from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch.models import BranchSpec, InboxEnvelope
from xsgent.agent.session import Session
from xsgent.agent.tools import (
    ToolError,
    bind_user_prompt,
    bind_web_async,
    bind_web_digest,
    build_default_registry,
)
from xsgent.agent.web_async import WebAsyncContext, WebAsyncManager
from xsgent.agent.web_common import (
    EXTERNAL_WEB_CONTENT_NOTICE,
    EXTERNAL_WEB_FETCH_NOTICE,
    SearchHit,
)
from xsgent.config import ConfigError, WebSearchConfig, _parse_web_search
from xsgent.llm import AssistantTurn, TextDelta, TokenUsage, ToolCall, TurnComplete


def _ds_config(**overrides: Any) -> WebSearchConfig:
    base: dict[str, Any] = {
        "provider": "deepseek",
        "api_key": SecretStr("sk-test"),
        "base_url": "https://api.deepseek.com",
        "max_results": 5,
        "timeout_seconds": 20.0,
        "digest": False,
    }
    base.update(overrides)
    return WebSearchConfig(**base)


class _ScriptedLLM:
    """最小脚本化 LLM：依次返回预设回复，并记录每拍收到的消息。"""

    def __init__(self, turns: Sequence[AssistantTurn]) -> None:
        self._turns = list(turns)
        self.model_name = "test-model"
        self.seen_messages: list[list[dict[str, Any]]] = []

    async def stream_turn(
        self,
        messages: list[Any],
        tools: list[Any] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[Any]:
        del tools, kwargs
        self.seen_messages.append([dict(m) for m in messages])
        turn = self._turns.pop(0) if self._turns else AssistantTurn(content="done")
        if turn.content:
            yield TextDelta(text=turn.content)
        yield TurnComplete(
            turn=turn,
            usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )


def test_web_result_envelope_serialization_and_format() -> None:
    """InboxEnvelope 支持 kind='web_result'、request_id 往返序列化与提示词渲染。"""
    env = InboxEnvelope(
        id="e1",
        kind="web_result",
        sender="web-1",
        text="job_id=web-1 | status=completed | web_search：xsgent\nref=out-1\n结果正文",
        request_id="req-abc",
    )
    restored = InboxEnvelope.from_dict(env.to_dict())
    assert restored.kind == "web_result"
    assert restored.request_id == "req-abc"
    formatted = restored.format_for_prompt()
    assert formatted.startswith("[异步网页结果]")
    assert "job_id=web-1" in formatted
    assert "ref=out-1" in formatted


def test_max_inflight_async_config_validation() -> None:
    """max_inflight_async 支持默认 3、文件/env 覆盖以及 1–10 范围校验。"""
    cfg = _parse_web_search(
        {"XSGENT_WEB_SEARCH_API_KEY": "sk-test"},
        {},
    )
    assert cfg is not None
    assert cfg.max_inflight_async == 3

    cfg_env = _parse_web_search(
        {
            "XSGENT_WEB_SEARCH_API_KEY": "sk-test",
            "XSGENT_WEB_SEARCH_MAX_INFLIGHT_ASYNC": "7",
        },
        {},
    )
    assert cfg_env is not None
    assert cfg_env.max_inflight_async == 7

    cfg_file = _parse_web_search(
        {"XSGENT_WEB_SEARCH_API_KEY": "sk-test"},
        {"web_search": {"max_inflight_async": 5}},
    )
    assert cfg_file is not None
    assert cfg_file.max_inflight_async == 5

    with pytest.raises(ConfigError, match="1 到 10"):
        _parse_web_search(
            {
                "XSGENT_WEB_SEARCH_API_KEY": "sk-test",
                "XSGENT_WEB_SEARCH_MAX_INFLIGHT_ASYNC": "0",
            },
            {},
        )

    with pytest.raises(ConfigError, match="1 到 10"):
        _parse_web_search(
            {"XSGENT_WEB_SEARCH_API_KEY": "sk-test"},
            {"web_search": {"max_inflight_async": 11}},
        )


async def test_wait_false_without_runtime_raises(tmp_path: Path) -> None:
    """无 web_async 运行时调用 wait=false 必须立即抛明确 ToolError。"""
    registry = build_default_registry(tmp_path, web_search=_ds_config())
    with pytest.raises(ToolError, match="不支持 wait=false"):
        await registry.execute("web_search", json.dumps({"query": "python", "wait": False}))
    with pytest.raises(ToolError, match="不支持 wait=false"):
        await registry.execute(
            "web_fetch",
            json.dumps({"url": "https://example.org/doc", "wait": False}),
        )


async def test_web_search_and_fetch_wait_false_return_running_and_deliver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """web_search 与 web_fetch 在 wait=false 下立即返回 job_id/running，完成后投递 web_result。"""
    search_gate = asyncio.Event()
    fetch_gate = asyncio.Event()
    delivered: list[InboxEnvelope] = []

    def fake_search_fetch(
        config: WebSearchConfig,
        query: str,
        max_results: int | None,
        *,
        ori_question: str | None = None,
    ) -> list[SearchHit]:
        del config, max_results, ori_question
        time.sleep(0.02)
        return [SearchHit(title="Python 官网", url="https://python.org", snippet=f"关于 {query}")]

    def fake_fetch_page_raw(config: WebSearchConfig, url: str) -> tuple[str, str]:
        del config
        time.sleep(0.02)
        return url, "# 正文标题\n\n这是抓取到的 Markdown 正文。"

    monkeypatch.setattr(web_search, "_fetch", fake_search_fetch)
    monkeypatch.setattr(web_fetch, "fetch_page_raw", fake_fetch_page_raw)

    registry = build_default_registry(tmp_path, web_search=_ds_config(max_inflight_async=3))
    manager = WebAsyncManager(deliver=delivered.append, max_inflight=3)
    async_ctx = WebAsyncContext(manager=manager, request_id="req-1", owner_branch_id="trunk")

    with bind_web_async(async_ctx):
        res_search = json.loads(
            await registry.execute("web_search", json.dumps({"query": "python", "wait": False}))
        )
        res_fetch = json.loads(
            await registry.execute(
                "web_fetch",
                json.dumps({"url": "https://example.org/page", "wait": False}),
            )
        )
        assert res_search["job_id"] == "web-1"
        assert res_search["status"] == "running"
        assert res_fetch["job_id"] == "web-2"
        assert res_fetch["status"] == "running"
        assert manager.inflight_count == 2
        search_gate.set()
        fetch_gate.set()

    await manager.wait_all()
    assert manager.inflight_count == 0
    assert len(delivered) == 2

    by_job = {env.sender: env for env in delivered}
    env_s = by_job["web-1"]
    assert env_s.kind == "web_result"
    assert env_s.request_id == "req-1"
    assert "job_id=web-1" in env_s.text
    assert "web_search：python" in env_s.text
    assert "ref=out-" in env_s.text
    assert EXTERNAL_WEB_CONTENT_NOTICE in env_s.text
    assert "https://python.org" in env_s.text

    env_f = by_job["web-2"]
    assert env_f.kind == "web_result"
    assert env_f.request_id == "req-1"
    assert "job_id=web-2" in env_f.text
    assert "web_fetch：https://example.org/page" in env_f.text
    assert "ref=out-" in env_f.text
    assert EXTERNAL_WEB_FETCH_NOTICE in env_f.text
    assert "这是抓取到的 Markdown 正文" in env_f.text


async def test_web_async_snapshot_isolation_preserves_prompt_and_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """后台任务在发起方退出 ContextVar 后仍持有提交时的 user_prompt 与 web_digest 快照。"""
    gate = asyncio.Event()
    observed: dict[str, Any] = {}
    delivered: list[InboxEnvelope] = []
    fake_digest_marker = object()

    registry = build_default_registry(tmp_path, web_search=_ds_config())
    manager = WebAsyncManager(deliver=delivered.append, max_inflight=3)
    async_ctx = WebAsyncContext(manager=manager, request_id="req-snap", owner_branch_id="trunk")

    async def runner() -> str:
        from xsgent.agent import tools as tools_mod

        await gate.wait()
        observed["prompt"] = tools_mod._CURRENT_USER_PROMPT.get()
        observed["digest"] = tools_mod._CURRENT_WEB_DIGEST.get()
        return "ok"

    del registry, tmp_path, monkeypatch
    with (
        bind_user_prompt("原始用户问题"),
        bind_web_digest(fake_digest_marker),
        bind_web_async(async_ctx),
    ):
        job_id = manager.submit(
            runner,
            kind="web_search",
            summary="snapshot-test",
            request_id="req-snap",
            user_prompt="原始用户问题",
            web_digest=fake_digest_marker,
        )
    assert job_id == "web-1"
    # 此处已退出 with 块，放行后台任务验证其仍读到提交时快照
    gate.set()
    await manager.wait_all()
    assert observed["prompt"] == "原始用户问题"
    assert observed["digest"] is fake_digest_marker
    assert len(delivered) == 1


async def test_web_async_failure_always_delivers_envelope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """超时、429、异常与裁剪失败都必须投递带 job_id 与失败原因的 web_result 失败信封。"""
    delivered: list[InboxEnvelope] = []
    manager = WebAsyncManager(deliver=delivered.append, max_inflight=5)
    async_ctx = WebAsyncContext(manager=manager, request_id="req-err", owner_branch_id="trunk")

    # 1. 429 / ToolError
    def fail_429(
        config: WebSearchConfig,
        query: str,
        max_results: int | None,
        *,
        ori_question: str | None = None,
    ) -> list[SearchHit]:
        del config, query, max_results, ori_question
        raise ToolError("网页搜索被限流（HTTP 429），请稍后重试")

    monkeypatch.setattr(web_search, "_fetch", fail_429)
    registry = build_default_registry(tmp_path, web_search=_ds_config(max_inflight_async=5))

    with bind_web_async(async_ctx):
        res1 = json.loads(
            await registry.execute("web_search", json.dumps({"query": "rate", "wait": False}))
        )
        assert res1["job_id"] == "web-1"

    # 2. TimeoutError
    async def fail_timeout() -> str:
        raise TimeoutError("请求超时 20s")

    job2 = manager.submit(
        fail_timeout,
        kind="web_fetch",
        summary="web_fetch：https://example.org/slow",
        request_id="req-err",
    )

    # 3. 裁剪异常（如 digest_web_results 意外抛出 RuntimeError）
    async def fail_digest() -> str:
        raise RuntimeError("Micro-Fork 裁剪崩溃")

    job3 = manager.submit(
        fail_digest,
        kind="web_search",
        summary="web_search：digest-boom",
        request_id="req-err",
    )

    await manager.wait_all()
    assert len(delivered) == 3
    by_id = {env.sender: env for env in delivered}

    assert by_id["web-1"].kind == "web_result"
    assert "status=failed" in by_id["web-1"].text
    assert "HTTP 429" in by_id["web-1"].text

    assert by_id[job2].kind == "web_result"
    assert "status=failed" in by_id[job2].text
    assert "请求超时 20s" in by_id[job2].text

    assert by_id[job3].kind == "web_result"
    assert "status=failed" in by_id[job3].text
    assert "Micro-Fork 裁剪崩溃" in by_id[job3].text


async def test_web_async_max_inflight_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """并发超过 max_inflight_async 立即抛明确中文 ToolError，完成后释放槽位。"""
    release = asyncio.Event()
    delivered: list[InboxEnvelope] = []

    def slow_fetch(
        config: WebSearchConfig,
        query: str,
        max_results: int | None,
        *,
        ori_question: str | None = None,
    ) -> list[SearchHit]:
        del config, query, max_results, ori_question
        time.sleep(0.05)
        return [SearchHit(title="ok", url="https://example.org/ok")]

    monkeypatch.setattr(web_search, "_fetch", slow_fetch)
    registry = build_default_registry(tmp_path, web_search=_ds_config(max_inflight_async=2))
    manager = WebAsyncManager(deliver=delivered.append, max_inflight=3)
    async_ctx = WebAsyncContext(manager=manager, request_id="req-lim", owner_branch_id="trunk")

    with bind_web_async(async_ctx):
        j1 = json.loads(
            await registry.execute("web_search", json.dumps({"query": "q1", "wait": False}))
        )
        j2 = json.loads(
            await registry.execute("web_search", json.dumps({"query": "q2", "wait": False}))
        )
        assert j1["job_id"] == "web-1"
        assert j2["job_id"] == "web-2"
        with pytest.raises(ToolError, match="已达上限（2）"):
            await registry.execute("web_search", json.dumps({"query": "q3", "wait": False}))

    release.set()
    await manager.wait_all()
    assert manager.inflight_count == 0
    assert len(delivered) == 2

    # 释放槽位后可再次提交
    with bind_web_async(async_ctx):
        j3 = json.loads(
            await registry.execute("web_search", json.dumps({"query": "q3", "wait": False}))
        )
        assert j3["job_id"] == "web-3"
    await manager.wait_all()
    assert len(delivered) == 3


async def test_turn_end_guard_waits_and_injects_before_final_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """回合收尾守卫：仍有在飞异步任务时自动等待并进入下一拍注入结果后再结束回合。"""

    def delayed_search(
        config: WebSearchConfig,
        query: str,
        max_results: int | None,
        *,
        ori_question: str | None = None,
    ) -> list[SearchHit]:
        del config, max_results, ori_question
        time.sleep(0.08)
        return [
            SearchHit(title="关键证据", url="https://example.org/fact", snippet=f"命中 {query}")
        ]

    monkeypatch.setattr(web_search, "_fetch", delayed_search)
    registry = build_default_registry(tmp_path, web_search=_ds_config(max_inflight_async=3))
    llm = _ScriptedLLM(
        [
            AssistantTurn(
                content="",
                tool_calls=[
                    ToolCall(
                        id="call_1",
                        name="web_search",
                        arguments=json.dumps({"query": "xsgent-async", "wait": False}),
                    )
                ],
            ),
            # 模型急着在后台任务未结束时就收尾
            AssistantTurn(content="我去搜了，先结束。"),
            # 收尾守卫等待并注入 web_result 后进入下一拍
            AssistantTurn(content="根据检索结果，命中 xsgent-async。"),
        ]
    )
    session = Session(id="sess-guard", created_at="now", cwd=str(tmp_path), model="test-model")
    agent = make_agent(
        llm=llm,  # type: ignore[arg-type]
        registry=registry,
        approval_service=ApprovalService(session),
        max_turns=6,
    )
    try:
        answer = await agent.run(session, "查一下 xsgent-async", request_id="req-guard")
    finally:
        await agent.aclose()

    assert answer == "根据检索结果，命中 xsgent-async。"
    assert len(llm.seen_messages) == 3
    third_turn_texts = [str(m.get("content") or "") for m in llm.seen_messages[2]]
    assert any(
        "[异步网页结果]" in t and "https://example.org/fact" in t for t in third_turn_texts
    )


async def test_branch_async_result_routes_only_to_branch_inbox(tmp_path: Path) -> None:
    """归属路由：子分支发起的 web_result 仅进入该子分支自己的信箱，严禁污染 Trunk。"""
    from xsgent.agent.branch.engine import BranchTurnResult

    gate = asyncio.Event()
    engine = make_branch_engine(
        parent_session_id="parent-1",
        trunk_goal="测试归属隔离",
        trunk_messages_provider=lambda: [],
        snapshot_dir=None,
    )

    async def _noop_runner(
        handle: Any, prompt: str, initial_messages: Any
    ) -> BranchTurnResult:
        del handle, prompt, initial_messages
        await gate.wait()
        return BranchTurnResult(status="completed", answer="ok")

    engine.set_runner(_noop_runner)
    handle = engine.spawn_handle(
        BranchSpec(description="子分支检索", prompt="search docs", name="researcher")
    )
    # 确保处于 running 状态，且接收到的异步结果只入该分支信箱
    handle.snapshot.state = "running"

    registry = build_default_registry(tmp_path, web_search=_ds_config())
    branch_session = Session(id="sess-branch", created_at="now", cwd=str(tmp_path))
    trunk_session = Session(id="sess-trunk", created_at="now", cwd=str(tmp_path))
    branch_agent = make_agent(
        llm=_ScriptedLLM([]),  # type: ignore[arg-type]
        registry=registry,
        approval_service=ApprovalService(branch_session),
        branch_engine=engine,
        branch_id=handle.snapshot.branch_id,
        take_interjections=handle.drain_inbox,
    )
    trunk_agent = make_agent(
        llm=_ScriptedLLM([]),  # type: ignore[arg-type]
        registry=registry,
        approval_service=ApprovalService(trunk_session),
        branch_engine=engine,
        branch_id="trunk",
    )

    try:
        branch_mgr = branch_agent._get_web_async()
        branch_mgr.submit(
            lambda: asyncio.sleep(0, result="子分支私有结果"),
            kind="web_search",
            summary="branch-query",
            request_id="req-branch",
        )
        await branch_mgr.wait_all()

        assert not engine.trunk_inbox
        assert len(handle.inbox) == 1
        assert handle.inbox[0].kind == "web_result"
        assert "子分支私有结果" in handle.inbox[0].text

        trunk_mgr = trunk_agent._get_web_async()
        trunk_mgr.submit(
            lambda: asyncio.sleep(0, result="Trunk 私有结果"),
            kind="web_search",
            summary="trunk-query",
            request_id="req-trunk",
        )
        await trunk_mgr.wait_all()

        assert len(engine.trunk_inbox) == 1
        assert engine.trunk_inbox[0].kind == "web_result"
        assert "Trunk 私有结果" in engine.trunk_inbox[0].text
        assert len(handle.inbox) == 1
    finally:
        gate.set()
        await branch_agent.aclose()
        await trunk_agent.aclose()
        await engine.aclose()


async def test_cancel_and_stale_request_id_dropped(tmp_path: Path) -> None:
    """会话关闭/中断 cancel 在飞任务，且 request_id 不匹配的旧信封会被丢弃。"""
    delivered: list[InboxEnvelope] = []
    started = asyncio.Event()
    cancelled_flag = asyncio.Event()
    manager = WebAsyncManager(deliver=delivered.append, max_inflight=3)

    async def forever() -> str:
        started.set()
        try:
            await asyncio.sleep(60)
            return "never"
        except asyncio.CancelledError:
            cancelled_flag.set()
            raise

    manager.submit(forever, kind="web_search", summary="long-job", request_id="req-old")
    await started.wait()
    assert manager.inflight_count == 1
    await manager.aclose()
    assert cancelled_flag.is_set()
    assert manager.inflight_count == 0
    assert delivered == []

    # 校验过期 request_id 信封被 Agent._inject_interjections 丢弃
    engine = make_branch_engine(
        parent_session_id="parent-stale",
        trunk_goal="测试跨回合隔离",
        trunk_messages_provider=lambda: [],
        snapshot_dir=None,
    )
    engine.enqueue_trunk_envelope(
        InboxEnvelope(
            id="old-env",
            kind="web_result",
            sender="web-old",
            text="job_id=web-old | status=completed | old\n旧回合结果",
            request_id="req-1",
        )
    )
    engine.enqueue_trunk_envelope(
        InboxEnvelope(
            id="cur-env",
            kind="web_result",
            sender="web-cur",
            text="job_id=web-cur | status=completed | cur\n当前回合结果",
            request_id="req-2",
        )
    )
    registry = build_default_registry(tmp_path, web_search=_ds_config())
    llm = _ScriptedLLM([AssistantTurn(content="ok")])
    session = Session(id="sess-stale", created_at="now", cwd=str(tmp_path), model="test-model")
    agent = make_agent(
        llm=llm,  # type: ignore[arg-type]
        registry=registry,
        approval_service=ApprovalService(session),
        branch_engine=engine,
        branch_id="trunk",
    )
    try:
        answer = await agent.run(session, "新一回合", request_id="req-2")
    finally:
        await agent.aclose()
        await engine.aclose()

    assert answer == "ok"
    all_contents = [str(m.get("content") or "") for m in session.messages]
    assert not any("旧回合结果" in c for c in all_contents)
    assert any("当前回合结果" in c for c in all_contents)
