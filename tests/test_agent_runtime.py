"""统一分支运行时句柄、IPC（branch.* 与 agent.* 兼容别名）与离线快照测试。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest
from _runtime_factories import make_branch_engine
from click.testing import CliRunner

from xsgent.agent.branch import (
    BRANCH_NOT_RESUMABLE,
    HOST_NOT_RUNNING,
    BranchControlError,
    BranchEngine,
    BranchSnapshot,
    BranchSpec,
    BranchTurnResult,
    load_branch_snapshots,
    read_branch_logs_offline,
)
from xsgent.agent.ipc import (
    SessionIpcServer,
    _read_pipe_meta,
    call_session_ipc,
    find_active_session_socket,
    ipc_supported,
    ipc_transport,
    socket_path_for,
)
from xsgent.agent.worktrees import WorktreeStore
from xsgent.cli import main


async def test_branch_wait_any_keep_alive_send_and_lru(tmp_path: Path) -> None:
    calls: list[str] = []

    async def runner(
        handle: Any, prompt: str, seed_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        del seed_messages
        tag = handle.snapshot.branch_id
        calls.append(f"{tag}:{prompt}")
        delay = 0.02 if tag == "sub-1" else 0.12
        await asyncio.sleep(delay)
        return BranchTurnResult(
            status="completed",
            answer=f"{tag} done: {prompt}",
            usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        )

    engine = make_branch_engine(
        parent_session_id="p1",
        snapshot_dir=tmp_path / "p1" / "branches",
        runner=runner,
        max_active_branches=2,
        max_idle_branches=1,
    )
    try:
        await engine.spawn(
            BranchSpec(
                name="sub-1", description="fast", prompt="first", keep_alive=True, wait=False
            )
        )
        await engine.spawn(
            BranchSpec(
                name="sub-2", description="slow", prompt="first", keep_alive=True, wait=False
            )
        )
        assert engine.active_count == 2

        # until="any" 先等到 sub-1
        res_any = await engine.wait(["sub-1", "sub-2"], until="any", timeout_seconds=5)
        assert any(r["branch_id"] == "sub-1" for r in res_any["reached"])
        h1 = engine.resolve("sub-1")
        assert h1.snapshot.state == "idle"
        assert engine.active_count == 1  # idle 不占执行槽位

        # wake=False 只写 inbox 不触发模型调用
        sent_quiet = engine.send("sub-1", "note only", wake=False)
        assert sent_quiet["queued"] is True
        assert sent_quiet["woken"] is False
        assert sent_quiet["pending_inbox"] == 1
        assert len(calls) == 2

        # wait 等到 sub-2 完成，因 max_idle_branches=1 触发 LRU 回收较老的 sub-1
        await engine.wait(["sub-2"], until="done", timeout_seconds=5)
        h2 = engine.resolve("sub-2")
        assert h2.snapshot.state == "idle"
        assert h1.snapshot.state == "closed"
        assert engine.active_count == 0

        # 对 closed 句柄追问返回 BRANCH_NOT_RESUMABLE
        with pytest.raises(BranchControlError) as exc_info:
            engine.send("sub-1", "again", wake=True)
        assert exc_info.value.code == BRANCH_NOT_RESUMABLE

        # wake=True 追问存活的 sub-2，应继续执行
        sent_wake = engine.send("sub-2", "followup", wake=True)
        assert sent_wake["woken"] is True
        await engine.wait(["sub-2"], until="done", timeout_seconds=5)
        assert any("sub-2:" in c and "followup" in c for c in calls)

        # 增量日志游标
        logs1 = engine.logs("sub-2", since=0, tail=50)
        assert logs1["events"]
        logs2 = engine.logs("sub-2", since=logs1["next_since"], tail=50)
        assert logs2["events"] == []

        # 离线快照读取
        snaps = load_branch_snapshots(sessions_dir=tmp_path, session_id="p1")
        assert any(r["branch_id"] == "sub-2" for r in snaps)
        assert (tmp_path / "p1" / "branches").is_dir()
    finally:
        await engine.aclose()


def test_branch_and_agent_offline_cli_and_host_not_running(tmp_path: Path) -> None:
    sessions_dir = tmp_path / "sessions"
    sess_dir = sessions_dir / "sess-1" / "agents"
    sess_dir.mkdir(parents=True)
    child_jsonl = sessions_dir / "child-1.jsonl"
    child_jsonl.write_text(
        json.dumps({"type": "message", "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )
    snap = BranchSnapshot(
        branch_id="parser-1",
        child_id="child-1",
        parent_session_id="sess-1",
        state="idle",
        worktree_id="wt-task-1",
        child_session_path=str(child_jsonl),
    )
    (sess_dir / "child-1.json").write_text(json.dumps(snap.to_dict()), encoding="utf-8")

    # 兼容读取历史 agents/*.json
    logs = read_branch_logs_offline("parser-1", sessions_dir=sessions_dir)
    assert logs["events"] and logs["next_since"] == 1

    # 无 socket 时在线命令返回 HOST_NOT_RUNNING（branch 与 agent 兼容别名均一致）
    runner = CliRunner()
    for cmd in (
        ["branch", "send", "parser-1", "hi", "--cwd", str(tmp_path), "--json"],
        ["agent", "send", "parser-1", "hi", "--cwd", str(tmp_path), "--json"],
    ):
        res = runner.invoke(main, cmd)
        assert res.exit_code == 1
        payload = json.loads(res.output)
        assert payload["error"]["code"] == HOST_NOT_RUNNING


def test_ipc_supported_on_current_platform() -> None:
    """POSIX 走 Unix 域套接字、Windows 走命名管道，当前平台都应支持会话 IPC。"""
    assert ipc_supported()


async def test_session_ipc_roundtrip(tmp_path: Path) -> None:
    """活跃会话 IPC 在本机控制端点上收发请求，关闭后端点文件被清理。"""
    sock = socket_path_for(tmp_path, "sess-test")

    async def handler(op: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "data": {"op": op, "args": args}, "error": None, "next_action": None}

    server = SessionIpcServer(sock, handler)
    await server.start()
    try:
        assert sock.exists()
        assert find_active_session_socket(tmp_path) == sock
        resp = await call_session_ipc(sock, "branch.send", {"branch_id": "sub-1", "text": "go"})
        assert resp["ok"] is True
        assert resp["data"]["op"] == "branch.send"
        second = await call_session_ipc(sock, "agent.wait", {"agent_ids": ["sub-1"]})
        assert second["ok"] is True
        assert second["data"]["args"] == {"agent_ids": ["sub-1"]}
    finally:
        await server.aclose()
    assert not sock.exists()


@pytest.mark.skipif(ipc_transport() != "unix", reason="Unix socket 路径长度限制")
async def test_session_ipc_long_workspace_uses_short_fallback(tmp_path: Path) -> None:
    """长工作区不能因 AF_UNIX 路径上限静默失去会话控制能力。"""
    root = tmp_path / ("workspace-" + "x" * 75)
    root.mkdir()
    sock = socket_path_for(root, "sess-long-workspace")

    async def handler(op: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "data": {"op": op}, "error": None, "next_action": None}

    assert len(os.fsencode(sock)) <= 100
    assert sock.is_relative_to(Path("/tmp")) or sock.is_relative_to(Path(tempfile.gettempdir()))
    server = SessionIpcServer(sock, handler)
    await server.start()
    try:
        assert find_active_session_socket(root) == sock
        response = await call_session_ipc(sock, "branch.list", {})
        assert response["ok"] is True
    finally:
        await server.aclose()
    assert not sock.exists()


async def test_session_ipc_wraps_handler_errors(tmp_path: Path) -> None:
    """handler 抛普通异常时返回 INTERNAL_ERROR 信封，不让客户端只看到断连。"""
    sock = socket_path_for(tmp_path, "sess-err")

    async def handler(op: str, args: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("boom")

    server = SessionIpcServer(sock, handler)
    await server.start()
    try:
        resp = await call_session_ipc(sock, "branch.send", {})
        assert resp["ok"] is False
        assert resp["error"]["code"] == "INTERNAL_ERROR"
        assert "boom" in resp["error"]["message"]
    finally:
        await server.aclose()


async def test_session_ipc_without_host_reports_not_running(tmp_path: Path) -> None:
    """没有活跃会话时在线命令返回 HOST_NOT_RUNNING，而不是抛底层异常。"""
    sock = socket_path_for(tmp_path, "sess-test")
    with pytest.raises(BranchControlError) as caught:
        await call_session_ipc(sock, "branch.send", {"branch_id": "sub-1", "text": "go"})
    assert caught.value.code == HOST_NOT_RUNNING
    with pytest.raises(BranchControlError) as caught2:
        find_active_session_socket(tmp_path)
    assert caught2.value.code == HOST_NOT_RUNNING


@pytest.mark.parametrize(
    "payload",
    [
        "not-json",
        "[]",
        json.dumps({"pipe": r"\\attacker\pipe\x", "authkey": "aa" * 32}),
        json.dumps({"pipe": "\\\\.\\pipe\\", "authkey": "aa" * 32}),
        json.dumps({"pipe": r"\\.\pipe\sub\x", "authkey": "aa" * 32}),
        json.dumps({"pipe": None, "authkey": "aa" * 32}),
        json.dumps({"pipe": 123, "authkey": "aa" * 32}),
        json.dumps({"pipe": r"\\.\pipe\xsgent-ok", "authkey": ""}),
        json.dumps({"pipe": r"\\.\pipe\xsgent-ok", "authkey": "aa" * 8}),
        json.dumps({"pipe": r"\\.\pipe\xsgent-ok", "authkey": "not-hex"}),
        json.dumps({"pipe": r"\\.\pipe\xsgent-ok", "authkey": None}),
    ],
)
def test_read_pipe_meta_rejects_invalid_metadata(tmp_path: Path, payload: str) -> None:
    """命名管道描述文件必须包含合法本机管道前缀与足够长度的 authkey。"""
    meta_file = tmp_path / "sess.pipe"
    meta_file.write_text(payload, encoding="utf-8")
    with pytest.raises(BranchControlError) as caught:
        _read_pipe_meta(meta_file)
    assert caught.value.code == HOST_NOT_RUNNING


def test_read_pipe_meta_accepts_valid_metadata(tmp_path: Path) -> None:
    meta_file = tmp_path / "sess.pipe"
    key = bytes(range(32))
    meta_file.write_text(
        json.dumps({"pipe": r"\\.\pipe\xsgent-ok", "authkey": key.hex()}),
        encoding="utf-8",
    )
    assert _read_pipe_meta(meta_file) == (r"\\.\pipe\xsgent-ok", key)


async def test_pipe_ipc_uses_json_bytes_is_concurrent_and_closes_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """假命名管道验证：禁止 pickle、并发不阻塞 branch.stop、长请求在途也能快速关闭。"""
    import multiprocessing.connection as mp_conn
    import queue
    import time

    import xsgent.agent.ipc as ipc_mod

    class _FakeConn:
        def __init__(self, rx: queue.Queue[bytes], tx: queue.Queue[bytes]) -> None:
            self._rx = rx
            self._tx = tx
            self.closed = False

        def send(self, _obj: object) -> None:
            raise AssertionError("禁止使用 pickle send()")

        def recv(self) -> object:
            raise AssertionError("禁止使用 pickle recv()")

        def send_bytes(self, data: bytes) -> None:
            self._tx.put(data)

        def poll(self, timeout: float | None = None) -> bool:
            if not self._rx.empty():
                return True
            end = None if timeout is None else time.monotonic() + timeout
            while self._rx.empty() and not self.closed:
                if end is not None and time.monotonic() >= end:
                    return False
                time.sleep(0.005)
            return not self._rx.empty()

        def recv_bytes(self, maxsize: int | None = None) -> bytes:
            data = self._rx.get(timeout=5.0)
            if maxsize is not None and len(data) > maxsize:
                raise OSError("message too large")
            return data

        def close(self) -> None:
            self.closed = True

    accept_queues: dict[str, queue.Queue[_FakeConn]] = {}
    authkeys: dict[str, bytes] = {}

    class _FakeListener:
        def __init__(self, address: str, family: str = "AF_PIPE", authkey: bytes = b"") -> None:
            assert family == "AF_PIPE"
            assert address.startswith("\\\\.\\pipe\\")
            self.address = address
            self._q: queue.Queue[_FakeConn] = queue.Queue()
            self._closed = False
            accept_queues[address] = self._q
            authkeys[address] = authkey

        def accept(self) -> _FakeConn:
            if self._closed:
                raise OSError("closed")
            return self._q.get()

        def close(self) -> None:
            self._closed = True

    def _fake_client(address: str, family: str = "AF_PIPE", authkey: bytes = b"") -> _FakeConn:
        assert family == "AF_PIPE"
        assert authkeys[address] == authkey
        c2s: queue.Queue[bytes] = queue.Queue()
        s2c: queue.Queue[bytes] = queue.Queue()
        accept_queues[address].put(_FakeConn(c2s, s2c))
        return _FakeConn(s2c, c2s)

    monkeypatch.setattr(mp_conn, "Listener", _FakeListener)
    monkeypatch.setattr(mp_conn, "Client", _fake_client)
    monkeypatch.setattr(ipc_mod, "ipc_transport", lambda: "pipe")

    wait_started = asyncio.Event()
    release_wait = asyncio.Event()

    async def handler(op: str, args: dict[str, Any]) -> dict[str, Any]:
        if op == "branch.wait":
            wait_started.set()
            await release_wait.wait()
            return {"ok": True, "data": {"op": op}, "error": None, "next_action": None}
        if op == "branch.stop":
            release_wait.set()
            return {
                "ok": True,
                "data": {"stopped": args["branch_id"]},
                "error": None,
                "next_action": None,
            }
        return {"ok": True, "data": {"op": op}, "error": None, "next_action": None}

    pipe_file = socket_path_for(tmp_path, "sess-pipe")
    server = SessionIpcServer(pipe_file, handler)
    await server.start()
    try:
        assert pipe_file.suffix == ".pipe"
        wait_task = asyncio.create_task(
            call_session_ipc(pipe_file, "branch.wait", {"branch_ids": ["s1"]}, timeout=5.0)
        )
        await asyncio.wait_for(wait_started.wait(), timeout=2.0)
        stop_resp = await asyncio.wait_for(
            call_session_ipc(pipe_file, "branch.stop", {"branch_id": "s1"}, timeout=2.0),
            timeout=2.0,
        )
        assert stop_resp["ok"] is True
        assert stop_resp["data"]["stopped"] == "s1"
        wait_resp = await asyncio.wait_for(wait_task, timeout=2.0)
        assert wait_resp["ok"] is True

        wait_started.clear()
        release_wait.clear()
        hung_wait = asyncio.create_task(
            call_session_ipc(pipe_file, "branch.wait", {"branch_ids": ["s2"]}, timeout=5.0)
        )
        await asyncio.wait_for(wait_started.wait(), timeout=2.0)
        await asyncio.wait_for(server.aclose(), timeout=3.0)
        assert not pipe_file.exists()
        hung_wait.cancel()
        with pytest.raises((asyncio.CancelledError, BranchControlError)):
            await hung_wait
    finally:
        await server.aclose()


def test_pipe_accept_thread_breaks_on_repeated_errors(tmp_path: Path) -> None:
    """accept() 持续抛异常时应在达到阈值后退出线程，避免 100% CPU 空转。"""
    import concurrent.futures
    import threading

    async def handler(op: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "data": {}, "error": None, "next_action": None}

    server = SessionIpcServer(tmp_path / "err.pipe", handler)
    attempts = 0

    class _BrokenListener:
        def accept(self) -> None:
            nonlocal attempts
            attempts += 1
            raise OSError("broken pipe")

    stop = threading.Event()
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    loop = asyncio.new_event_loop()
    try:
        thread = threading.Thread(
            target=server._serve_pipe_thread,
            args=(_BrokenListener(), loop, stop, executor),
            daemon=True,
        )
        thread.start()
        thread.join(timeout=5.0)
        assert not thread.is_alive()
        assert attempts >= 1
    finally:
        stop.set()
        executor.shutdown(wait=False)
        loop.close()


async def test_branch_verify_reuses_same_worktree_on_reject(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.email", "test@localhost"], cwd=tmp_path, check=True)
    (tmp_path / "f1.txt").write_text("base1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=tmp_path, check=True)

    wt_store = WorktreeStore(tmp_path)
    wt = wt_store.create("wt-b1", write_scopes=["f1.txt"])
    seen_wt_states: list[str] = []
    engine_ref: list[BranchEngine] = []
    worker_runs = 0
    verifier_runs = 0

    async def runner(
        handle: Any, prompt: str, seed_messages: list[dict[str, Any]]
    ) -> BranchTurnResult:
        nonlocal worker_runs, verifier_runs
        del prompt, seed_messages
        eng = engine_ref[0]
        if handle.snapshot.role == "verifier":
            verifier_runs += 1
            assert handle.reviewer_of is not None
            if verifier_runs == 1:
                eng.submit_review(
                    handle.reviewer_of,
                    approve=False,
                    feedback="need update",
                    reviewer=handle.snapshot.branch_id,
                )
            else:
                eng.submit_review(
                    handle.reviewer_of,
                    approve=True,
                    feedback="ok",
                    reviewer=handle.snapshot.branch_id,
                )
            return BranchTurnResult(status="completed", answer="reviewed")
        worker_runs += 1
        rec = wt_store.resolve(handle.worktree_id)
        seen_wt_states.append(rec.state)
        (Path(rec.path) / "f1.txt").write_text(f"round-{worker_runs}\n", encoding="utf-8")
        wt_store.finish(rec.id, "round")
        return BranchTurnResult(status="completed", answer=f"round-{worker_runs}")

    engine = make_branch_engine(
        parent_session_id="p1",
        snapshot_dir=tmp_path / "p1" / "branches",
        runner=runner,
        worktree_store=wt_store,
        max_active_branches=2,
    )
    engine_ref.append(engine)
    try:
        await engine.spawn(
            BranchSpec(
                name="b1",
                description="wt branch",
                prompt="edit f1",
                isolation="worktree",
                worktree_id=wt.id,
                acceptance="更新 f1.txt",
                verify=True,
                wait=False,
            )
        )
        await engine.wait(["b1"], until="done", timeout_seconds=5)
        snap = engine.resolve("b1").snapshot
        assert snap.state == "completed"
        assert snap.worktree_id == wt.id
        assert worker_runs == 2
        assert seen_wt_states == ["active", "active"]
    finally:
        await engine.aclose()
