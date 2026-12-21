"""H10.7 效率统计：缓存 token、工具输出量、前缀缓存诊断。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from xsgent.agent.session import Session
from xsgent.agent.stats import SessionStats, format_stats, prompt_sections, stats_for
from xsgent.llm import TokenUsage, _parse_usage  # pyright: ignore[reportPrivateUsage]


def test_parse_usage_reads_cache_and_reasoning() -> None:
    raw = SimpleNamespace(
        prompt_tokens=1000,
        completion_tokens=200,
        total_tokens=1200,
        prompt_tokens_details=SimpleNamespace(cached_tokens=800),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=50),
    )
    usage = _parse_usage(raw)
    assert (usage.cached_tokens, usage.reasoning_tokens) == (800, 50)
    assert usage.cache_hit_rate == 0.8
    deepseek = SimpleNamespace(
        prompt_tokens=10, completion_tokens=1, total_tokens=11, prompt_cache_hit_tokens=4
    )
    assert _parse_usage(deepseek).cached_tokens == 4


def test_prefix_change_detected() -> None:
    stats = SessionStats()
    prompt = "base\n\n# Project\nA\n\n# Environment\nB"
    assert stats.record_prompt(prompt, []) is None
    assert stats.record_prompt(prompt, []) is None
    note = stats.record_prompt(prompt.replace("A", "A2"), [])
    assert note is not None and "Project" in note
    assert [title for title, _ in prompt_sections(prompt)] == ["base", "Project", "Environment"]


def test_format_stats(tmp_path: Path) -> None:
    session = Session(id="s", created_at="now", cwd=str(tmp_path))
    session.usage = TokenUsage(
        prompt_tokens=100, completion_tokens=10, total_tokens=110, cached_tokens=60
    )
    session.messages.append({"role": "user", "content": "hello"})
    stats_for(session).record_tool("read_file", "x" * 300, 0.1)
    stats_for(session).record_tool("grep", "错误：bad", 0.2)
    text = format_stats(session, "base\n\n# Environment\nE", [])
    assert "缓存命中 60，60%" in text
    assert "read_file" in text and "工具结果" not in text
    assert "系统提示词·Environment" in text
