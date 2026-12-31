"""Managed Web lifecycle handshake. No network or model capability is added."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from xsgent import __version__
from xsgent.app.update_lifecycle import managed_root_dir, read_maintenance_state


class UpdateControl:
    def __init__(self, hub: Any, terminals: Any):
        self.hub, self.terminals = hub, terminals
        self.root = managed_root_dir()
        self.nonce = os.environ.get("XSGENT_UPDATE_SUPERVISOR", "")
        self.enabled = bool(re.fullmatch(r"[0-9a-f]{32}", self.nonce))
        self.inflight = 0
        self.rpc_inflight = 0
        self.health = False
        self.task: asyncio.Task | None = None
        self.evaluation_busy: Callable[[], bool] = lambda: False
        self.evaluation_source_sync: Callable[..., Any] | None = None

    def maintenance(self):
        if self.enabled:
            return read_maintenance_state(managed_root=self.root)
        return None

    def draining(self) -> bool:
        state = self.maintenance()
        return bool(state and state.active)

    def allow_rpc(self, op: str) -> bool:
        if not self.draining():
            return True
        if self.health:
            return op == "update.status"
        return op in (
            "update.status",
            "update.cancel",
            "approve",
            "ask.respond",
            "interrupt",
            "queue.clear",
            "staged.remove",
            "staged.take",
            "staged.take_all",
        )

    def is_idle(self) -> bool:
        return (
            self.inflight == 0
            and self.rpc_inflight == 0
            and not any(
                v.busy
                or any(
                    row.get("status") == "running" for row in v.subagents if isinstance(row, dict)
                )
                for v in self.hub.views.values()
            )
            and not self.hub.running_schedules
            and not self.terminals.has_live()
            and not self.evaluation_busy()
            and not any(
                any(
                    row.get("status") == "running"
                    for row in v.session.subagents.values()
                    if isinstance(row, dict)
                )
                for v in self.hub.views.values()
            )
            and not any(
                not task.done()
                for task in getattr(self.hub, "_update_workers", ())
            )
            and not any(
                not task.done()
                and task.get_name().startswith(
                    (
                        "xsgent-web-schedule-",
                        "xsgent-web-turn-",
                        "xsgent-web-suggest-",
                        "xsgent-web-audit-export",
                    )
                )
                for task in self.hub._tasks
            )
        )

    def marker(self, kind: str, **fields: Any):
        directory = self.root / "update"
        path = directory / f"{kind}-{self.nonce}.json"
        fd, temporary = tempfile.mkstemp(dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(
                    {
                        "pid": os.getpid(),
                        "version": __version__,
                        "prefix": str(Path(sys.prefix).resolve()),
                        **fields,
                    },
                    stream,
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)

    async def monitor(self, app: Any):
        # Lifespan has yielded; Uvicorn has bound the listener before reporting readiness.
        await asyncio.sleep(0.4)
        self.marker("ready", port=getattr(self.hub, "runtime_port", 0))
        while True:
            state = self.maintenance()
            if self.health and (not state or not state.active):
                self.hub.start()
                self.health = False
            elif (
                not self.health
                and state
                and state.active
                and state.reason == "draining"
                and self.is_idle()
            ):
                callback = getattr(app.state, "on_shutdown", None)
                if callable(callback):
                    self.marker("drained", operation_id=state.operation_id)
                    callback()
                    return
            await asyncio.sleep(0.2)

    def start(self, app: Any) -> None:
        state = self.maintenance()
        self.health = bool(state and state.active)
        if not self.health:
            self.hub.start()
        if self.enabled:
            self.task = asyncio.create_task(self.monitor(app), name="managed-web-update")

    async def close(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task


class UpdateAdmission:
    """Cover HTTP and auxiliary WebSocket streams; control RPCs have their own gate."""

    def __init__(self, app: ASGIApp, *, control: UpdateControl):
        self.app, self.control = app, control

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        if getattr(self.control.hub, "closing", False):
            if kind == "http":
                await JSONResponse({"error": "服务正在停止"}, status_code=503)(scope, receive, send)
            else:
                await send({"type": "websocket.close", "code": 1013})
            return
        if not self.control.enabled:
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        is_health_probe = (
            kind == "http"
            and str(scope.get("method", "")).upper() == "GET"
            and path == "/api/desktop/health"
        )
        tracked = not ((kind == "websocket" and path == "/ws") or is_health_probe)
        maintenance = self.control.maintenance()
        draining = bool(maintenance and maintenance.active)
        allow_probe = bool(
            is_health_probe and maintenance and maintenance.reason == "draining"
            and not self.control.health
        )
        if draining and ((tracked or self.control.health or is_health_probe) and not allow_probe):
            if kind == "http":
                await JSONResponse({"error": "更新维护中，请稍后重试"}, status_code=503)(
                    scope, receive, send
                )
            else:
                await send({"type": "websocket.close", "code": 1013})
            return
        if tracked:
            self.control.inflight += 1
        try:
            await self.app(scope, receive, send)
        finally:
            if tracked:
                self.control.inflight -= 1
