"""Regression checks at the newly extracted branch cancellation boundary."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from xsgent.agent import background, loop
from xsgent.agent.branch_turn_phases import (
    BranchExecutionOutcome,
    await_branch_execution,
    finalize_branch_turn,
)
from xsgent.agent.freeze import DEFAULT_FREEZE_REGISTRY
from xsgent.llm import TokenUsage


async def test_parent_cancel_updates_outcome_before_cleanup() -> None:
    child = asyncio.create_task(asyncio.sleep(60))
    outcome = BranchExecutionOutcome()
    events: list[str] = []
    engine = SimpleNamespace(mark_cancel=lambda *a: events.append("cancel"))
    ctx = SimpleNamespace(timeout_seconds=60, run_trace=object())
    handle = SimpleNamespace(snapshot=SimpleNamespace())
    waiter = asyncio.create_task(await_branch_execution(
        cast(Any, engine), cast(Any, handle), cast(Any, ctx),
        child_task=cast(Any, child), expiry_waiter=None, supervisor=None,
        policy_mode="off", outcome=outcome,
    ))
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert outcome.status == "cancelled"
    assert child.cancelled()
    assert events == ["cancel"]


@pytest.mark.parametrize("status,repeat_cancel", [
    ("cancelled", False), ("completed", False), ("cancelled", True),
])
async def test_pending_owned_writer_blocks_finish_and_saves_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: str, repeat_cancel: bool,
) -> None:
    calls: list[Any] = []
    async def settle(*, job_ids: list[str]) -> bool:
        calls.append(("settle", job_ids))
        if repeat_cancel:
            raise asyncio.CancelledError
        return True

    async def close() -> None:
        calls.append("close")

    monkeypatch.setattr(loop, "settle_branch_writers", settle)
    monkeypatch.setattr(DEFAULT_FREEZE_REGISTRY, "unlink_child", lambda *a: calls.append("unlink"))
    monkeypatch.setattr(background.JOBS, "jobs", {
        "owned": SimpleNamespace(session_id="child", returncode=None),
        "sibling": SimpleNamespace(session_id="sibling", returncode=None),
        "nested": SimpleNamespace(session_id="nested-child", returncode=None),
    })
    agent = SimpleNamespace(
        _shared_reads=SimpleNamespace(ingest_tracker=lambda *a, **kw: None),
        _registry=SimpleNamespace(remote=None),
        _worktree_store=SimpleNamespace(
            finish=lambda *a, **kw: calls.append("finish"),
            settle_writer_run=lambda *a, **kw: calls.append("settle-writer-run"),
            mark_pending_settlement=lambda *_: SimpleNamespace(state="pending_settlement"),
        ),
    )
    child = SimpleNamespace(id="child", on_branch_usage=object(), usage=TokenUsage())
    ctx = SimpleNamespace(
        run_id="run-1", child=child, child_agent=SimpleNamespace(aclose=close),
        writer_generation=1,
        child_registry=SimpleNamespace(root=tmp_path, files=None),
    )
    handle = SimpleNamespace(
        snapshot=SimpleNamespace(branch_id="branch", verify=False),
        worktree_id="wt",
    )
    handoff = SimpleNamespace(
        pending_settlement=False, cleanup_ms=0,
        save=lambda reason, **kwargs: calls.append((reason, kwargs["settled"])),
    )
    def reconcile(*_args: Any) -> bool:
        calls.append("usage")
        return True

    async def persist_pending(*_args: Any) -> None:
        calls.extend(["pending", "worktree-marker"])

    engine = SimpleNamespace(
        reconcile_usage=reconcile, writer_session_ids=lambda *_: {"child", "nested-child"},
        has_unsettled_descendants=lambda *_: False,
        persist_pending_settlement=persist_pending,
    )
    outcome = BranchExecutionOutcome(status=cast(Any, status))
    cleanup = finalize_branch_turn(
        cast(Any, agent), cast(Any, SimpleNamespace(id="parent")), cast(Any, engine),
        cast(Any, handle), cast(Any, ctx),
        outcome=outcome,
        helper_tasks=(None, None, None), handoff=cast(Any, handoff), supervisor=None,
    )
    if repeat_cancel:
        with pytest.raises(asyncio.CancelledError):
            await cleanup
    else:
        await cleanup
    if status == "completed":
        assert outcome.status == "failed"
    assert calls == [
        "usage", ("settle", ["owned", "nested"]), "pending", "worktree-marker",
        "unlink", "close", ("pending_settlement", False)
    ]
    assert handoff.pending_settlement
    assert child.on_branch_usage is None
