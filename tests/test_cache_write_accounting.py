"""C0 cache_write_tokens 端到端记账测试（协议解析、TokenUsage、互斥计费与审计信封）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from xsgent.agent.cost import calculate_cost, cost_to_dict
from xsgent.agent.telemetry import usage_to_dict
from xsgent.app.audit.economics import aggregate_tokens_and_cost
from xsgent.config import ModelPrice, load_settings
from xsgent.llm import TokenUsage
from xsgent.protocols._base import Endpoint
from xsgent.protocols.anthropic import Parser as AnthropicParser


def test_token_usage_cache_write_none_vs_zero_and_addition() -> None:
    unobserved = TokenUsage(prompt_tokens=1000, completion_tokens=100, total_tokens=1100)
    assert unobserved.cache_write_tokens is None
    assert unobserved.cache_write_coverage == 0.0
    assert unobserved.uncached_tokens == 1000
    assert "cache_write_tokens" not in usage_to_dict(unobserved)

    zero_write = TokenUsage(
        prompt_tokens=1000,
        completion_tokens=100,
        total_tokens=1100,
        cached_tokens=600,
        cache_reported=True,
        cache_write_tokens=0,
    )
    assert zero_write.cache_write_tokens == 0
    assert zero_write.cache_write_coverage == 1.0
    assert zero_write.uncached_tokens == 400
    assert usage_to_dict(zero_write)["cache_write_tokens"] == 0

    with_write = TokenUsage(
        prompt_tokens=1000,
        completion_tokens=100,
        total_tokens=1100,
        cached_tokens=200,
        cache_reported=True,
        cache_write_tokens=500,
        cache_write_5m_tokens=300,
        cache_write_1h_tokens=200,
    )
    assert with_write.uncached_tokens == 800
    assert with_write.ordinary_input_tokens == 300

    combined_unobserved = unobserved + unobserved
    assert combined_unobserved.cache_write_tokens is None

    combined = unobserved + with_write
    assert combined.cache_write_tokens == 500
    assert combined.cache_write_5m_tokens == 300
    assert combined.cache_write_1h_tokens == 200
    assert combined.observed_cache_write_prompt_tokens == 1000
    assert combined.cache_write_coverage == pytest.approx(0.5)


def test_anthropic_parser_preserves_cache_write_tokens_and_ttl_breakdown() -> None:
    ep = Endpoint(
        api="anthropic",
        base_url="https://api.anthropic.com",
        api_key="sk-test",
        model="claude-sonnet-4-5",
    )
    parser = AnthropicParser(ep, state={})
    parser.feed(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "model": "claude-sonnet-4-5",
                "usage": {
                    "input_tokens": 120,
                    "cache_read_input_tokens": 800,
                    "cache_creation_input_tokens": 500,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": 300,
                        "ephemeral_1h_input_tokens": 200,
                    },
                },
            },
        },
    )
    parser.feed(
        "message_delta",
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 80},
        },
    )
    parser.feed("message_stop", {"type": "message_stop"})
    completed = parser.finish()
    usage = completed.usage
    assert usage is not None
    assert usage.prompt_tokens == 1420
    assert usage.cached_tokens == 800
    assert usage.cache_write_tokens == 500
    assert usage.cache_write_5m_tokens == 300
    assert usage.cache_write_1h_tokens == 200
    assert usage.uncached_tokens == 620
    assert usage.ordinary_input_tokens == 120
    assert usage.completion_tokens == 80


def test_mutually_exclusive_billing_and_unknown_write_price_never_zero() -> None:
    usage = TokenUsage(
        prompt_tokens=1_000_000,
        completion_tokens=100_000,
        total_tokens=1_100_000,
        cached_tokens=400_000,
        cache_reported=True,
        cache_write_tokens=300_000,
        cache_write_5m_tokens=200_000,
        cache_write_1h_tokens=100_000,
    )
    priced = ModelPrice(
        model="claude-sonnet-4-5",
        input_per_million=3.0,
        cached_input_per_million=0.3,
        cache_write_5m_per_million=3.75,
        cache_write_1h_per_million=6.0,
        output_per_million=15.0,
    )
    bill = calculate_cost(usage, priced)
    assert bill.cache_write_cost_known is True
    # uncached = 300k * 3.0 = 0.90; cached = 400k * 0.3 = 0.12
    # write = 200k * 3.75 + 100k * 6.0 = 0.75 + 0.60 = 1.35; output = 100k * 15 = 1.50
    assert bill.input_cost == pytest.approx(0.90)
    assert bill.cached_input_cost == pytest.approx(0.12)
    assert bill.cache_write_cost == pytest.approx(1.35)
    assert bill.output_cost == pytest.approx(1.50)
    assert bill.total_cost == pytest.approx(3.87)
    assert cost_to_dict(bill)["cache_write_cost"] == pytest.approx(1.35)

    no_write_price = ModelPrice(
        model="claude-sonnet-4-5",
        input_per_million=3.0,
        cached_input_per_million=0.3,
        output_per_million=15.0,
    )
    bill_unknown = calculate_cost(usage, no_write_price)
    assert bill_unknown.cache_write_cost_known is False
    # Unknown write price retains a labelled estimate at input rate, never a proven bound.
    assert bill_unknown.cache_write_cost == pytest.approx(0.90)
    assert bill_unknown.total_cost > bill_unknown.input_cost + bill_unknown.cached_input_cost


def test_parse_config_pricing_accepts_cache_write_rates(tmp_path: Path) -> None:
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[pricing."claude-sonnet-4-5"]\n'
        "input_per_million = 3.0\n"
        "output_per_million = 15.0\n"
        "cached_input_per_million = 0.3\n"
        "cache_write_per_million = 3.75\n"
        "cache_write_5m_per_million = 3.75\n"
        "cache_write_1h_per_million = 6.0\n",
        encoding="utf-8",
    )
    settings = load_settings(path=cfg, env={}, require_model=False)
    assert len(settings.pricing) == 1
    p = settings.pricing[0]
    assert p.cache_write_per_million == 3.75
    assert p.cache_write_5m_per_million == 3.75
    assert p.cache_write_1h_per_million == 6.0


def test_economics_audit_envelope_marks_unknown_write_price() -> None:
    usage_ev = {
        "type": "usage",
        "purpose": "main",
        "prompt_tokens": 1000,
        "completion_tokens": 100,
        "total_tokens": 1100,
        "cached_tokens": 200,
        "cache_reported": True,
        "cache_write_tokens": 500,
        "cache_write_observed_prompt_tokens": 1000,
    }
    llm_ev = {
        "type": "llm/call",
        "purpose": "main",
        "model": "claude-sonnet-4-5",
        "status": "ok",
        "duration_ms": 500,
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "total_tokens": 1100,
            "cached_tokens": 200,
            "cache_write_tokens": 500,
        },
    }
    unconfigured_price = ModelPrice(
        model="claude-sonnet-4-5",
        input_per_million=3.0,
        cached_input_per_million=0.3,
        output_per_million=15.0,
    )
    res_unknown = aggregate_tokens_and_cost(
        [usage_ev], [llm_ev], [], prices={"claude-sonnet-4-5": unconfigured_price}
    )
    assert res_unknown["cache_write_tokens"] == 500
    assert res_unknown["cost_coverage"]["cache_write_price_known"] is False
    assert res_unknown["cache_write_cost_envelope"]["unknown"] is True
    assert res_unknown["cache_write_cost_envelope"]["value"] is None

    configured_price = ModelPrice(
        model="claude-sonnet-4-5",
        input_per_million=3.0,
        cached_input_per_million=0.3,
        cache_write_per_million=3.75,
        output_per_million=15.0,
    )
    res_known = aggregate_tokens_and_cost(
        [usage_ev], [llm_ev], [], prices={"claude-sonnet-4-5": configured_price}
    )
    assert res_known["cost_coverage"]["cache_write_price_known"] is True
    assert res_known["cache_write_cost_envelope"]["unknown"] is False
    assert res_known["cache_write_cost_envelope"]["value"] == pytest.approx(500 / 1_000_000 * 3.75)


def test_unknown_write_price_closes_budget_and_audit() -> None:
    from xsgent.llm import BudgetLimitError, SpendBudget

    price = ModelPrice(model="test", input_per_million=1, output_per_million=1)
    usage = TokenUsage(1000, 100, 1100, cache_write_tokens=500)
    budget = SpendBudget(1, lambda u, p: calculate_cost(u, p).total_cost, price)
    budget.charge(usage, price)
    assert budget.unknown
    with pytest.raises(BudgetLimitError):
        budget.ensure_available()
    raw = usage_to_dict(usage)
    agg = aggregate_tokens_and_cost(
        [{"type": "usage", **raw}],
        [{"type": "llm/call", "model": "test", "usage": raw}],
        [],
        prices={"test": price},
    )
    assert not agg["cost_coverage"]["complete"]
    assert agg["main_cost"] is None


def test_mixed_observation_does_not_report_complete_write_pricing() -> None:
    price = ModelPrice(
        model="test", input_per_million=1, output_per_million=1, cache_write_per_million=2
    )
    raw = [
        usage_to_dict(TokenUsage(1000, 100, 1100, cache_write_tokens=500)),
        usage_to_dict(TokenUsage(1000, 100, 1100)),
    ]
    agg = aggregate_tokens_and_cost(
        [{"type": "usage", **u} for u in raw],
        [{"type": "llm/call", "model": "test", "usage": u} for u in raw],
        [],
        prices={"test": price},
    )
    assert agg["cache_write_reporting_coverage"] == 0.5
    assert agg["cache_write_cost_envelope"]["unknown"]
    assert not agg["cost_coverage"]["complete"]
