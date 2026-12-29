"""回归测试：stats.py 主会话上下文窗口不被辅助请求（title/suggest/compaction 等）覆盖。"""

from __future__ import annotations

from pathlib import Path

from xsgent.agent.session import SessionStore
from xsgent.agent.stats import build_metrics_snapshot, is_main_usage_sample
from xsgent.llm import TokenUsage


def test_is_main_usage_sample_filters_auxiliary_purposes() -> None:
    class _Sample:
        def __init__(self, purpose: str) -> None:
            self.purpose = purpose

    assert is_main_usage_sample(_Sample("")) is True
    assert is_main_usage_sample(_Sample("main")) is True
    assert is_main_usage_sample(_Sample("subagent")) is True
    for aux in (
        "title",
        "suggest",
        "compaction",
        "web_digest",
        "auto_review",
        "goal_eval",
        "instruction_cleaning",
        "branch_router",
    ):
        assert is_main_usage_sample(_Sample(aux)) is False


def test_build_metrics_snapshot_keeps_main_context_window_after_aux_calls(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.record_usage(
        TokenUsage(prompt_tokens=24300, completion_tokens=11, total_tokens=24311),
        model="synthetic-route/model-a",
        purpose="main",
    )
    session.record_usage(
        TokenUsage(prompt_tokens=180, completion_tokens=12, total_tokens=192, cached_tokens=100),
        model="synthetic-route/model-a",
        purpose="title",
    )
    session.record_usage(
        TokenUsage(prompt_tokens=241, completion_tokens=59, total_tokens=300),
        model="synthetic-route/model-a",
        purpose="suggest",
    )

    snap = build_metrics_snapshot(
        session,
        system_prompt="system",
        tool_schemas=[],
        max_context_tokens=256_000,
    )
    assert snap["context"]["lastPrompt"] == 24300
    assert snap["context"]["current"] == 24300
    assert snap["context"]["ratio"] == round(24300 / 256_000, 4)
    assert snap["speed"]["requestCount"] == 3
    assert snap["speed"]["mainRequestCount"] == 1
    assert snap["speed"]["auxRequestCount"] == 2
    assert snap["cache"]["cachedTokens"] == 100
    assert snap["cache"]["mainCachedTokens"] == 0
    assert snap["cache"]["mainObservedPromptTokens"] == 0
    assert snap["cache"]["mainPromptTokens"] == 24300



def test_build_metrics_snapshot_falls_back_to_estimate_when_only_aux_calls_exist(
    tmp_path: Path,
) -> None:
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.record_usage(
        TokenUsage(prompt_tokens=241, completion_tokens=20, total_tokens=261),
        model="demo-model",
        purpose="title",
    )

    snap = build_metrics_snapshot(
        session,
        system_prompt="hello system prompt",
        tool_schemas=[],
        max_context_tokens=128_000,
    )
    assert snap["context"]["lastPrompt"] == 0
    assert snap["context"]["current"] == snap["context"]["estimated"]
    assert snap["speed"]["mainRequestCount"] == 0
    assert snap["speed"]["auxRequestCount"] == 1


async def test_web_snapshot_keeps_main_context_after_auxiliary_sample(
    tmp_path: Path,
) -> None:
    """同一真实 Web Hub 的 meta、metrics 与会话重读使用同一主链口径。"""
    from pydantic import SecretStr

    from xsgent.config import Settings
    from xsgent.web.hub import Hub

    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.record_usage(
        TokenUsage(prompt_tokens=18_000, completion_tokens=200, total_tokens=18_200,
                   cache_reported=True),
        purpose="main",
        model="synthetic-model",
    )
    session.record_usage(
        TokenUsage(prompt_tokens=100, completion_tokens=8, total_tokens=108,
                   cached_tokens=80),
        purpose="web_digest",
        model="synthetic-model",
    )
    hub = Hub(
        settings=Settings(api_key=SecretStr("fake"), model="synthetic-model"),
        root=tmp_path,
        store=store,
    )
    view = await hub._open(session.id)
    snapshot = hub._snapshot(view)
    assert snapshot["meta"]["context"]["used"] == 18_000
    assert snapshot["metrics"]["context"]["current"] == 18_000
    assert snapshot["metrics"]["speed"]["mainRequestCount"] == 1
    assert snapshot["metrics"]["speed"]["auxRequestCount"] == 1
    assert snapshot["metrics"]["cache"]["cachedTokens"] == 80
    assert snapshot["metrics"]["cache"]["mainCachedTokens"] == 0
    assert snapshot["metrics"]["cache"]["mainObservedPromptTokens"] == 18_000
