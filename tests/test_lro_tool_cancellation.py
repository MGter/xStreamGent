"""真实线程屏障：长工具取消前的写者结算、资源清理与 Git 提交边界。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import sys
import threading
from collections.abc import Awaitable
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.git_state import Repo
from xsgent.agent.toolchain import mutation, queue_tools
from xsgent.agent.toolchain.bisect import BisectLocator, BisectRequest
from xsgent.agent.toolchain.ddmin import FailureSignaturePredicate
from xsgent.agent.toolchain.diffprobe import DifferentialCase, DifferentialTester, VersionSpec
from xsgent.agent.toolchain.merge_queue import AcceptanceOutcome, AcceptanceRequest, MergeQueue
from xsgent.agent.toolchain.mutation import MutationRequest, MutationTester
from xsgent.agent.toolchain.queue_tools import (
    MergeQueueDeliverArgs,
    MergeQueueStatusArgs,
    register_queue_tools,
)
from xsgent.agent.toolchain.replay import build_signature
from xsgent.agent.toolchain.task_contract import TaskContract
from xsgent.agent.tools import ToolContext, ToolRegistry


class _Barrier:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def pause(self) -> None:
        self.entered.set()
        if not self.release.wait(timeout=10):
            raise RuntimeError("synthetic barrier timed out")


async def _cancel_at_barrier(
    coro: Awaitable[Any],
    barrier: _Barrier,
    *,
    cancel_event: threading.Event | None = None,
) -> None:
    task = asyncio.ensure_future(coro)
    try:
        assert await asyncio.to_thread(barrier.entered.wait, 5), "worker never reached barrier"
        task.cancel()
        if cancel_event is not None:
            assert await asyncio.to_thread(cancel_event.wait, 5)
        else:
            await asyncio.sleep(0)
        assert not task.done(), "cancelled before worker settled"
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done(), "repeated cancellation escaped the settlement boundary"
    finally:
        barrier.release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
    assert task.cancelled()


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def _init_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "synthetic")
    _git(repo, "config", "user.email", "synthetic@example.invalid")
    (repo / "value.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    return repo, _git(repo, "rev-parse", "HEAD")


def _next_commit(repo: Path) -> str:
    (repo / "value.py").write_text("value = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "change")
    return _git(repo, "rev-parse", "HEAD")


def _assert_empty(path: Path) -> None:
    assert not path.exists() or not list(path.iterdir())


@pytest.mark.parametrize("phase", ["prepare", "mutant-write"])
async def test_mutation_cancel_waits_for_writer_and_removes_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    (tmp_path / "calc.py").write_text("def gt(a):\n    return a > 1\n", encoding="utf-8")
    barrier = _Barrier()
    if phase == "prepare":
        copy = mutation.shutil.copytree

        def blocked_copy(*args: Any, **kwargs: Any):
            barrier.pause()
            return copy(*args, **kwargs)

        monkeypatch.setattr(mutation.shutil, "copytree", blocked_copy)
    else:
        write = Path.write_text

        def blocked_write(path: Path, *args: Any, **kwargs: Any):
            if path.name == "calc.py" and path != tmp_path / "calc.py":
                barrier.pause()
            return write(path, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", blocked_write)

    await _cancel_at_barrier(
        MutationTester(tmp_path).run(
            MutationRequest(target_file="calc.py", argv=[sys.executable, "-c", "pass"])
        ),
        barrier,
    )
    _assert_empty(tmp_path / ".xsgent" / "analysis")
    assert (tmp_path / "calc.py").read_text(encoding="utf-8") == "def gt(a):\n    return a > 1\n"


async def test_diffprobe_cancel_before_input_write_cleans_all_owned_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier = _Barrier()
    write = Path.write_text

    def blocked_write(path: Path, *args: Any, **kwargs: Any):
        if path.name == "input.txt":
            barrier.pause()
        return write(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", blocked_write)
    spec = VersionSpec(label="synthetic", argv=[sys.executable, "-c", "pass"])
    await _cancel_at_barrier(
        DifferentialTester(tmp_path).compare(
            spec, spec, [DifferentialCase(name="case", input="synthetic")]
        ),
        barrier,
    )
    _assert_empty(tmp_path / ".xsgent" / "localize" / "diff")


async def test_ddmin_cancel_before_input_write_cleans_owned_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier = _Barrier()
    write = Path.write_text

    def blocked_write(path: Path, *args: Any, **kwargs: Any):
        if path.name.startswith("dd-"):
            barrier.pause()
        return write(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", blocked_write)
    predicate = FailureSignaturePredicate(
        [sys.executable, "-c", "pass", "{input}"],
        build_signature("synthetic", exit_code=1, output="ERROR: synthetic"),
        root=tmp_path,
    )
    await _cancel_at_barrier(predicate(["synthetic"]), barrier)
    _assert_empty(tmp_path / ".xsgent" / "localize" / "inputs")


@pytest.mark.parametrize("phase", ["prepare", "checkout"])
async def test_bisect_cancel_waits_for_git_then_removes_registered_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    repo, good = _init_repo(tmp_path)
    bad = _next_commit(repo)
    barrier = _Barrier()
    run = Repo.run

    def blocked_run(self: Repo, *args: str, **kwargs: Any):
        if (phase == "prepare" and args[:2] == ("worktree", "add")) or (
            phase == "checkout" and args[:2] == ("checkout", "--detach")
        ):
            barrier.pause()
        return run(self, *args, **kwargs)

    monkeypatch.setattr(Repo, "run", blocked_run)
    await _cancel_at_barrier(
        BisectLocator(repo).locate(
            BisectRequest(good=good, bad=bad, argv=[sys.executable, "-c", "pass"])
        ),
        barrier,
    )
    _assert_empty(repo / ".xsgent" / "localize" / "worktrees")
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert _git(repo, "rev-parse", "HEAD") == bad


class _PassRunner:
    async def run(self, request: AcceptanceRequest) -> AcceptanceOutcome:
        return AcceptanceOutcome(
            passed=True,
            item_results={item: True for item in request.acceptance_items},
            summary="synthetic pass",
        )


@pytest.mark.parametrize("phase", ["intent-written", "git-committed"])
async def test_queue_cancel_uses_journal_to_settle_real_merge_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    repo, base = _init_repo(tmp_path)
    branch = _git(repo, "branch", "--show-current")
    _git(repo, "checkout", "-qb", "synthetic-candidate")
    candidate = _next_commit(repo)
    _git(repo, "checkout", "-q", branch)
    queue = MergeQueue(repo)
    queue.enqueue(
        TaskContract(
            task_id="synthetic",
            goal="synthetic delivery",
            base_commit=base,
            contract="synthetic",
            write_scope=["value.py"],
            acceptance=["C1"],
        ),
        candidate,
    )
    assert (await queue.process(_PassRunner())).passed is True
    combo = queue.state.candidates["synthetic"].verified_combo_commit
    barrier = _Barrier()
    cancel_event = threading.Event()
    monkeypatch.setattr(queue_tools, "Event", lambda: cancel_event)
    if phase == "intent-written":
        save = MergeQueue._save

        def blocked_save(self: MergeQueue):
            save(self)
            if self.state.pending_delivery is not None:
                barrier.pause()

        monkeypatch.setattr(MergeQueue, "_save", blocked_save)
    else:
        run = Repo.run

        def blocked_run(self: Repo, *args: str, **kwargs: Any):
            result = run(self, *args, **kwargs)
            if args[:2] == ("merge", "--ff-only"):
                barrier.pause()
            return result

        monkeypatch.setattr(Repo, "run", blocked_run)

    registry = ToolRegistry(root=repo)
    register_queue_tools(registry)
    deliver = registry.get("merge_queue_deliver")
    status = registry.get("merge_queue_status")
    assert deliver is not None and status is not None
    context = ToolContext(root=repo)
    await _cancel_at_barrier(
        deliver.handler(MergeQueueDeliverArgs(merge_permission=True), context),
        barrier,
        cancel_event=cancel_event,
    )
    snapshot = json.loads(await status.handler(MergeQueueStatusArgs(), context))
    receipt = snapshot["deliveries"][-1]
    assert snapshot["pending_delivery"] is None
    assert receipt["cancel_requested"] is True
    if phase == "intent-written":
        assert _git(repo, "rev-parse", "HEAD") == base
        assert snapshot["candidates"]["synthetic"]["state"] == "passed"
        assert receipt["settlement"] == "cancelled_before_commit"
        assert receipt["merged"] is False
    else:
        assert _git(repo, "rev-parse", "HEAD") == combo
        assert snapshot["candidates"]["synthetic"]["state"] == "delivered"
        assert receipt["settlement"] == "committed"
        assert receipt["merged"] is True
    assert _git(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize("phase", ["checkpoint-written", "patch-applied"])
async def test_worktree_apply_double_cancel_settles_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    from xsgent.agent.worktrees import WorktreeApplyArgs, WorktreeStore, register_worktree_tools

    repo, _ = _init_repo(tmp_path)
    store = WorktreeStore(repo)
    record = store.create("synthetic", task_id="task")
    (Path(record.path) / "value.py").write_text("value = 2\n", encoding="utf-8")
    store.finish(record.id, "synthetic change")
    barrier = _Barrier()
    # Read the actual event forwarded to the synchronous worker, so the
    # barrier release cannot race the worker's cancel flag.
    observed_cancel = threading.Event()
    apply = WorktreeStore.apply

    def observed_apply(self: WorktreeStore, ref: str, **kwargs: Any):
        event = kwargs["_cancel_event"]
        observed_set = event.set

        # Instrument the original event rather than introducing a second flag.
        def set_flag() -> None:
            observed_set()
            observed_cancel.set()

        event.set = set_flag
        return apply(self, ref, **kwargs)

    monkeypatch.setattr(WorktreeStore, "apply", observed_apply)
    if phase == "checkpoint-written":
        save = WorktreeStore._save

        def blocked_save(self: WorktreeStore, record: Any) -> None:
            save(self, record)
            if record.state == "merging" and record.applied_checkpoint is not None:
                barrier.pause()

        monkeypatch.setattr(WorktreeStore, "_save", blocked_save)
    else:
        run = Repo.run

        def blocked_run(self: Repo, *args: str, **kwargs: Any):
            result = run(self, *args, **kwargs)
            if args[:2] == ("apply", "--whitespace=nowarn"):
                barrier.pause()
            return result

        monkeypatch.setattr(Repo, "run", blocked_run)
    registry = ToolRegistry(root=repo)
    register_worktree_tools(registry)
    tool = registry.get("worktree_apply")
    assert tool is not None
    await _cancel_at_barrier(
        tool.handler(
            WorktreeApplyArgs(worktree_id=record.id, cleanup=True), ToolContext(root=repo)
        ),
        barrier,
        cancel_event=observed_cancel,
    )
    settled = store.resolve(record.id)
    assert Path(record.path).exists(), "cancelled apply must retain reviewable worktree"
    if phase == "checkpoint-written":
        assert (repo / "value.py").read_text(encoding="utf-8") == "value = 1\n"
        assert settled.state == "committed"
    else:
        assert (repo / "value.py").read_text(encoding="utf-8") == "value = 2\n"
        assert settled.state == "merged"
    assert settled.applied_checkpoint is not None


async def test_worktree_rm_double_cancel_waits_for_discard_settlement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.agent.worktrees import WorktreeRmArgs, WorktreeStore, register_worktree_tools

    repo, _ = _init_repo(tmp_path)
    store = WorktreeStore(repo)
    record = store.create("synthetic", task_id="task")
    barrier = _Barrier()
    remove = WorktreeStore._remove_git_objects

    def blocked_remove(self: WorktreeStore, record: Any, **kwargs: Any):
        remove(self, record, **kwargs)
        barrier.pause()

    monkeypatch.setattr(WorktreeStore, "_remove_git_objects", blocked_remove)
    registry = ToolRegistry(root=repo)
    register_worktree_tools(registry)
    tool = registry.get("worktree_rm")
    assert tool is not None
    await _cancel_at_barrier(
        tool.handler(WorktreeRmArgs(worktree_id=record.id), ToolContext(root=repo)),
        barrier,
    )
    assert store.resolve(record.id).state == "discarded"
    assert not Path(record.path).exists()
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.parametrize("phase", ["build-complete", "cleanup-complete"])
async def test_queue_process_double_cancel_releases_private_combo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    repo, base = _init_repo(tmp_path)
    branch = _git(repo, "branch", "--show-current")
    _git(repo, "checkout", "-qb", "synthetic-candidate")
    candidate = _next_commit(repo)
    _git(repo, "checkout", "-q", branch)
    queue = MergeQueue(repo)
    queue.enqueue(
        TaskContract(
            task_id="synthetic",
            goal="synthetic delivery",
            base_commit=base,
            contract="synthetic",
            write_scope=["value.py"],
            acceptance=["C1"],
        ),
        candidate,
    )
    barrier = _Barrier()
    if phase == "build-complete":
        build = MergeQueue._build_combo

        def blocked_build(self: MergeQueue, *args: Any, **kwargs: Any):
            result = build(self, *args, **kwargs)
            assert result.path is not None and result.path.exists()
            barrier.pause()
            return result

        monkeypatch.setattr(MergeQueue, "_build_combo", blocked_build)
    else:
        cleanup = MergeQueue._cleanup_worktree

        def blocked_cleanup(self: MergeQueue, repo: Repo, path: Path) -> None:
            cleanup(self, repo, path)
            barrier.pause()

        monkeypatch.setattr(MergeQueue, "_cleanup_worktree", blocked_cleanup)
    await _cancel_at_barrier(queue.process(_PassRunner()), barrier)
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
    assert _git(repo, "rev-parse", "HEAD") == base
    loaded = MergeQueue(repo)
    assert loaded.state.candidates["synthetic"].state == "queued"
    assert not loaded.state.rounds
