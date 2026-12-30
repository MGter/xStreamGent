"""LRO-18: caller cancellation must propagate across service-loop boundaries."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
import threading
from pathlib import Path
from typing import Any, cast

import pytest

from xsgent.agent.lsp.client import LspClient
from xsgent.agent.lsp.manager import LspManager
from xsgent.config import McpServerConfig
from xsgent.extensions.mcp_client import McpManager, McpServerState
from xsgent.remote.client import RemoteWorkspace
from xsgent.remote.target import RemoteTarget


async def test_mcp_cross_thread_cancel_releases_in_flight(tmp_path: Path) -> None:
    manager = McpManager(
        [McpServerConfig(name="synthetic", command="synthetic")],
        root=tmp_path,
        log_dir=tmp_path / "logs",
    )
    entered, settled = threading.Event(), threading.Event()

    class FakeClient:
        async def call_tool(self, tool: str, arguments: dict[str, Any]) -> Any:
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                settled.set()

    connection = manager._connections["synthetic"]
    connection.client = cast(Any, FakeClient())
    connection.state = McpServerState.READY
    task = asyncio.create_task(manager.call_tool("synthetic", "slow", {}))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        assert connection.in_flight == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(settled.wait, 3)

        async def checked() -> int:
            return connection.in_flight

        assert await manager._run(checked()) == 0
    finally:
        await manager.aclose()


async def test_lsp_cross_thread_cancel_notifies_peer_and_releases_pending(tmp_path: Path) -> None:
    manager = LspManager()
    client = LspClient(["synthetic"], tmp_path)
    entered, notified = threading.Event(), threading.Event()
    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)
        if message.get("method") == "$/cancelRequest":
            notified.set()
        else:
            entered.set()

    # Use the real LSP request/manager logic, with an in-memory peer transport.
    client._send = send  # type: ignore[method-assign]
    task = asyncio.create_task(manager.run(client.request("textDocument/references", {})))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(notified.wait, 3)

        async def pending_count() -> int:
            return len(client._pending)

        assert await manager.run(pending_count()) == 0
        assert messages[1] == {"method": "$/cancelRequest", "params": {"id": messages[0]["id"]}}
    finally:
        await asyncio.to_thread(manager.close)


@pytest.mark.skipif(
    os.name != "posix", reason="native shell/process tree guard needs POSIX fixture"
)
async def test_remote_cross_thread_cancel_stops_cooperative_command(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "probe.py").write_text(
        "from pathlib import Path\n"
        "import time\n"
        "Path('started').write_text('synthetic')\n"
        "time.sleep(1.5)\n"
        "Path('late').write_text('must not happen after cancellation')\n",
        encoding="utf-8",
    )
    workspace = RemoteWorkspace(
        RemoteTarget(host="synthetic", path=str(root)),
        launcher=lambda: [sys.executable, "-m", "xsgent.remote.host", "--root", str(root)],
    )
    try:
        await workspace.start_async()
        assert workspace.hello.get("request_cancel") is True
        task = asyncio.create_task(
            workspace.execute_structured(
                "run_command",
                json.dumps({"command": f"{shlex.quote(sys.executable)} probe.py"}),
                None,
            )
        )
        async with asyncio.timeout(10):
            while not (root / "started").exists():
                if task.done():
                    pytest.fail(f"synthetic command never started: {task.result()}")
                await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # The command really began; ensure the host got the cancel frame and the
        # delayed side effect is prevented. The next call still reuses the host.
        assert await workspace.call("ping") == "pong"
        await asyncio.sleep(1.8)
        assert not (root / "late").exists()
    finally:
        await asyncio.to_thread(workspace.close)


async def test_remote_saturation_keeps_cancel_control_admissible(monkeypatch) -> None:
    from xsgent.remote import host as host_mod
    from xsgent.remote.protocol import decode, encode

    entered, settled, changed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    messages: list[dict[str, Any]] = []

    class FakeHost:
        def __init__(self) -> None:
            self.stopping = asyncio.Event()

        async def handle(self, method: str, params: dict[str, Any]) -> Any:
            if method == "ping":
                return "pong"
            if method == "exec":
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    settled.set()
            return None

    async def write(data: bytes) -> None:
        messages.append(decode(data))
        changed.set()

    async def response(request_id: int) -> dict[str, Any]:
        async with asyncio.timeout(3):
            while True:
                for row in messages:
                    if row.get("id") == request_id:
                        return row
                changed.clear()
                await changed.wait()

    monkeypatch.setattr(host_mod, "MAX_REMOTE_IN_FLIGHT", 1)
    reader = asyncio.StreamReader()
    task = asyncio.create_task(host_mod.serve(cast(Any, FakeHost()), reader, write))
    try:
        reader.feed_data(encode({"id": 1, "method": "exec", "params": {}}))
        await asyncio.wait_for(entered.wait(), 2)
        reader.feed_data(encode({"id": 2, "method": "exec", "params": {}}))
        assert (await response(2))["error"]["type"] == "RemoteBusy"
        reader.feed_data(encode({"id": 3, "method": "cancel", "params": {"request_id": 1}}))
        assert (await response(3))["result"]["cancel_requested"]
        await asyncio.wait_for(settled.wait(), 2)
        reader.feed_data(encode({"id": 4, "method": "ping", "params": {}}))
        assert (await response(4))["result"] == "pong"
    finally:
        reader.feed_eof()
        await asyncio.wait_for(task, 5)
