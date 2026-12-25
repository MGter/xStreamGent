"""子 Agent 运行时句柄、IPC 与 Swarm 任务级 Worktree 测试（设计 0012 Phase 2 & 3）。"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from xsgent.agent.board import TaskBoard
from xsgent.agent.ipc import (
    SessionIpcServer,
    call_session_ipc,
    find_active_session_socket,
    ipc_supported,
    socket_path_for,
)
from xsgent.agent.runtime import (
    ERR_AGENT_NOT_RESUMABLE,
    ERR_HOST_NOT_RUNNING,
    AgentControlError,
    AgentSnapshot,
    SubagentRuntime,
    load_agent_snapshots,
    read_agent_logs_offline,
)
from xsgent.agent.subagent import SubagentManager
from xsgent.agent.swarm import SwarmRuntime
from xsgent.agent.tools import ToolRegistry
from xsgent.cli import main


async def test_runtime_wait_any_keep_alive_send_and_lru(tmp_path: Path) -> None:
    mgr = SubagentManager(max_active=2)
    runtime = SubagentRuntime(max_idle_agents=1, snapshot_dir=tmp_path / "agents")
    calls: list[str] = []

    async def make_runner(tag: str, delay: float):
        async def _run(prompt: str):
            calls.append(f"{tag}:{prompt}")
            await asyncio.sleep(delay)
            return (
                "completed",
                f"{tag} done: {prompt}",
                None,
                {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            )

        return _run

    s1 = AgentSnapshot(
        agent_id="sub-1", child_id="c1", parent_session_id="p1", keep_alive=True, description="fast"
    )
    s2 = AgentSnapshot(
        agent_id="sub-2", child_id="c2", parent_session_id="p1", keep_alive=True, description="slow"
    )
    h1 = runtime.register(
        s1, await make_runner("sub-1", 0.02), acquire_slot=mgr.try_acquire, release_slot=mgr.release
    )
    h2 = runtime.register(
        s2, await make_runner("sub-2", 0.12), acquire_slot=mgr.try_acquire, release_slot=mgr.release
    )

    runtime.start_turn(h1, "first")
    runtime.start_turn(h2, "first")
    assert mgr.active == 2

    # until="any" 先等到 sub-1
    res_any = await runtime.wait(["sub-1", "sub-2"], until="any", timeout_seconds=5)
    assert any(r["agent_id"] == "sub-1" for r in res_any["reached"])
    assert h1.snapshot.state == "idle"
    assert mgr.active == 1  # idle 不占执行槽位

    # wake=False 只写 inbox 不触发模型调用
    sent_quiet = runtime.send("sub-1", "note only", wake=False)
    assert sent_quiet["queued"] is True
    assert sent_quiet["woken"] is False
    assert sent_quiet["pending_inbox"] == 1
    assert len(calls) == 2

    # wait 等到 sub-2 完成，因 max_idle_agents=1 触发 LRU 回收较老的 sub-1
    await runtime.wait(["sub-2"], until="done", timeout_seconds=5)
    assert h2.snapshot.state == "idle"
    assert h1.snapshot.state == "closed"
    assert mgr.active == 0

    # 对 closed 句柄追问返回 AGENT_NOT_RESUMABLE
    with pytest.raises(AgentControlError) as exc_info:
        runtime.send("sub-1", "again", wake=True)
    assert exc_info.value.code == ERR_AGENT_NOT_RESUMABLE

    # wake=True 追问存活的 sub-2，应继续执行
    sent_wake = runtime.send("sub-2", "followup", wake=True)
    assert sent_wake["woken"] is True
    await runtime.wait(["sub-2"], until="done", timeout_seconds=5)
    assert any(c == "sub-2:followup" for c in calls)

    # 增量日志游标
    logs1 = runtime.logs("sub-2", since=0, tail=50)
    assert logs1["events"]
    logs2 = runtime.logs("sub-2", since=logs1["next_since"], tail=50)
    assert logs2["events"] == []

    # 离线快照读取
    snaps = load_agent_snapshots(sessions_dir=tmp_path.parent, session_id=tmp_path.name)
    assert any(r["child_id"] == "c2" for r in snaps)
    assert (tmp_path / "agents" / "c2.json").is_file()


def test_agent_offline_cli_and_host_not_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions_dir = tmp_path / "sessions"
    sess_dir = sessions_dir / "sess-1" / "agents"
    sess_dir.mkdir(parents=True)
    child_jsonl = sessions_dir / "child-1.jsonl"
    child_jsonl.write_text(
        json.dumps({"type": "message", "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )
    snap = AgentSnapshot(
        agent_id="parser-1",
        child_id="child-1",
        parent_session_id="sess-1",
        state="idle",
        worktree_id="wt-task-1",
        child_session_path=str(child_jsonl),
    )
    (sess_dir / "child-1.json").write_text(json.dumps(snap.to_dict()), encoding="utf-8")

    logs = read_agent_logs_offline("parser-1", sessions_dir=sessions_dir)
    assert logs["events"] and logs["next_since"] == 1

    # 无 socket 时在线命令返回 HOST_NOT_RUNNING
    runner = CliRunner()
    res = runner.invoke(main, ["agent", "send", "parser-1", "hi", "--cwd", str(tmp_path), "--json"])
    assert res.exit_code == 1
    payload = json.loads(res.output)
    assert payload["error"]["code"] == ERR_HOST_NOT_RUNNING


def test_ipc_supported_on_current_platform() -> None:
    """POSIX 走 Unix 域套接字、Windows 走命名管道，当前平台都应支持会话 IPC。"""
    assert ipc_supported()


async def test_session_ipc_roundtrip(tmp_path: Path) -> None:
    """活跃会话 IPC 在本机控制端点上收发请求，关闭后端点文件被清理。"""
    sock = socket_path_for(tmp_path, "sess-test")

    async def handler(op: str, args: dict):
        return {"ok": True, "data": {"op": op, "args": args}, "error": None, "next_action": None}

    server = SessionIpcServer(sock, handler)
    await server.start()
    try:
        assert sock.exists()
        assert find_active_session_socket(tmp_path) == sock
        resp = await call_session_ipc(sock, "agent.send", {"agent_id": "sub-1", "text": "go"})
        assert resp["ok"] is True
        assert resp["data"]["op"] == "agent.send"
        # 同一服务端要能连续处理多个外部连接（一连接一请求）
        second = await call_session_ipc(sock, "agent.wait", {"agent_ids": ["sub-1"]})
        assert second["ok"] is True
        assert second["data"]["args"] == {"agent_ids": ["sub-1"]}
    finally:
        await server.aclose()
    assert not sock.exists()


async def test_session_ipc_wraps_handler_errors(tmp_path: Path) -> None:
    """handler 抛普通异常时返回 INTERNAL_ERROR 信封，不让客户端只看到断连。"""
    sock = socket_path_for(tmp_path, "sess-err")

    async def handler(op: str, args: dict):
        raise RuntimeError("boom")

    server = SessionIpcServer(sock, handler)
    await server.start()
    try:
        resp = await call_session_ipc(sock, "agent.send", {})
        assert resp["ok"] is False
        assert resp["error"]["code"] == "INTERNAL_ERROR"
        assert "boom" in resp["error"]["message"]
    finally:
        await server.aclose()


async def test_session_ipc_without_host_reports_not_running(tmp_path: Path) -> None:
    """没有活跃会话时在线命令返回 HOST_NOT_RUNNING，而不是抛底层异常。"""
    sock = socket_path_for(tmp_path, "sess-test")
    with pytest.raises(AgentControlError) as caught:
        await call_session_ipc(sock, "agent.send", {"agent_id": "sub-1", "text": "go"})
    assert caught.value.code == ERR_HOST_NOT_RUNNING
    with pytest.raises(AgentControlError) as caught2:
        find_active_session_socket(tmp_path)
    assert caught2.value.code == ERR_HOST_NOT_RUNNING


async def test_swarm_task_scoped_worktrees_and_reuse(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@localhost"], cwd=tmp_path, check=True)
    (tmp_path / "f1.txt").write_text("base1\n", encoding="utf-8")
    (tmp_path / "f2.txt").write_text("base2\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)

    board = TaskBoard()
    t1 = await board.create("Task A", isolation="worktree", write_scopes=["f1.txt"])
    t2 = await board.create("Task B", isolation="worktree", write_scopes=["f2.txt"])

    class FakeAgent:
        def __init__(self, registry: ToolRegistry) -> None:
            self._registry = registry

        async def run(self, session, prompt: str) -> str:
            if "task-1" in prompt:
                (self._registry.root / "f1.txt").write_text("done1\n", encoding="utf-8")
                return "done 1"
            (self._registry.root / "f2.txt").write_text("done2\n", encoding="utf-8")
            return "done 2"

        async def aclose(self) -> None:
            pass

    class FakeSession:
        def __init__(self, sid: str) -> None:
            self.id = sid

    root_reg = ToolRegistry(tmp_path)

    async def factory(name, spec, reg, note):
        return FakeAgent(reg), FakeSession(f"s-{name}")

    runtime = SwarmRuntime(board=board, registry=root_reg, experts={}, factory=factory)  # type: ignore[arg-type]
    worker = await runtime.spawn("w1", None, "worktree")
    await asyncio.sleep(0.6)
    await runtime.close()

    # 同一 worker 执行两任务生成了两棵独立 worktree
    assert t1.worktree_id is not None
    assert t2.worktree_id is not None
    assert t1.worktree_id != t2.worktree_id

    # 退回重做应复用原 worktree_id
    reused = await runtime._acquire_task_worktree(worker, t1)
    assert reused.id == t1.worktree_id
    assert reused.state == "active"
