"""Verified-bound reservation primitives, cancellation and legacy admission safety.

No guessed tokenizer or fixed output estimate enables concurrent provider sends.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from xsgent.agent.branch import BranchControlError, BranchEngine
from xsgent.agent.cost import calculate_cost
from xsgent.agent.runtime_config import BranchEngineLimits, BranchRuntimeBindings
from xsgent.config import ModelPrice
from xsgent.llm import BudgetLimitError, SpendBudget, TokenUsage

PRICE = ModelPrice(model="synthetic", input_per_million=1, output_per_million=1)


def _budget(limit: float = .001) -> SpendBudget:
    return SpendBudget(limit, lambda u, p: calculate_cost(u, p).total_cost, PRICE)


async def test_verified_quotes_overlap_only_within_proved_bound() -> None:
    budget = _budget()
    started = 0
    two_started = asyncio.Event()

    async def one():
        nonlocal started
        async with budget.verified_reservation(upper_cost_usd=.0004, price=PRICE) as ticket:
            budget.mark_sent(ticket)
            started += 1
            if started == 2:
                two_started.set()
            await asyncio.wait_for(two_started.wait(), timeout=2)
            assert budget.settle(ticket, usage=TokenUsage(150, 100, 250))
            assert not budget.settle(ticket, usage=TokenUsage(150, 100, 250))

    await asyncio.gather(one(), one())
    assert budget.reserved == 0
    assert budget.spent == pytest.approx(.0005)
    assert not budget.unknown


async def test_waiting_reserved_and_legacy_get_released_without_extra_send() -> None:
    budget = _budget()
    entered = asyncio.Event()
    release = asyncio.Event()
    legacy = asyncio.Event()

    async def one():
        async with budget.verified_reservation(upper_cost_usd=.0008, price=PRICE) as ticket:
            budget.mark_sent(ticket)
            entered.set()
            await release.wait()
            budget.settle(ticket, usage=TokenUsage(100, 100, 200))

    async def fallback():
        async with budget.serial_admission():
            legacy.set()
            budget.charge(TokenUsage(100, 100, 200), PRICE)

    task = asyncio.create_task(one())
    await entered.wait()
    waiting = asyncio.create_task(fallback())
    await asyncio.sleep(0)
    assert not legacy.is_set()
    release.set()
    await asyncio.wait_for(asyncio.gather(task, waiting), timeout=2)
    assert legacy.is_set()
    assert budget.reserved == 0
    assert budget.spent == pytest.approx(.0004)


async def test_waiting_verified_quote_wakes_after_reconcile() -> None:
    budget = _budget()
    entered, release, admitted = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def first():
        async with budget.verified_reservation(upper_cost_usd=.0008, price=PRICE) as ticket:
            budget.mark_sent(ticket)
            entered.set()
            await release.wait()
            budget.settle(ticket, usage=TokenUsage(100, 100, 200))

    async def second():
        async with budget.verified_reservation(upper_cost_usd=.0007, price=PRICE) as ticket:
            admitted.set()
            budget.mark_sent(ticket)
            budget.settle(ticket, usage=TokenUsage(100, 100, 200))

    first_task = asyncio.create_task(first())
    await entered.wait()
    second_task = asyncio.create_task(second())
    await asyncio.sleep(0)
    assert not admitted.is_set()
    release.set()
    await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=2)
    assert admitted.is_set()
    assert budget.reserved == 0
    assert budget.spent == pytest.approx(.0004)


async def test_unsent_cancel_releases_without_marking_account_unknown() -> None:
    budget = _budget()
    admitted = asyncio.Event()

    async def one():
        async with budget.verified_reservation(upper_cost_usd=.0009, price=PRICE):
            admitted.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(one())
    await admitted.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert budget.reserved == 0
    assert not budget.unknown and budget.spent == 0
    async with budget.verified_reservation(upper_cost_usd=.0009, price=PRICE):
        pass


async def test_sent_cancel_invalidates_waiting_quote_before_send() -> None:
    budget = _budget()
    async with budget.verified_reservation(upper_cost_usd=.0005, price=PRICE) as waiting:
        async with budget.verified_reservation(upper_cost_usd=.0005, price=PRICE) as sent:
            budget.mark_sent(sent)
            # No usage on exit: request may be billed.
        assert budget.unknown
        with pytest.raises(BudgetLimitError):
            budget.mark_sent(waiting)
    assert budget.reserved == 0


async def test_bound_breach_accounts_actual_and_denies_unsent_work() -> None:
    budget = _budget()
    async with budget.verified_reservation(upper_cost_usd=.0004, price=PRICE) as waiting:
        async with budget.verified_reservation(upper_cost_usd=.0004, price=PRICE) as sent:
            budget.mark_sent(sent)
            assert budget.settle(sent, usage=TokenUsage(200, 900, 1100))
            assert budget.spent == pytest.approx(.0011)
            assert budget.unknown
            assert not budget.settle(sent, usage=TokenUsage(200, 900, 1100))
        with pytest.raises(BudgetLimitError):
            budget.mark_sent(waiting)
    assert budget.reserved == 0
    with pytest.raises(BudgetLimitError):
        async with budget.serial_admission():
            pytest.fail("unknown spend cannot admit a fallback request")


@pytest.mark.parametrize("bound", [float("inf"), float("nan"), -.01])
async def test_invalid_quote_is_not_admitted(bound: float) -> None:
    budget = _budget()
    with pytest.raises(ValueError):
        async with budget.verified_reservation(upper_cost_usd=bound, price=PRICE):
            pytest.fail("invalid bound admitted")
    assert budget.reserved == 0


def test_external_tokens_unique_reservation_and_reconcile() -> None:
    engine = BranchEngine.from_runtime(limits=BranchEngineLimits(token_budget=1000))
    with engine.verified_token_reservation(600) as ticket:
        with pytest.raises(BranchControlError), engine.verified_token_reservation(600):
            pytest.fail("double admission")
        engine.mark_token_reservation_sent(ticket)
        assert engine.reconcile_token_reservation(ticket, actual_tokens=500)
        assert not engine.reconcile_token_reservation(ticket, actual_tokens=500)
    assert engine.reserved_tokens == 0
    assert engine.total_tokens_used() == 500
    assert not engine.token_usage_unknown


def test_inflight_token_budget_restarts_as_unknown(tmp_path: Path) -> None:
    bindings = BranchRuntimeBindings(parent_session_id="synthetic", snapshot_dir=tmp_path)
    limits = BranchEngineLimits(token_budget=1000)
    engine = BranchEngine.from_runtime(limits=limits, bindings=bindings)
    with engine.verified_token_reservation(600) as ticket:
        engine.mark_token_reservation_sent(ticket)
        restored = BranchEngine.from_runtime(limits=limits, bindings=bindings)
        assert restored.restore_state()
        assert restored.token_usage_unknown
        with pytest.raises(BranchControlError), restored.verified_token_reservation(100):
            pytest.fail("unknown persisted usage was treated as zero")
        engine.reconcile_token_reservation(ticket, actual_tokens=400)
    settled = BranchEngine.from_runtime(limits=limits, bindings=bindings)
    assert settled.restore_state()
    assert settled.total_tokens_used() == 400
    assert not settled.token_usage_unknown


def test_token_send_requires_durable_pending_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = BranchEngine.from_runtime(
        limits=BranchEngineLimits(token_budget=1000),
        bindings=BranchRuntimeBindings(snapshot_dir=tmp_path),
    )
    monkeypatch.setattr(engine, "save_state", lambda: False)
    with (
        engine.verified_token_reservation(600) as ticket,
        pytest.raises(BranchControlError, match="未发送"),
    ):
        engine.mark_token_reservation_sent(ticket)
    assert engine.reserved_tokens == 0
    assert not engine.token_usage_unknown
    assert engine.total_tokens_used() == 0
