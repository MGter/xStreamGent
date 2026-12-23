"""/swarm：任务板领取语义与常驻 worker 运行时。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.board import BoardError, TaskBoard
from xsgent.agent.experts import ExpertSpec
from xsgent.agent.permissions import SandboxMode
from xsgent.agent.sandbox_linux import SandboxExecutionPolicy
from xsgent.agent.session import Session
from xsgent.agent.swarm import SwarmRuntime, parse_swarm_args
from xsgent.agent.tools import ToolError, ToolRegistry, build_default_registry


async def test_claim_is_atomic_and_respects_dependencies(tmp_path: Path) -> None:
    board = TaskBoard(tmp_path / "board.jsonl")
    first = await board.create("parse")
    second = await board.create("tests", blocked_by=[first.id])
    assert [t.id for t in board.ready()] == [first.id]
    with pytest.raises(BoardError, match="TASK_BLOCKED"):
        await board.claim(second.id, "a")

    results = await asyncio.gather(
        board.claim(first.id, "a"), board.claim(first.id, "b"), return_exceptions=True
    )
    assert sum(not isinstance(r, Exception) for r in results) == 1
    owner = board.tasks[first.id].owner
    assert owner in ("a", "b")

    with pytest.raises(BoardError, match="TASK_NOT_OWNER"):
        await board.complete(first.id, "zzz", "x", attempt=1, review=False)
    with pytest.raises(BoardError, match="TASK_STALE_ATTEMPT"):
        await board.complete(first.id, owner or "", "x", attempt=99, review=False)
    await board.complete(first.id, owner or "", "done", attempt=1, review=True)
    assert board.tasks[first.id].status == "in_review"
    await board.review(first.id, "v", approve=False, feedback="缺测试")
    assert board.tasks[first.id].status == "pending" and "缺测试" in board.tasks[first.id].feedback
    again = await board.claim(first.id, "b")
    assert again.attempt == 2
    await board.complete(first.id, "b", "ok", attempt=2, review=False)
    assert [t.id for t in board.ready()] == [second.id]
    events = [json.loads(line) for line in (tmp_path / "board.jsonl").read_text().splitlines()]
    assert events[0]["action"] == "create" and events[-1]["action"] == "complete"


async def test_stale_revision_and_mentions() -> None:
    board = TaskBoard()
    task = await board.create("x")
    with pytest.raises(BoardError, match="TASK_STALE_REVISION"):
        await board.claim(task.id, "a", expected_revision=task.revision + 5)
    await board.post("coordinator", "@a 请先看 parser，@all 注意接口")
    assert [p.seq for p in board.posts_since(0, mention="a")] == [1]
    assert [p.seq for p in board.posts_since(0, mention="b")] == [1]  # @all
    assert board.posts_since(1, mention="a") == []


def test_parse_swarm_args() -> None:
    assert parse_swarm_args("-n 5 重构 parser") == ("重构 parser", 5)
    assert parse_swarm_args("修 bug") == ("修 bug", 3)
    assert parse_swarm_args("-n 99 x")[1] == 8


class FakeWorkerAgent:
    """按提示里的任务 id 调用 worker 工具，模拟模型行为。"""

    def __init__(self, name: str, registry: ToolRegistry, log: list[str]) -> None:
        self.name = name
        self.registry = registry
        self.log = log
        self.calls = 0

    async def run(self, session: Session, prompt: str) -> str:
        self.calls += 1
        match = re.search(r"(task-\d+)", prompt)
        assert match is not None
        task_id = match.group(1)
        self.log.append(f"{self.name}:{task_id}")
        await asyncio.sleep(0.01)
        if "请验收" in prompt:
            await self.registry.execute(
                "task_review", json.dumps({"task_id": task_id, "approve": True})
            )
            return "验收通过"
        if self.name == "flaky" and self.calls == 1:
            raise RuntimeError("模型超时")
        await self.registry.execute(
            "task_complete", json.dumps({"task_id": task_id, "result": f"{self.name} 完成"})
        )
        return "完成"

    async def aclose(self) -> None:
        return None


async def test_swarm_read_only_blocks_worktree_writes(tmp_path: Path) -> None:
    async def unused(*args: Any) -> tuple[Any, Session]:
        raise AssertionError("只读检查应在创建成员之前完成")

    registry = build_default_registry(tmp_path)
    runtime = SwarmRuntime(board=TaskBoard(), registry=registry, experts={}, factory=unused)
    tools = registry.fork(extra=runtime.coordinator_tools())
    policy = SandboxExecutionPolicy(mode=SandboxMode.READ_ONLY, workspace_root=tmp_path)
    with pytest.raises(ToolError, match="只读模式不能创建"):
        await tools.execute("swarm_spawn", '{"name":"a","isolation":"worktree"}', policy=policy)
    with pytest.raises(ToolError, match="只读模式不能合并"):
        await tools.execute("swarm_merge", '{"worker":"a","check_only":false}', policy=policy)
    await runtime.close()


async def test_workers_claim_tasks_in_turn_sleep_and_verify(tmp_path: Path) -> None:
    log: list[str] = []
    agents: dict[str, FakeWorkerAgent] = {}

    async def factory(
        name: str, spec: ExpertSpec | None, registry: ToolRegistry, note: str
    ) -> tuple[Any, Session]:
        agent = FakeWorkerAgent(name, registry, log)
        agents[name] = agent
        return agent, Session(id=f"s-{name}", created_at="now", cwd=str(tmp_path))

    experts = {
        "verifier": ExpertSpec(name="verifier", title="验收员", description="v"),
    }
    board = TaskBoard()
    runtime = SwarmRuntime(
        board=board,
        registry=build_default_registry(tmp_path),
        experts=experts,
        factory=factory,
        max_workers=4,
    )
    tools = {tool.name: tool for tool in runtime.coordinator_tools()}
    registry = build_default_registry(tmp_path).fork(extra=list(tools.values()))

    for subject in ("a", "b", "c", "d"):
        await registry.execute("task_create", json.dumps({"subject": subject}))
    await registry.execute(
        "task_create", json.dumps({"subject": "e", "blocked_by": ["task-1", "task-2"]})
    )
    await registry.execute("swarm_spawn", json.dumps({"name": "w1"}))
    await registry.execute("swarm_spawn", json.dumps({"name": "flaky"}))
    await registry.execute("swarm_spawn", json.dumps({"name": "check", "role": "verifier"}))

    for _ in range(50):
        if board.all_done():
            break
        await registry.execute("swarm_wait", json.dumps({"timeout_seconds": 1}))
    assert board.all_done(), board.render()
    assert all(task.status == "completed" for task in board.tasks.values())
    # 失败的任务被宿主释放后重新领取（attempt 2）
    assert any(task.attempt == 2 for task in board.tasks.values())
    # 每个 worker 不止做了一个任务（领取模式，而不是一次性）
    assert agents["w1"].calls + agents["flaky"].calls >= 5
    # 完成后 worker 休眠，不再调用模型
    await asyncio.sleep(0.1)
    calls = {name: agent.calls for name, agent in agents.items()}
    await asyncio.sleep(0.1)
    assert calls == {name: agent.calls for name, agent in agents.items()}
    assert all(w.state == "asleep" for w in runtime.workers.values())
    assert "check" in runtime.status()
    await runtime.close()
    assert all(w.state == "stopped" for w in runtime.workers.values())


async def test_spawn_validation(tmp_path: Path) -> None:
    async def factory(*args: Any) -> tuple[Any, Session]:
        raise AssertionError("不应该创建")

    runtime = SwarmRuntime(
        board=TaskBoard(),
        registry=build_default_registry(tmp_path),
        experts={},
        factory=factory,
        max_workers=1,
    )
    from xsgent.agent.tools import ToolError

    with pytest.raises(ToolError, match="不合法"):
        await runtime.spawn("Bad Name", None, None)
    with pytest.raises(ToolError, match="没有专家"):
        await runtime.spawn("ok", "nobody", None)


async def test_task_get_summary_only_truncates_long_fields() -> None:
    board = TaskBoard()
    task = await board.create("long-task", description="d" * 600)
    claimed = await board.claim(task.id, "w1")
    await board.complete(task.id, "w1", "r" * 900, attempt=claimed.attempt, review=False)
    full = board.detail(task.id)
    summary = board.detail(task.id, summary_only=True)
    assert len(full) > len(summary)
    assert "summary_only=false" in summary
