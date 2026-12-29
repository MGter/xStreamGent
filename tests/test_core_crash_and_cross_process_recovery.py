"""Production branch/worktree/queue writer ownership, including an abrupt process death."""
from __future__ import annotations

import asyncio
import multiprocessing
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest
from _runtime_factories import make_agent

from xsgent.agent.approval import ApprovalService
from xsgent.agent.branch import BranchSpec
from xsgent.agent.session import SessionStore
from xsgent.agent.toolchain.merge_queue import AcceptanceOutcome, AcceptanceRequest, MergeQueue
from xsgent.agent.toolchain.task_contract import TaskContract
from xsgent.agent.tools import build_default_registry
from xsgent.agent.worktrees import WorktreeError, WorktreeStore
from xsgent.llm import LLM, AssistantTurn, StreamEvent, TurnComplete


def _git(root: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=root, text=True).strip()


def _repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "test")
    _git(repo, "config", "user.email", "test@example.test")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _writer_process(root: str, wt_id: str, started: Any, park: Any) -> None:
    store = WorktreeStore(Path(root))
    rec, _ = store.acquire_writer_run(
        wt_id, session_id="process-session", branch_id="worker", run_id="crash-run",
    )
    (Path(rec.path) / "a.txt").write_text("orphaned change\n", encoding="utf-8")
    started.set()
    park.wait(30)


def test_actual_worktree_process_crash_never_allows_cleanup_or_reentry(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    store = WorktreeStore(repo)
    record = store.create("crash")
    second = store.create("independent")
    ctx = multiprocessing.get_context("spawn")
    started, park = ctx.Event(), ctx.Event()
    writer = ctx.Process(target=_writer_process, args=(str(repo), record.id, started, park))
    writer.start()
    try:
        assert started.wait(15), "writer failed to acquire durable ownership"
        another = WorktreeStore(repo)
        assert another.status(record.id)["writer_phase"] == "running"
        with pytest.raises(WorktreeError):
            another.acquire_writer_run(
                record.id, session_id="other", branch_id="other", run_id="other",
            )
        # A different checkout can run in parallel even though both share Git common-dir.
        _, lease = another.acquire_writer_run(
            second.id, session_id="parallel", branch_id="parallel", run_id="parallel",
        )
        another.settle_writer_run(second.id, lease.fencing_generation)
    finally:
        writer.terminate()
        writer.join(15)
        if writer.is_alive():
            writer.kill()
            writer.join(15)
    assert not writer.is_alive()
    restored = WorktreeStore(repo)
    assert record.id in restored.pending_settlement_ids()
    for action in (
        lambda: restored.reopen(record.id),
        lambda: restored.finish(record.id, "cannot finish"),
        lambda: restored.apply(record.id),
        lambda: restored.rm(record.id, force=True),
    ):
        with pytest.raises(WorktreeError):
            action()
    diagnosis = restored.writer_recovery(record.id)
    assert not diagnosis["recoverable"] and "writer_may_have_launched" in diagnosis["reasons"]
    with pytest.raises(WorktreeError):
        restored.writer_recovery(
            record.id, expected_generation=diagnosis["writer_generation"],
            expected_head=diagnosis["head"],
            expected_workspace_digest=diagnosis["workspace_digest"],
        )
    restored.prune()
    assert (Path(record.path) / "a.txt").read_text(encoding="utf-8") == "orphaned change\n"


async def test_actual_branch_turn_has_durable_lease_before_model_execution(tmp_path: Path) -> None:
    repo, _ = _repo(tmp_path)
    store = SessionStore(tmp_path / "sessions")
    session = store.create(repo)
    wt_store = WorktreeStore(repo)
    rec = wt_store.create("runtime")
    running, release = asyncio.Event(), asyncio.Event()

    class FakeModel:
        model_name = "test"

        async def stream_turn(
            self, messages: list[dict[str, Any]], tools: list[Any] | None = None,
        ) -> AsyncIterator[StreamEvent]:
            del messages, tools
            lease = wt_store.writer_lease(rec.id)
            assert lease is not None and lease.phase == "running"
            (Path(rec.path) / "a.txt").write_text("worker edit\n", encoding="utf-8")
            running.set()
            await release.wait()
            yield TurnComplete(AssistantTurn(content="done"))

    agent = make_agent(
        llm=cast(LLM, FakeModel()), registry=build_default_registry(repo),
        approval_service=ApprovalService(session),
    )
    engine = agent._ensure_branch_engine(session)
    try:
        await engine.spawn(BranchSpec(
            name="worker", description="edit", prompt="edit a", isolation="worktree",
            worktree_id=rec.id, wait=False,
        ))
        await asyncio.wait_for(running.wait(), 5)
        with pytest.raises(WorktreeError):
            wt_store.finish(rec.id, "foreign finish")
        release.set()
        await engine.wait(["worker"], until="done", timeout_seconds=5)
        assert engine.resolve("worker").snapshot.state == "completed"
        assert wt_store.resolve(rec.id).state == "committed"
        lease = wt_store.writer_lease(rec.id)
        assert lease is not None and lease.phase == "settled"
        _, new = wt_store.acquire_writer_run(
            rec.id, session_id=session.id, branch_id="next", run_id="next",
        )
        assert new.fencing_generation == lease.fencing_generation + 1
        with pytest.raises(WorktreeError):
            wt_store.settle_writer_run(rec.id, lease.fencing_generation)
        with pytest.raises(WorktreeError):
            wt_store.mark_pending_settlement(rec.id, writer_generation=lease.fencing_generation)
        wt_store.settle_writer_run(rec.id, new.fencing_generation)
    finally:
        release.set()
        await agent.aclose()


async def test_queue_checks_saved_candidate_writer_generation_and_clean_checkout(
    tmp_path: Path,
) -> None:
    repo, base = _repo(tmp_path)
    store = WorktreeStore(repo)
    record = store.create("candidate")
    _, lease = store.acquire_writer_run(
        record.id, session_id="s", branch_id="b", run_id="first",
    )
    (Path(record.path) / "a.txt").write_text("candidate\n", encoding="utf-8")
    committed = store.settle_writer_run(record.id, lease.fencing_generation, message="candidate")
    assert committed.head_commit
    contract = TaskContract(
        task_id="candidate", base_commit=base, goal="change a", write_scope=["a.txt"],
        acceptance=["check"], contract="v1",
    )
    queue = MergeQueue(repo)
    submitted = queue.enqueue(contract, committed.head_commit, worktree_id=record.id)
    assert submitted.writer_generation == lease.fencing_generation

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

    assert (await queue.process(Accept())).passed
    (Path(record.path) / "outside.txt").write_text("dirty untracked\n", encoding="utf-8")
    assert not queue.deliver(task_ids=["candidate"], merge_permission=True).ready
    (Path(record.path) / "outside.txt").unlink()
    _, reused = store.acquire_writer_run(
        record.id, session_id="s", branch_id="b", run_id="second",
    )
    assert not queue.deliver(task_ids=["candidate"], merge_permission=True).ready
    store.settle_writer_run(record.id, reused.fencing_generation, message="no new changes")
    # Same Git commit, different writer generation -> old round must not pass.
    assert not queue.deliver(task_ids=["candidate"], merge_permission=True).ready
    assert _git(repo, "rev-parse", "HEAD") == base


async def test_acceptance_mutation_and_changed_contract_do_not_reuse_old_evidence(
    tmp_path: Path,
) -> None:
    repo, base = _repo(tmp_path)
    store = WorktreeStore(repo)
    record = store.create("candidate")
    (Path(record.path) / "a.txt").write_text("candidate\n", encoding="utf-8")
    committed = store.finish(record.id, "candidate")
    assert committed.head_commit
    contract = TaskContract(
        task_id="candidate", base_commit=base, goal="change a", write_scope=["a.txt"],
        acceptance=["check"], contract="v1",
    )
    queue = MergeQueue(repo)
    queue.enqueue(contract, committed.head_commit, worktree_id=record.id)

    class Accept:
        def __init__(self, mutate: bool = False) -> None:
            self.mutate = mutate

        async def run(self, request: AcceptanceRequest) -> AcceptanceOutcome:
            if self.mutate:
                (request.combo_root / "a.txt").write_text("not the candidate\n", encoding="utf-8")
            return AcceptanceOutcome(
                passed=True, summary="fixture passed",
                item_results={item: True for item in request.acceptance_items},
                checks=[{"name": "pytest", "source": "pytest", "kind": "test",
                         "execution": "completed", "coverage": "complete",
                         "issue_count": 0, "exit_code": 0}],
                verdict="clean", execution="completed", coverage="complete",
            )

    assert not (await queue.process(Accept(mutate=True))).passed
    queue.enqueue(contract, committed.head_commit, worktree_id=record.id)
    assert (await queue.process(Accept())).passed
    assert queue.deliver(task_ids=["candidate"]).ready
    # An external edit to the queue contract is not equivalent to running
    # the original acceptance checks against this same immutable Git commit.
    queue.state.candidates["candidate"].contract.acceptance = ["different check"]
    queue._save()
    assert not queue.deliver(task_ids=["candidate"], merge_permission=True).ready
    assert _git(repo, "rev-parse", "HEAD") == base


async def test_cancel_during_real_branch_writer_acquisition_quarantines_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    repo, _ = _repo(tmp_path)
    session = SessionStore(tmp_path / "sessions").create(repo)
    wt_store = WorktreeStore(repo)
    rec = wt_store.create("cancel")
    started, released = threading.Event(), threading.Event()
    actual_acquire = WorktreeStore.acquire_writer_run
    model_called = False

    def slow_return(self: WorktreeStore, *args: Any, **kwargs: Any):
        acquired = actual_acquire(self, *args, **kwargs)
        started.set()
        assert released.wait(10)
        return acquired

    class FakeModel:
        model_name = "test"

        async def stream_turn(
            self, messages: list[dict[str, Any]], tools: list[Any] | None = None,
        ) -> AsyncIterator[StreamEvent]:
            nonlocal model_called
            model_called = True
            yield TurnComplete(AssistantTurn(content="unexpected"))

    monkeypatch.setattr(WorktreeStore, "acquire_writer_run", slow_return)
    agent = make_agent(
        llm=cast(LLM, FakeModel()), registry=build_default_registry(repo),
        approval_service=ApprovalService(session),
    )
    engine = agent._ensure_branch_engine(session)
    try:
        await engine.spawn(BranchSpec(
            name="worker", description="edit", prompt="edit a", isolation="worktree",
            worktree_id=rec.id, wait=False,
        ))
        assert await asyncio.to_thread(started.wait, 5)
        stop_task = asyncio.create_task(engine.stop("worker", pause=True))
        # Wait for cancellation to be delivered while the acquisition result is
        # still parked in the worker thread, not just sleep for a guessed duration.
        async with asyncio.timeout(5):
            while not engine.resolve("worker").snapshot.pending_settlement:
                await asyncio.sleep(0.001)
        released.set()
        await stop_task
        assert not model_called
        lease = wt_store.writer_lease(rec.id)
        assert lease is not None and lease.phase == "pending_settlement"
        assert wt_store.resolve(rec.id).state == "pending_settlement"
        with pytest.raises(WorktreeError):
            wt_store.rm(rec.id, force=True)
    finally:
        released.set()
        await agent.aclose()



def _die_before_launch(root: str, wt_id: str) -> None:
    import os

    class CrashBeforeRun(WorktreeStore):
        def _reopen_locked(self, *args: Any, **kwargs: Any):
            # acquire_writer_run has durably written prepared; it cannot have
            # returned the running lease to the Agent yet.
            os._exit(17)

    CrashBeforeRun(Path(root)).acquire_writer_run(
        wt_id, session_id="crash-before-launch", branch_id="b", run_id="prelaunch",
    )


def test_cli_recovery_only_accepts_proven_prelaunch_dead_writer(tmp_path: Path) -> None:
    import json

    from click.testing import CliRunner

    from xsgent.cli import main

    if WorktreeStore._local_writer_host_identity() is None:
        pytest.skip("same Linux boot and PID namespace proof not available")
    repo, _ = _repo(tmp_path)
    store = WorktreeStore(repo)
    record = store.create("prepared")
    proc = multiprocessing.get_context("spawn").Process(
        target=_die_before_launch, args=(str(repo), record.id),
    )
    proc.start()
    try:
        proc.join(15)
        assert proc.exitcode == 17
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join(5)
    cmd = ["worktree", "recovery", record.id, "--cwd", str(repo), "--json"]
    runner = CliRunner()
    diagnosis = runner.invoke(main, cmd)
    assert diagnosis.exit_code == 0, diagnosis.output
    data = json.loads(diagnosis.output)["data"]
    assert data["writer_phase"] == "prepared" and data["recoverable"] is True
    lease = store.writer_lease(record.id)
    assert lease is not None and lease.phase == "prepared"  # diagnostic is read-only

    fields = [
        "--expected-generation", str(data["writer_generation"]),
        "--expected-head", data["head"],
        "--expected-workspace-digest", data["workspace_digest"],
    ]
    # A change after diagnosis prevents recovery and no lease is cleared.
    extra = Path(record.path) / "outside.txt"
    extra.write_text("untracked\n", encoding="utf-8")
    changed = runner.invoke(main, [*cmd, *fields])
    assert changed.exit_code != 0
    lease = store.writer_lease(record.id)
    assert lease is not None and lease.phase == "prepared"
    extra.unlink()
    # Refresh expected facts after the modification.
    data = json.loads(runner.invoke(main, cmd).output)["data"]
    fields[-1] = data["workspace_digest"]
    recovered = runner.invoke(main, [*cmd, *fields])
    assert recovered.exit_code == 0, recovered.output
    result = json.loads(recovered.output)["data"]
    assert result["reconciled"] is True
    lease = store.writer_lease(record.id)
    assert lease is not None and lease.phase == "settled"
    assert lease.fencing_generation == data["writer_generation"] + 1
    assert store.resolve(record.id).state == "active"
    assert Path(record.path, "a.txt").read_text(encoding="utf-8") == "base\n"
