"""控制通道（/ws）与终端通道（/ws/terminal）WebSocket 路由分组（0038 38-R2）。"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from xsgent.app.settings_cas import read_settings_snapshot
from xsgent.app.sources import resolve_active_speech_source
from xsgent.app.speech_transport import SpeechSlots
from xsgent.config import load_speech_sources_store
from xsgent.logs import get_logger
from xsgent.terminal import TerminalError, TerminalPool, ssh_spec, workspace_spec
from xsgent.web.hub import Client, Hub, HubError
from xsgent.web.network import WebNetworkPolicy, extract_client_ip
from xsgent.web.speech_bridge import (
    MAX_PENDING_SPEECH_STARTS,
    SpeechSessionRegistry,
    decode_speech_control,
    run_speech_bridge,
    valid_recording_id,
)

_log = get_logger(__name__)
_SPEECH_START_TIMEOUT_SECONDS = 12.0
_SPEECH_START_SLOTS = SpeechSlots(MAX_PENDING_SPEECH_STARTS)


@dataclass(frozen=True)
class WebSocketRouteBindings:
    """WebSocket 路由所需的最小实例绑定。"""

    hub: Hub
    policy: WebNetworkPolicy
    terminals: TerminalPool
    is_allowed: Callable[[WebSocket], bool]
    same_origin: Callable[[WebSocket], bool]
    user_errors: tuple[type[BaseException], ...]


def make_ws_routes(bindings: WebSocketRouteBindings) -> list[WebSocketRoute]:
    """构建控制通道与终端通道 WebSocket 路由。"""
    hub = bindings.hub
    policy = bindings.policy
    terminals = bindings.terminals
    is_allowed = bindings.is_allowed
    same_origin = bindings.same_origin
    user_errors = bindings.user_errors
    speech_registry = SpeechSessionRegistry()

    async def refuse(socket: WebSocket) -> bool:
        if is_allowed(socket) and same_origin(socket):
            return False
        await socket.close(code=4401)
        return True

    async def control(socket: WebSocket) -> None:
        """操作通道：浏览器发 ``{id, op, args}``，服务端回 ``{re: id, …}`` 并推送事件。"""
        if await refuse(socket):
            return
        await socket.accept()
        client = Client(client_ip=extract_client_ip(socket.scope, policy.config))
        hub.clients.add(client)
        running: set[asyncio.Task[None]] = set()

        async def pump() -> None:
            while (event := await client.queue.get()) is not None:
                await socket.send_text(json.dumps(event, ensure_ascii=False))
            await socket.close(code=1013)  # 跟不上：让浏览器重连并重新取快照

        async def run(message: dict[str, Any]) -> None:
            reply: dict[str, Any] = {"re": message.get("id")}
            op, args = str(message.get("op")), message.get("args") or {}
            try:
                if not isinstance(args, dict):
                    raise HubError("参数不合法")
                reply["data"] = await hub.handle(client, op, args)
            except user_errors as exc:
                reply["error"] = str(exc) or "操作超时"
                reply["extra"] = exc.extra if isinstance(exc, HubError) else {}
            except Exception as exc:
                _log.exception("操作 %s 失败", op)
                reply["error"] = f"内部错误：{exc!r}，详情见 ~/.xsgent/logs/xsgent.log"
            client.send(reply)

        sender = asyncio.create_task(pump())
        try:
            while True:
                message = json.loads(await socket.receive_text())
                if isinstance(message, dict):
                    task = asyncio.create_task(run(message))
                    running.add(task)
                    task.add_done_callback(running.discard)
        except (WebSocketDisconnect, RuntimeError, ValueError):
            pass
        finally:
            hub.disconnect_client(client)
            for task in (sender, *running):
                task.cancel()

    async def terminal(socket: WebSocket) -> None:
        """终端通道：二进制帧是终端输入/输出，文本帧是 ``{resize: [列, 行]}`` 或 ``{close: true}``。

        ``close`` 结束这个 shell（浏览器的“重新打开”），随后同一个 key 连上来的是新的 shell。
        """
        if await refuse(socket):
            return
        await socket.accept()
        reader = None
        sender: asyncio.Task[None] | None = None
        try:
            view = await hub.get_view(socket.query_params.get("session", ""))
            target = socket.query_params.get("target", "")
            if view is None and not target:
                raise HubError("会话还没打开，请刷新页面")
            spec = ssh_spec(target) if target else workspace_spec(view.root)  # type: ignore[union-attr]
            # 每个终端面板一个编号：编号不同各开一个 shell，相同（复制出来的面板）就共用同一个
            slot = socket.query_params.get("slot", "")
            if slot:
                spec = dataclasses.replace(spec, key=f"{spec.key}#{slot[:40]}")
            columns = int(socket.query_params.get("columns", "80"))
            lines = int(socket.query_params.get("lines", "24"))
            session = terminals.get(spec, columns=columns, lines=lines)
            session.resize(columns, lines)
            reader = session.attach()
            # 回放里可能有光标位置等查询：告诉浏览器别再应答一遍，否则应答会变成 shell 的输入
            hello = {"title": spec.title, "replay": reader.replaying}
            await socket.send_text(json.dumps(hello, ensure_ascii=False))
            output = reader

            async def pump() -> None:
                while (data := await output.read()) is not None:
                    await socket.send_bytes(data)
                await socket.send_text(json.dumps({"exit": session.exit_code}))

            sender = asyncio.create_task(pump())
            while True:
                message = await socket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                if message.get("bytes") is not None:
                    session.write(message["bytes"])
                elif message.get("text"):
                    request = json.loads(message["text"])
                    size = request.get("resize")
                    if isinstance(size, list) and len(size) == 2:
                        session.resize(int(size[0]), int(size[1]))
                    elif request.get("close"):  # 结束这个 shell；浏览器随后按原目标重新打开
                        await session.aclose()
        except (HubError, TerminalError, ValueError) as exc:
            with contextlib.suppress(RuntimeError, WebSocketDisconnect):
                await socket.send_text(json.dumps({"error": str(exc)}, ensure_ascii=False))
                await socket.close()
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            if reader is not None:
                reader.close()
            if sender is not None:
                sender.cancel()

    async def speech(socket: WebSocket) -> None:
        """Authorized, bounded start handshake; no upstream until settings snapshot is valid."""
        if await refuse(socket):
            return
        if not _SPEECH_START_SLOTS.acquire():
            await socket.close(code=4429)
            return
        recording_id: str | None = None
        accepted = False
        released = False

        async def setup_error(code: str, message: str) -> None:
            payload: dict[str, Any] = {"type": "error", "code": code, "message": message}
            if recording_id is not None:
                payload["recordingId"] = recording_id
            with contextlib.suppress(RuntimeError, WebSocketDisconnect, OSError, TimeoutError):
                async with asyncio.timeout(2.0):
                    await socket.send_text(json.dumps(payload, ensure_ascii=False))

        try:
            await socket.accept()
            accepted = True
            try:
                async with asyncio.timeout(_SPEECH_START_TIMEOUT_SECONDS):
                    first = await socket.receive()
                    if first.get("type") == "websocket.disconnect":
                        return
                    raw = first.get("text")
                    if first.get("type") != "websocket.receive":
                        await setup_error("INVALID_START_FRAME", "首帧必须为 start 控制消息")
                        return
                    try:
                        start = decode_speech_control(raw)
                    except (ValueError, UnicodeError, RecursionError):
                        await setup_error("INVALID_START_FRAME", "首帧必须为 start 控制消息")
                        return
                    if (
                        not isinstance(start, dict)
                        or set(start) != {"type", "session", "recordingId"}
                        or start.get("type") != "start"
                        or not valid_recording_id(start.get("recordingId"))
                    ):
                        await setup_error("INVALID_START_FRAME", "首帧或录音 ID 不合法")
                        return
                    recording_id = start["recordingId"]
                    session_id = start.get("session")
                    if (
                        not isinstance(session_id, str) or not 1 <= len(session_id) <= 128
                        or not session_id.isascii() or not session_id.isprintable()
                        or session_id != session_id.strip()
                    ):
                        await setup_error("INVALID_START_FRAME", "目标会话 ID 不合法")
                        return
                    async def bind_source() -> tuple[bool, dict[str, Any] | None]:
                        view = await hub.get_view(session_id)
                        if view is None:
                            return False, None
                        # Persisted config + revision under one coordinator lock;
                        # no stale Hub key or partially written settings.
                        selected, _ = await asyncio.to_thread(
                            read_settings_snapshot,
                            lambda: resolve_active_speech_source(load_speech_sources_store()),
                        )
                        return True, selected

                    setup = asyncio.create_task(bind_source())
                    pre_ready = asyncio.create_task(socket.receive())
                    try:
                        done, _ = await asyncio.wait(
                            {setup, pre_ready}, return_when=asyncio.FIRST_COMPLETED,
                        )
                        if pre_ready in done:
                            interrupted = pre_ready.result()
                            if interrupted.get("type") == "websocket.disconnect":
                                return
                            try:
                                control = decode_speech_control(interrupted.get("text"))
                            except (ValueError, UnicodeError, RecursionError):
                                control = {}
                            if control == {"type": "cancel", "recordingId": recording_id}:
                                await socket.send_text(json.dumps({
                                    "type": "closed", "recordingId": recording_id,
                                    "reason": "cancelled", "finalText": "",
                                }))
                            else:
                                await setup_error("INVALID_CONTROL_FRAME", "语音服务尚未就绪")
                            return
                        found, source = setup.result()
                    finally:
                        for task in (setup, pre_ready):
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(setup, pre_ready, return_exceptions=True)
                    if not found:
                        await setup_error("SESSION_NOT_FOUND", "目标会话不存在或未打开")
                        return
                    if source is None:
                        await setup_error("SPEECH_NOT_CONFIGURED", "尚未启用或配置合法默认语音来源")
                        return
            except TimeoutError:
                await setup_error("START_TIMEOUT", "等待录音首帧或会话配置超时")
                return
            except WebSocketDisconnect:
                return
            except Exception:
                # Never echo a config or protocol exception (may contain keys).
                await setup_error("SPEECH_SETUP_ERROR", "无法核对当前语音设置或会话")
                return
            _SPEECH_START_SLOTS.release()
            released = True
            assert recording_id is not None
            await run_speech_bridge(
                socket, session_id=session_id, recording_id=recording_id,
                source_snapshot=source, registry=speech_registry,
            )
        except (WebSocketDisconnect, RuntimeError, OSError):
            pass
        finally:
            if not released:
                _SPEECH_START_SLOTS.release()
            if accepted:
                with contextlib.suppress(RuntimeError, WebSocketDisconnect, OSError, TimeoutError):
                    async with asyncio.timeout(2.0):
                        await socket.close()

    return [
        WebSocketRoute("/ws", control),
        WebSocketRoute("/ws/terminal", terminal),
        WebSocketRoute("/ws/speech", speech),
    ]
