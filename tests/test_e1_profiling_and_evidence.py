"""PR C tests: SpendBudget admission profiling, wall-time interval merge, and sanitized evidence."""

from __future__ import annotations

import asyncio
import json

import pytest

from xsgent.app.audit import (
    EVIDENCE_PACK_SCHEMA_VERSION,
    build_sanitized_evidence_pack,
    find_evidence_pack_leaks,
    merge_intervals,
    profile_execution_spans,
)
from xsgent.config import ModelPrice
from xsgent.llm import ACTIVE_EXECUTION_UNIT, SpendBudget, TokenUsage


def _dummy_cost(usage: TokenUsage, price: ModelPrice) -> float:
    return (
        usage.prompt_tokens * price.input_per_million
        + usage.completion_tokens * price.output_per_million
    ) / 1_000_000.0


@pytest.mark.asyncio
async def test_serial_two_workers_preserves_exclusion_and_separates_wait_from_execution() -> None:
    price = ModelPrice(
        model="synthetic-model",
        input_per_million=1.0,
        output_per_million=2.0,
        currency="USD",
    )
    budget = SpendBudget(limit=1.0, cost_of=_dummy_cost, fallback_price=price)
    w1_entered = asyncio.Event()
    intervals: list[tuple[str, float, float]] = []

    async def worker(uid: str, hold_s: float) -> None:
        tok = ACTIVE_EXECUTION_UNIT.set({"unit_id": uid, "parent_span_id": "root-1"})
        try:
            async with budget.serial_admission(call_id=f"call-{uid}"):
                if uid == "w1":
                    w1_entered.set()
                t0 = asyncio.get_running_loop().time()
                await asyncio.sleep(hold_s)
                t1 = asyncio.get_running_loop().time()
                intervals.append((uid, t0, t1))
                budget.charge(TokenUsage(prompt_tokens=100, completion_tokens=50), price)
        finally:
            ACTIVE_EXECUTION_UNIT.reset(tok)

    t1 = asyncio.create_task(worker("w1", 0.04))
    await w1_entered.wait()
    t2 = asyncio.create_task(worker("w2", 0.02))
    await asyncio.gather(t1, t2)

    # Safety semantics: w1 and w2 execution intervals must NOT overlap
    assert len(intervals) == 2
    assert intervals[0][0] == "w1"
    assert intervals[1][0] == "w2"
    assert intervals[1][1] >= intervals[0][2] - 1e-6

    # Admission telemetry distinguishes wait_ms vs held_ms
    assert len(budget.admission_events) == 2
    ev_by_unit = {e["unit_id"]: e for e in budget.admission_events}
    assert ev_by_unit["w1"]["outcome"] == "settled"
    assert ev_by_unit["w2"]["outcome"] == "settled"
    assert ev_by_unit["w1"]["held_ms"] >= 25.0
    assert ev_by_unit["w2"]["wait_ms"] >= 20.0
    assert ev_by_unit["w2"]["wait_reason"] == "spend_budget_serial_admission"


@pytest.mark.asyncio
async def test_serial_admission_records_cancellation_and_unknown_settlement() -> None:
    price = ModelPrice(
        model="synthetic-model",
        input_per_million=1.0,
        output_per_million=2.0,
        currency="USD",
    )
    budget = SpendBudget(limit=1.0, cost_of=_dummy_cost, fallback_price=price)
    w1_entered = asyncio.Event()
    release_w1 = asyncio.Event()

    async def holder() -> None:
        async with budget.serial_admission(unit_id="holder", call_id="c-hold"):
            w1_entered.set()
            await release_w1.wait()
            # Simulate unknown settlement (e.g., provider omitted usage)
            budget.charge(None, price)

    async def waiter() -> None:
        async with budget.serial_admission(unit_id="waiter", call_id="c-wait"):
            pass  # pragma: no cover

    t_hold = asyncio.create_task(holder())
    await w1_entered.wait()
    t_wait = asyncio.create_task(waiter())
    await asyncio.sleep(0.015)
    t_wait.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t_wait

    release_w1.set()
    await t_hold

    # Exactly 2 events (no duplicate cancel recording)
    assert len(budget.admission_events) == 2
    by_unit = {e["unit_id"]: e for e in budget.admission_events}
    assert by_unit["waiter"]["outcome"] == "cancelled"
    assert by_unit["waiter"]["acquired_mono"] is None
    assert by_unit["holder"]["outcome"] == "unknown"
    assert by_unit["holder"]["budget_unknown"] is True


def test_overlapping_concurrent_intervals_do_not_double_count_wall_time() -> None:
    # Two concurrent intervals: [0, 100] and [40, 140], plus a separate [200, 250]
    assert merge_intervals([(40.0, 140.0), (0.0, 100.0), (200.0, 250.0)]) == [
        (0.0, 140.0),
        (200.0, 250.0),
    ]

    spans = [
        {
            "kind": "tool",
            "unit_id": "w1",
            "call_id": "c1",
            "start_ms": 0.0,
            "end_ms": 100.0,
            "outcome": "settled",
        },
        {
            "kind": "tool",
            "unit_id": "w2",
            "call_id": "c2",
            "start_ms": 40.0,
            "end_ms": 140.0,
            "outcome": "settled",
        },
        {
            "kind": "budget_wait",
            "unit_id": "w2",
            "call_id": "c3",
            "start_ms": 140.0,
            "end_ms": 180.0,
            "outcome": "timeout",
        },
        {
            "kind": "dependency_join",
            "unit_id": "root",
            "call_id": "c4",
            "start_ms": 180.0,
            "end_ms": 200.0,
            "outcome": "restarted",
        },
    ]
    prof = profile_execution_spans(spans)
    assert prof["wall_time_ms"] == 200.0
    assert prof["busy_time_ms"] == 260.0
    assert prof["parallelism_ratio"] == 1.3
    assert prof["phases"]["tool"]["wall_time_ms"] == 140.0
    assert prof["phases"]["tool"]["busy_time_ms"] == 200.0
    assert prof["phases"]["budget_wait"]["wall_time_ms"] == 40.0
    assert prof["settlement_counts"]["settled"] == 2
    assert prof["settlement_counts"]["timeout"] == 1
    assert prof["settlement_counts"]["restarted"] == 1
    assert prof["critical_path"]["dominant_unit_id"] == "w2"


def test_per_unit_context_window_gauge_vs_cumulative_counter_and_tok_step() -> None:
    spans = [
        {
            "kind": "reasoning_stream",
            "unit_id": "w1",
            "model": "model-a",
            "reasoning_effort": "high",
            "start_ms": 0.0,
            "end_ms": 50.0,
            "outcome": "settled",
            "price_known": True,
            "context_window_tokens": 4000,
            "usage": {
                "input_tokens": 4000,
                "output_tokens": 300,
                "cache_read_tokens": 1000,
                "cache_write_tokens": 500,
                "reasoning_tokens": 120,
            },
        },
        {
            "kind": "reasoning_stream",
            "unit_id": "w1",
            "model": "model-a",
            "reasoning_effort": "high",
            "start_ms": 60.0,
            "end_ms": 120.0,
            "outcome": "settled",
            "price_known": True,
            "context_window_tokens": 7500,
            "usage": {
                "input_tokens": 7500,
                "output_tokens": 400,
                "cache_read_tokens": 3500,
                "reasoning_tokens": 200,
            },
        },
        {
            "kind": "reasoning_stream",
            "unit_id": "w1",
            "model": "model-a",
            "reasoning_effort": "high",
            "start_ms": 130.0,
            "end_ms": 170.0,
            "outcome": "unknown",
            "price_known": False,
            "context_window_tokens": 6200,
            "usage": {
                "input_tokens": 6200,
                "output_tokens": 250,
            },
        },
    ]
    prof = profile_execution_spans(spans)
    unit = prof["per_unit"]["w1"]
    # Gauge must reflect the LAST context window (6200), NOT cumulative input (17700)
    assert unit["last_context_window_tokens"] == 6200
    assert unit["peak_context_window_tokens"] == 7500
    assert unit["cumulative_input_tokens"] == 17700
    assert unit["tok_step"] == 17700
    assert unit["cumulative_output_tokens"] == 950
    assert unit["cumulative_cache_read_tokens"] == 4500
    assert unit["cumulative_cache_write_tokens"] == 500
    assert unit["cumulative_reasoning_tokens"] == 320
    assert unit["unknown_price_calls"] == 1
    assert unit["price_coverage"] == round(2 / 3, 4)


def test_sanitized_evidence_pack_blocks_canary_leaks() -> None:
    poisoned_report = {
        "mode": "live",
        "fingerprint": {
            "task_set_hash": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "provider_url": "https://private.provider.internal/v1/chat",
        },
        "summary_by_strategy": {
            "single": {"runs": 1, "pass_rate": 0.0, "private": "SENSITIVE_SUMMARY_CANARY"},
        },
        "results_by_strategy": {
            "single": [
                {
                    "task": "hard-subagent-parallel-audit",
                    "attempt": 1,
                    "passed": False,
                    "execution_ok": True,
                    "verification_ok": False,
                    "duration_s": 48.5,
                    "cost_usd": 0.015,
                    "tokens": {
                        "prompt_tokens": 1000,
                        "completion_tokens": 200,
                        "total_tokens": 1200,
                    },
                    "check_output": "FAIL /Users/alice/secret/repo sk-live-secret1234567890",
                    "raw_command": "pytest /home/dev/private",
                    "strategy_observed": {
                        "telemetry_status": "known",
                        "telemetry_reason": "SENSITIVE_OBSERVER_CANARY",
                        "observer_version": 3,
                        "subagents_spawned": 0,
                        "branch_used": False,
                        "worktree_used": False,
                        "legacy_swarm_used": False,
                        "verified_review": False,
                        "unverified_reasons": [
                            "missing_verifier",
                            "/Users/alice/should-be-dropped",
                        ],
                    },
                    "strategy_adhered": True,
                }
            ]
        },
    }
    spans = {
        "single:hard-subagent-parallel-audit:1": [
            {
                "kind": "api_ttft",
                "unit_id": "branch-secret-path-/Users/alice",
                "call_id": "req-secret-999",
                "model": "private/custom-route-model",
                "reasoning_effort": "high",
                "start_ms": 0.0,
                "end_ms": 120.0,
                "outcome": "settled",
                "price_known": True,
                "context_window_tokens": 2048,
                "raw_prompt": "Bearer supersecrettoken123456",
            }
        ]
    }
    pack = build_sanitized_evidence_pack(poisoned_report, attempt_spans=spans)
    assert pack["schema_version"] == EVIDENCE_PACK_SCHEMA_VERSION
    assert pack["task_contract_digest"] == "a" * 64
    assert find_evidence_pack_leaks(pack) == []

    dumped = json.dumps(pack, ensure_ascii=False)
    for forbidden in (
        "/Users/alice",
        "/home/dev",
        "private.provider.internal",
        "sk-live-secret",
        "supersecrettoken",
        "private/custom-route-model",
        "req-secret-999",
        "SENSITIVE_SUMMARY_CANARY",
        "SENSITIVE_OBSERVER_CANARY",
    ):
        assert forbidden not in dumped

    attempt = pack["attempts"][0]
    assert attempt["verdict_category"] == "check_failed"
    assert attempt["attempt_id"].startswith("att-")
    assert attempt["event_topology"] == [
        {
            "seq": 0,
            "kind": "api_ttft",
            "unit": "u1",
            "call": "s1",
            "parent_span": None,
            "outcome": "settled",
            "duration_ms": 120.0,
            "start_ms": 0.0,
            "end_ms": 120.0,
        }
    ]
