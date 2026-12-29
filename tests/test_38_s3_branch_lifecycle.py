"""S3: run-bound callbacks, crash/stop guards, and fail-closed worktree delivery."""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.branch import BranchControlError, BranchEngine, BranchHandle, BranchSpec
from xsgent.agent.branch.engine import BranchTurnResult
from xsgent.agent.branch.handoff import HandoffStore
from xsgent.agent.runtime_config import BranchEngineLimits, BranchRuntimeBindings
from xsgent.agent.toolchain.merge_queue import (
    AcceptanceOutcome,
    AcceptanceRequest,
    MergeQueue,
    MergeQueueError,
)
from xsgent.agent.toolchain.task_contract import TaskContract
from xsgent.agent.worktrees import WorktreeError, WorktreeStore
from xsgent.status import StatusPhase


async def test_pause_during_cleanup_cannot_wake_or_start_another_run(tmp_path: Path) -> None:
    started, stopping, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    runs: list[str] = []

    async def runner(handle: BranchHandle, _prompt: str, _messages: list[dict[str, Any]]):
        runs.append(handle.current_run_id)
        if len(runs) == 1:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopping.set()
                await release.wait()
                # Simulate a misbehaving runner swallowing cancellation.
                return BranchTurnResult(status="completed", answer="late result")
        return BranchTurnResult(status="completed", answer="new result")

    engine = BranchEngine.from_runtime(bindings=BranchRuntimeBindings(
        snapshot_dir=tmp_path / "branches", runner=runner,
    ))
    try:
        await engine.spawn(BranchSpec(name="w", description="d", prompt="p", wait=False))
        await asyncio.wait_for(started.wait(), 3)
        handle = engine.resolve("w")
        old_run = handle.current_run_id
        pause = asyncio.create_task(engine.stop("w", pause=True))
        await asyncio.wait_for(stopping.wait(), 3)
        assert handle.stopping and handle.snapshot.state == "paused"
        with pytest.raises(BranchControlError):
            engine.send("w", "must not wake")
        wait = await engine.wait(["w"], until="done", timeout_seconds=0.01)
        assert wait["timed_out"] and wait["pending"]
        release.set()
        await pause
        assert handle.snapshot.state == "paused"
        assert not handle.stopping
        assert not engine.enqueue_run_notice(handle, old_run, "stale reminder")
        assert not engine.record_phase(handle, old_run, StatusPhase.AWAITING_APPROVAL, "late")
        engine.send("w", "resume")
        await engine.wait(["w"], until="done")
        assert len(runs) == 2 and runs[0] != runs[1]
        assert handle.last_answer == "new result"
    finally:
        release.set()
        await engine.aclose()


async def test_pending_settlement_and_handoff_survive_restore(tmp_path: Path) -> None:
    async def runner(handle: BranchHandle, _prompt: str, _messages: list[dict[str, Any]]):
        assert engine.bind_run_handoff(handle, handle.current_run_id, "h-1")
        assert engine.mark_pending_settlement(handle, handle.current_run_id)
        return BranchTurnResult(status="completed", answer="cannot deliver")

    bindings = BranchRuntimeBindings(snapshot_dir=tmp_path / "branches", runner=runner)
    engine = BranchEngine.from_runtime(bindings=bindings)
    try:
        await engine.spawn(BranchSpec(name="w", description="d", prompt="p", wait=True))
        handle = engine.resolve("w")
        assert handle.snapshot.pending_settlement and handle.snapshot.state == "failed"
        assert handle.handoff_id == "h-1"
    finally:
        await engine.aclose()
    restored = BranchEngine.from_runtime(bindings=bindings)
    try:
        assert restored.restore_state()
        handle = restored.resolve("w")
        assert handle.snapshot.pending_settlement and handle.handoff_id == "h-1"
        assert not handle.snapshot.auto_resume
        restored.resume_after_restore()
        with pytest.raises(BranchControlError):
            restored.send("w", "resume")
    finally:
        await restored.aclose()


async def test_verifier_failure_after_approval_does_not_pass_target(tmp_path: Path) -> None:
    async def runner(handle: BranchHandle, _prompt: str, _messages: list[dict[str, Any]]):
        if handle.reviewer_of is None:
            return BranchTurnResult(status="completed", answer="candidate")
        with pytest.raises(BranchControlError):
            engine.submit_run_review(
                handle.reviewer_of, reviewer=handle.snapshot.branch_id,
                run_id="stale", approve=True,
            )
        engine.submit_run_review(
            handle.reviewer_of, reviewer=handle.snapshot.branch_id,
            run_id=handle.current_run_id, approve=True,
        )
        return BranchTurnResult(status="failed", error="cleanup failed")

    engine = BranchEngine.from_runtime(
        limits=BranchEngineLimits(max_review_rounds=1),
        bindings=BranchRuntimeBindings(snapshot_dir=tmp_path / "branches", runner=runner),
    )
    try:
        await engine.spawn(BranchSpec(
            name="w", description="d", prompt="p", verify=True, acceptance="check", wait=True,
        ))
        target = engine.resolve("w")
        assert target.snapshot.state == "blocked"
        assert target.snapshot.last_review_approved is False
    finally:
        await engine.aclose()


async def test_concurrent_handoff_reservation_has_unique_ids(tmp_path: Path) -> None:
    store = HandoffStore(tmp_path)
    ids = await asyncio.gather(*(asyncio.to_thread(store.reserve_handoff_id) for _ in range(8)))
    assert len(set(ids)) == 8


async def test_pending_worktree_blocks_finish_reopen_apply_remove_and_queue(
    tmp_path: Path,
) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "test")
    git("config", "user.email", "test@example.test")
    (tmp_path / "a.txt").write_text("old", encoding="utf-8")
    git("add", "a.txt")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    store = WorktreeStore(tmp_path)
    record = store.create("pending")
    path = Path(record.path)
    (path / "a.txt").write_text("new", encoding="utf-8")
    committed = store.finish(record.id, "candidate")
    assert committed.head_commit
    contract = TaskContract(
        task_id="pending", base_commit=base, goal="change a",
        write_scope=["a.txt"], acceptance=["check"], contract="v1",
    )
    queue = MergeQueue(tmp_path, target_ref="HEAD")
    queue.enqueue(contract, committed.head_commit, worktree_id=record.id)

    class Accept:
        async def run(self, request: AcceptanceRequest) -> AcceptanceOutcome:
            return AcceptanceOutcome(
                passed=True, summary="fixture passed",
                item_results={item: True for item in request.acceptance_items},
                checks=[{"name": "pytest", "source": "pytest", "kind": "test",
                         "execution": "completed", "coverage": "complete",
                         "issue_count": 0, "exit_code": 0}],
                verdict="clean", execution="completed", coverage="complete",
            )

    report = await queue.process(Accept())
    assert report.passed
    store.mark_pending_settlement(record.id)
    delivery = queue.deliver(task_ids=["pending"])
    assert not delivery.ready and delivery.mode == "blocked"
    assert "未结算" in delivery.message

    reopened = WorktreeStore(tmp_path)
    assert reopened.resolve(record.id).state == "pending_settlement"
    for operation in (
        lambda: reopened.reopen(record.id),
        lambda: reopened.finish(record.id, "must not finish"),
        lambda: reopened.apply(record.id),
        lambda: reopened.rm(record.id, force=True),
    ):
        with pytest.raises(WorktreeError):
            operation()
    reopened.prune()
    assert path.is_dir()
    with pytest.raises(MergeQueueError):
        queue.enqueue(contract, committed.head_commit, worktree_id=record.id)


async def test_interrupted_stop_restores_as_pending_not_auto_resume(tmp_path: Path) -> None:
    started = asyncio.Event()

    async def runner(_handle: BranchHandle, _prompt: str, _messages: list[dict[str, Any]]):
        started.set()
        await asyncio.Event().wait()
        return BranchTurnResult(status="completed")

    bindings = BranchRuntimeBindings(snapshot_dir=tmp_path / "branches", runner=runner)
    engine = BranchEngine.from_runtime(bindings=bindings)
    await engine.spawn(BranchSpec(name="w", description="d", prompt="p", wait=False))
    await asyncio.wait_for(started.wait(), 3)
    handle = engine.resolve("w")
    # Simulate a durable stop marker left by a process that died before cleanup.
    handle.snapshot.stopping = True
    handle.persist()
    restored = BranchEngine.from_runtime(bindings=bindings)
    try:
        assert restored.restore_state()
        saved = restored.resolve("w").snapshot
        assert saved.pending_settlement and not saved.stopping
        assert not saved.auto_resume
        restored.resume_after_restore()
        with pytest.raises(BranchControlError):
            restored.send("w", "must not resume")
    finally:
        await restored.aclose()
        await engine.aclose()


async def test_interrupted_approval_must_be_resubmitted_after_restore(tmp_path: Path) -> None:
    submitted = asyncio.Event()

    async def runner(handle: BranchHandle, _prompt: str, _messages: list[dict[str, Any]]):
        if handle.reviewer_of is None:
            return BranchTurnResult(status="completed", answer="candidate")
        engine.submit_run_review(
            handle.reviewer_of, reviewer=handle.snapshot.branch_id,
            run_id=handle.current_run_id, approve=True,
        )
        submitted.set()
        await asyncio.Event().wait()
        return BranchTurnResult(status="completed")

    bindings = BranchRuntimeBindings(snapshot_dir=tmp_path / "branches", runner=runner)
    engine = BranchEngine.from_runtime(bindings=bindings)
    await engine.spawn(BranchSpec(
        name="w", description="d", prompt="p", verify=True, acceptance="check", wait=False,
    ))
    await asyncio.wait_for(submitted.wait(), 3)
    verifier_id = engine.resolve("w").verifier_branch_id
    assert verifier_id
    assert engine.resolve(verifier_id).review_submitted
    restored = BranchEngine.from_runtime(bindings=bindings)
    try:
        assert restored.restore_state()
        verifier = restored.resolve(verifier_id)
        assert verifier.snapshot.state == "paused"
        assert not verifier.review_submitted
        assert verifier.last_review_approved is None
        assert "重新调用 branch_review" in (verifier.pending_resume_prompt or "")
        assert restored.resolve("w").snapshot.state == "awaiting_review"
    finally:
        await restored.aclose()
        await engine.aclose()
