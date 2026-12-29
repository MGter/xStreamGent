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
    assert stats.record_prompt(prompt, [])[0] is None
    assert stats.record_prompt(prompt, [])[0] is None
    note, changed = stats.record_prompt(prompt.replace("A", "A2"), [])
    assert changed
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


def test_usage_sample_persistence_metrics_snapshot_and_charts(tmp_path: Path) -> None:
    """持久化用量/tok/s/缓存采样，重放后能汇总快照、生成走势图与费用节省统计。"""
    from xsgent.agent.session import SessionStore
    from xsgent.agent.stats import build_metrics_snapshot, sparkline, stacked_bar
    from xsgent.config import ModelPrice
    from xsgent.llm import UsageSample

    # 1. UsageSample 计算边界
    s = UsageSample(
        prompt_tokens=2000,
        completion_tokens=400,
        total_tokens=2400,
        cached_tokens=1500,
        reasoning_tokens=100,
        duration_ms=5000,
        ttft_ms=500,
        generation_ms=4000,
    )
    assert s.uncached_tokens == 500
    assert s.cache_hit_rate == 0.75
    assert s.tok_per_s == 100.0
    assert s.e2e_tok_per_s == 80.0
    assert UsageSample(completion_tokens=10, duration_ms=10).tok_per_s is None

    # 2. sparkline 与 stacked_bar
    assert len(sparkline([10.0, 20.0, None, 50.0, 80.0])) == 5
    assert "·" in sparkline([10.0, None, 80.0])
    bar = stacked_bar([(70, "█"), (20, "▓"), (10, "░")], width=20)
    assert len(bar) == 20 and "█" in bar and "▓" in bar and "░" in bar

    # 3. JSONL 持久化 + 重放（含子代理缓存字段）
    store = SessionStore(tmp_path / "sessions")
    session = store.create(tmp_path)
    session.record_usage(
        TokenUsage(
            prompt_tokens=4000,
            completion_tokens=200,
            total_tokens=4200,
            cached_tokens=3000,
            reasoning_tokens=50,
        ),
        duration_ms=4500,
        ttft_ms=500,
        generation_ms=4000,
        model="demo-model",
    )
    session.record_usage(
        TokenUsage(
            prompt_tokens=6000,
            completion_tokens=600,
            total_tokens=6600,
            cached_tokens=5400,
            reasoning_tokens=150,
        ),
        duration_ms=6500,
        ttft_ms=400,
        generation_ms=6000,
        model="demo-model",
    )
    session.record_subagent_result(
        child_id="sub-1",
        label="subagent-1",
        description="调研",
        status="completed",
        usage=TokenUsage(
            prompt_tokens=1000,
            completion_tokens=100,
            total_tokens=1100,
            cached_tokens=800,
            reasoning_tokens=20,
        ),
    )

    reloaded = store.load(session.id)
    assert len(reloaded.usage_history) == 2
    assert reloaded.usage_history[0].tok_per_s == 50.0
    assert reloaded.usage_history[1].tok_per_s == 100.0
    assert reloaded.subagent_usage.cached_tokens == 800
    assert reloaded.subagent_usage.reasoning_tokens == 20

    price = ModelPrice(
        model="demo-model",
        input_per_million=2.0,
        cached_input_per_million=0.5,
        output_per_million=8.0,
    )
    snap = build_metrics_snapshot(
        reloaded,
        max_context_tokens=20_000,
        system_prompt="base\n\n# Env\nok",
        tool_schemas=[],
        price=price,
    )
    assert snap["usage"]["total"] == 10_800
    assert snap["usage"]["grandTotal"] == 11_900
    assert snap["cache"]["hitRate"] == 0.84
    # 加权平均 tok/s：(200 + 600) / (4 + 6) = 80.0
    assert snap["speed"]["avgTokPerSec"] == 80.0
    assert snap["speed"]["latestTokPerSec"] == 100.0
    assert snap["speed"]["peakTokPerSec"] == 100.0
    assert snap["speed"]["avgTtftMs"] == 450
    assert snap["context"]["ratio"] == 0.3
    assert snap["cost"]["saved"] > 0

    rendered = format_stats(
        reloaded,
        "base\n\n# Env\nok",
        [],
        price=price,
        max_context_tokens=20_000,
    )
    assert "构成 [" in rendered
    assert "缓存：[" in rendered and "84.0%" in rendered
    assert "速率：最近 100.0 tok/s · 均值 80.0 tok/s · 峰值 100.0 tok/s" in rendered
    assert "窗口：[" in rendered and "30.0%" in rendered
    assert "缓存节省" in rendered
