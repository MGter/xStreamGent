"""L1：多轮对话的账（价格配置、费用折算、/stats 与 JSON 输出）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from xsgent.agent.cost import calculate_cost, format_cost
from xsgent.agent.session import Session
from xsgent.agent.stats import format_stats
from xsgent.config import ConfigError, find_model_price, load_settings
from xsgent.llm import TokenUsage


def _write(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf8")
    return path


def test_calculate_cost_handles_cached_tokens_and_multi_turn_sum() -> None:
    from xsgent.config import ModelPrice

    price = ModelPrice(
        model="m",
        input_per_million=2.0,
        output_per_million=4.0,
        cached_input_per_million=0.5,
    )
    # 两轮累计：prompt=1000（其中缓存 200），completion=500
    usage = TokenUsage(
        prompt_tokens=1000, completion_tokens=500, total_tokens=1500, cached_tokens=200
    )
    cost = calculate_cost(usage, price)
    assert cost.input_cost == pytest.approx(800 / 1_000_000 * 2.0)
    assert cost.cached_input_cost == pytest.approx(200 / 1_000_000 * 0.5)
    assert cost.output_cost == pytest.approx(500 / 1_000_000 * 4.0)
    assert cost.total_cost == pytest.approx(0.0037)
    assert format_cost(cost) == "$0.003700"

    # 未配置缓存价格时，缓存部分沿用普通输入价；缓存数超过输入数时按输入数封顶
    plain = ModelPrice(model="m", input_per_million=1.0, output_per_million=1.0)
    clamped = calculate_cost(
        TokenUsage(prompt_tokens=100, completion_tokens=0, total_tokens=100, cached_tokens=999),
        plain,
    )
    assert clamped.total_cost == pytest.approx(100 / 1_000_000)


def test_pricing_config_parsing_and_validation(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        'api_key = "k"\n'
        "model = \"m1\"\n"
        "[pricing.m1]\n"
        "input_per_million = 1.5\n"
        "output_per_million = 3\n"
        "cached_input_per_million = 0.3\n"
        "currency = \"USD\"\n",
    )
    settings = load_settings(env={}, path=path)
    price = find_model_price(settings, "m1")
    assert price is not None
    assert (price.input_per_million, price.output_per_million, price.cached_input_per_million) == (
        1.5,
        3.0,
        0.3,
    )
    assert find_model_price(settings, "unknown") is None

    with pytest.raises(ConfigError, match=r"price|pricing|input_per_million"):
        load_settings(
            env={},
            path=_write(
                tmp_path,
                'api_key = "k"\n[pricing.m1]\ninput_per_million = 1.0\n',
            ),
        )
    with pytest.raises(ConfigError, match="非负有限数字"):
        load_settings(
            env={},
            path=_write(
                tmp_path,
                'api_key = "k"\n[pricing.m1]\n'
                "input_per_million = -1\noutput_per_million = 2\n",
            ),
        )
    with pytest.raises(ConfigError, match="未知配置项"):
        load_settings(
            env={},
            path=_write(
                tmp_path,
                'api_key = "k"\n[pricing.m1]\n'
                "input_per_million = 1\noutput_per_million = 2\ncost = 3\n",
            ),
        )


def test_format_stats_shows_cost_only_when_priced(tmp_path: Path) -> None:
    from xsgent.config import ModelPrice

    session = Session(id="s", created_at="now", cwd=str(tmp_path))
    session.usage = TokenUsage(
        prompt_tokens=1_000, completion_tokens=500, total_tokens=1_500, cached_tokens=200
    )
    price = ModelPrice(
        model="m",
        input_per_million=2.0,
        output_per_million=4.0,
        cached_input_per_million=0.5,
    )
    text = format_stats(session, "base", [], price=price)
    assert "估算费用：$0.003700" in text
    assert "估算费用" not in format_stats(session, "base", [])
