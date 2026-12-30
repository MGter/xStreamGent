"""LRO-10: operation receipt ownership, timeout and replay invariants."""

from __future__ import annotations

import asyncio
import errno
from pathlib import Path

import pytest

from xsgent.agent.branch.models import (
    HOST_NOT_RUNNING,
    IPC_OPERATION_CONFLICT,
    IPC_OUTCOME_UNKNOWN,
    IPC_RESPONSE_UNAVAILABLE,
    BranchControlError,
)
from xsgent.agent.ipc import SessionIpcServer, call_session_ipc, socket_path_for


async def _start_native(server: SessionIpcServer) -> None:
    try:
        await server.start()
    except PermissionError as exc:
        if exc.errno not in (errno.EPERM, errno.EACCES):
            raise
        pytest.skip("runtime disallows local IPC socket/pipe creation")


async def test_ipc_timeout_retry_and_host_generation(tmp_path: Path) -> None:
    calls = 0
    entered = asyncio.Event()
    release = asyncio.Event()

    async def handler(op, args):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return {"ok": True, "data": {"name": op}, "error": None, "next_action": None}

    sock = socket_path_for(tmp_path, "lro-ipc")
    server = SessionIpcServer(sock, handler)
    await _start_native(server)
    try:
        identity = await call_session_ipc(sock, "ipc.identity", {})
        operation_id = identity["data"]["generation"] + "." + "a" * 32
        # The first call loses the response while the handler is in flight.
        with pytest.raises(BranchControlError) as timed_out:
            await call_session_ipc(
                sock,
                "branch.send",
                {"text": "synthetic"},
                operation_id=operation_id,
                timeout=0.1,
            )
        assert timed_out.value.code == IPC_OUTCOME_UNKNOWN
        assert timed_out.value.data["operation_id"] == operation_id
        assert entered.is_set()
        status = await call_session_ipc(
            sock, "ipc.operation_status", {"operation_id": operation_id}
        )
        assert status["data"]["state"] == "running"

        conflicting = await call_session_ipc(
            sock,
            "branch.send",
            {"text": "other"},
            operation_id=operation_id,
        )
        assert conflicting["error"]["code"] == IPC_OPERATION_CONFLICT

        retry = asyncio.create_task(
            call_session_ipc(
                sock,
                "branch.send",
                {"text": "synthetic"},
                operation_id=operation_id,
            )
        )
        release.set()
        settled = await retry
        again = await call_session_ipc(
            sock,
            "branch.send",
            {"text": "synthetic"},
            operation_id=operation_id,
        )
        assert settled == again and again["ok"] is True
        assert calls == 1
    finally:
        release.set()
        await server.aclose()

    # New generation cannot prove prior receipt and must never execute it.
    replacement = SessionIpcServer(sock, handler)
    await _start_native(replacement)
    try:
        resp = await call_session_ipc(
            sock,
            "branch.send",
            {"text": "synthetic"},
            operation_id=operation_id,
        )
        assert resp["error"]["code"] == IPC_OUTCOME_UNKNOWN
        assert calls == 1
    finally:
        await replacement.aclose()


async def test_read_only_timeout_is_not_host_offline(tmp_path: Path) -> None:
    release = asyncio.Event()

    async def handler(op, args):
        await release.wait()
        return {"ok": True, "data": {}, "error": None, "next_action": None}

    sock = socket_path_for(tmp_path, "lro-ipc-read")
    server = SessionIpcServer(sock, handler)
    await _start_native(server)
    try:
        with pytest.raises(BranchControlError) as exc:
            await call_session_ipc(sock, "branch.wait", {}, timeout=0.05)
        assert exc.value.code == IPC_RESPONSE_UNAVAILABLE
    finally:
        release.set()
        await asyncio.sleep(0)
        await server.aclose()
    with pytest.raises(BranchControlError) as exc:
        await call_session_ipc(sock, "branch.wait", {}, timeout=0.05)
    assert exc.value.code == HOST_NOT_RUNNING


async def test_receipt_owner_survives_cancelled_waiter(tmp_path: Path) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    view = {"status": "before"}

    async def handler(op, args):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return {"ok": True, "data": view, "error": None, "next_action": None}

    server = SessionIpcServer(tmp_path / "test.sock", handler)
    identity = await server._invoke("ipc.identity", {})
    operation_id = identity["data"]["generation"] + "." + "b" * 32
    args = {"message": "fixture"}
    waiter = asyncio.create_task(server._invoke("agent.send", args, operation_id=operation_id))
    await entered.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    state = await server._invoke("ipc.operation_status", {"operation_id": operation_id})
    assert state["data"]["state"] == "running"
    conflict = await server._invoke("agent.send", {}, operation_id=operation_id)
    assert conflict["error"]["code"] == IPC_OPERATION_CONFLICT
    release.set()
    response = await server._invoke("agent.send", args, operation_id=operation_id)
    assert response["state"] == "settled"
    view["status"] = "after"
    receipt = await server._invoke("ipc.operation_status", {"operation_id": operation_id})
    assert receipt["data"]["status"] == "before"
    replacement = SessionIpcServer(tmp_path / "test.sock", handler)
    unknown = await replacement._invoke("agent.send", args, operation_id=operation_id)
    assert unknown["error"]["code"] == IPC_OUTCOME_UNKNOWN
    assert calls == 1
