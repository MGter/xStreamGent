"""WebSocket 实时语音听写桥接（0045：``/ws/speech`` → 豆包实时语音识别 WSS）。

安全与资源边界：
- 密钥仅在服务端使用，绝不发回浏览器，绝不写入日志、事件或错误文本。
- 音频二进制流仅在内存转发（Base64），绝不落盘、不广播、不进会话历史或审计正文。
- 单会话最多 1 路活跃录音，强制单帧大小、录音总时长、排队字节数与空闲超时上限。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from starlette.websockets import WebSocket, WebSocketDisconnect

from xsgent.app.sources import DOUBAO_DEFAULT_MODEL, DOUBAO_REALTIME_WSS_URL

MAX_CONCURRENT_RECORDINGS_PER_SESSION = 1
MAX_AUDIO_FRAME_BYTES = 32 * 1024
MAX_RECORDING_SECONDS = 180.0
MAX_OUTBOUND_QUEUE_BYTES = 512 * 1024
IDLE_TIMEOUT_SECONDS = 30.0


@dataclass
class TranscriptSegment:
    """按 ``item_id`` 追踪的单句转写状态。"""

    item_id: str
    text: str = ""
    finalized: bool = False


class TranscriptTracker:
    """按 ``item_id`` 有序维护分句：``partial`` 替换临时结果，``final`` 仅定稿一次。"""

    def __init__(self) -> None:
        self._order: list[str] = []
        self._segments: dict[str, TranscriptSegment] = {}

    def apply_partial(self, item_id: str, text: str) -> bool:
        """应用临时分句；若该句已定稿则忽略迟到 ``partial`` 并返回 False。"""
        seg = self._segments.get(item_id)
        if seg is None:
            seg = TranscriptSegment(item_id=item_id, text=text, finalized=False)
            self._segments[item_id] = seg
            self._order.append(item_id)
            return True
        if seg.finalized:
            return False
        seg.text = text
        return True

    def apply_final(self, item_id: str, text: str) -> bool:
        """应用定稿分句；重复定稿直接忽略并返回 False。"""
        seg = self._segments.get(item_id)
        if seg is None:
            seg = TranscriptSegment(item_id=item_id, text=text, finalized=True)
            self._segments[item_id] = seg
            self._order.append(item_id)
            return True
        if seg.finalized:
            return False
        seg.text = text
        seg.finalized = True
        return True

    def finalized_text(self) -> str:
        return "".join(
            self._segments[item_id].text
            for item_id in self._order
            if self._segments[item_id].finalized
        )

    def preview_text(self) -> str:
        return "".join(self._segments[item_id].text for item_id in self._order)


@dataclass(frozen=True)
class SpeechBridgeLimits:
    """桥接限流与超时常量（测试可覆写以加速边界用例）。"""

    max_frame_bytes: int = MAX_AUDIO_FRAME_BYTES
    max_duration_seconds: float = MAX_RECORDING_SECONDS
    max_queue_bytes: int = MAX_OUTBOUND_QUEUE_BYTES
    idle_timeout_seconds: float = IDLE_TIMEOUT_SECONDS
    connect_timeout_seconds: float = 12.0


@dataclass
class SpeechSessionRegistry:
    """按 ``session_id`` 限制并发录音数（默认 1 路）。"""

    max_per_session: int = MAX_CONCURRENT_RECORDINGS_PER_SESSION
    _active: dict[str, set[str]] = field(default_factory=dict)

    def acquire(self, session_id: str, recording_id: str) -> bool:
        bucket = self._active.setdefault(session_id, set())
        if len(bucket) >= self.max_per_session:
            return False
        bucket.add(recording_id)
        return True

    def release(self, session_id: str, recording_id: str) -> None:
        bucket = self._active.get(session_id)
        if not bucket:
            return
        bucket.discard(recording_id)
        if not bucket:
            self._active.pop(session_id, None)


async def _send_json_safe(socket: WebSocket, payload: dict[str, Any]) -> None:
    with contextlib.suppress(RuntimeError, WebSocketDisconnect):
        await socket.send_text(json.dumps(payload, ensure_ascii=False))


async def run_speech_bridge(
    socket: WebSocket,
    *,
    session_id: str,
    recording_id: str,
    source_snapshot: Mapping[str, Any],
    registry: SpeechSessionRegistry,
    limits: SpeechBridgeLimits = SpeechBridgeLimits(),
    ws_connect: Callable[..., Any] | None = None,
) -> None:
    """运行单次实时听写会话：浏览器 ``/ws/speech`` ↔ 豆包实时语音 WSS。"""
    if not registry.acquire(session_id, recording_id):
        await _send_json_safe(
            socket,
            {
                "type": "error",
                "recordingId": recording_id,
                "code": "CONCURRENT_RECORDING_LIMIT",
                "message": "当前会话已有进行中的听写，请先停止后再开始",
            },
        )
        return

    endpoint = str(source_snapshot.get("endpoint") or DOUBAO_REALTIME_WSS_URL).strip()
    api_key = str(source_snapshot.get("api_key") or "").strip()
    model = str(source_snapshot.get("model") or DOUBAO_DEFAULT_MODEL).strip()
    if not api_key:
        registry.release(session_id, recording_id)
        await _send_json_safe(
            socket,
            {
                "type": "error",
                "recordingId": recording_id,
                "code": "MISSING_SPEECH_KEY",
                "message": "语音来源缺少 API Key",
            },
        )
        return

    if ws_connect is None:
        import websockets

        ws_connect = websockets.connect

    tracker = TranscriptTracker()
    audio_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    queued_bytes = 0
    stop_reason = "completed"
    cancelled = False
    started_at = time.monotonic()

    try:
        async with asyncio.timeout(limits.connect_timeout_seconds):
            upstream_cm = ws_connect(
                endpoint,
                additional_headers={"X-Api-Key": api_key},
                open_timeout=limits.connect_timeout_seconds,
            )
            upstream = await upstream_cm.__aenter__()
    except TimeoutError:
        registry.release(session_id, recording_id)
        await _send_json_safe(
            socket,
            {
                "type": "error",
                "recordingId": recording_id,
                "code": "UPSTREAM_CONNECT_TIMEOUT",
                "message": "连接语音服务超时",
            },
        )
        return
    except Exception as exc:
        registry.release(session_id, recording_id)
        status = getattr(getattr(exc, "response", None), "status_code", None)
        code = "UPSTREAM_AUTH_ERROR" if status in (401, 403) else "UPSTREAM_CONNECT_ERROR"
        msg = (
            "语音服务鉴权失败，请检查豆包语音 API Key"
            if code == "UPSTREAM_AUTH_ERROR"
            else f"连接语音服务失败：{type(exc).__name__}"
        )
        await _send_json_safe(
            socket,
            {"type": "error", "recordingId": recording_id, "code": code, "message": msg},
        )
        return

    try:
        # 1. 发送 session.create 并等待 session.created 后才通知前端开始推流
        await upstream.send(
            json.dumps(
                {
                    "type": "session.create",
                    "model": model,
                    "audio": {"format": "pcm", "sample_rate": 16000, "channels": 1},
                }
            )
        )
        async with asyncio.timeout(limits.connect_timeout_seconds):
            first_raw = await upstream.recv()
        first_evt = json.loads(first_raw)
        if first_evt.get("type") != "session.created":
            await _send_json_safe(
                socket,
                {
                    "type": "error",
                    "recordingId": recording_id,
                    "code": "UPSTREAM_PROTOCOL_ERROR",
                    "message": "语音服务未返回 session.created",
                },
            )
            return

        await _send_json_safe(socket, {"type": "ready", "recordingId": recording_id})

        closed_event = asyncio.Event()

        async def pump_upstream_send() -> None:
            nonlocal queued_bytes
            while True:
                chunk = await audio_queue.get()
                if chunk is None:
                    break
                queued_bytes = max(0, queued_bytes - len(chunk))
                b64 = base64.b64encode(chunk).decode("ascii")
                await upstream.send(
                    json.dumps({"type": "input_audio_buffer.append", "audio": b64})
                )
            if not cancelled:
                with contextlib.suppress(Exception):
                    await upstream.send(json.dumps({"type": "session.close"}))

        async def pump_upstream_recv() -> None:
            try:
                while True:
                    raw = await upstream.recv()
                    if cancelled:
                        return
                    evt = json.loads(raw)
                    evt_type = evt.get("type")
                    if evt_type == "conversation.item.input_audio_transcription.partial":
                        item_id = str(evt.get("item_id") or "")
                        text = str(evt.get("partial_transcript") or "")
                        if item_id and tracker.apply_partial(item_id, text):
                            await _send_json_safe(
                                socket,
                                {
                                    "type": "partial",
                                    "recordingId": recording_id,
                                    "itemId": item_id,
                                    "text": text,
                                },
                            )
                    elif evt_type == "conversation.item.input_audio_transcription.completed":
                        item_id = str(evt.get("item_id") or "")
                        text = str(evt.get("transcript") or "")
                        if item_id and tracker.apply_final(item_id, text):
                            await _send_json_safe(
                                socket,
                                {
                                    "type": "final",
                                    "recordingId": recording_id,
                                    "itemId": item_id,
                                    "text": text,
                                },
                            )
                    elif evt_type == "session.closed":
                        closed_event.set()
                        return
                    elif evt_type == "error":
                        await _send_json_safe(
                            socket,
                            {
                                "type": "error",
                                "recordingId": recording_id,
                                "code": "UPSTREAM_ERROR",
                                "message": str(evt.get("message") or "上游识别异常"),
                            },
                        )
                        closed_event.set()
                        return
            except Exception:
                closed_event.set()

        send_task = asyncio.create_task(pump_upstream_send())
        recv_task = asyncio.create_task(pump_upstream_recv())

        try:
            while not closed_event.is_set():
                elapsed = time.monotonic() - started_at
                remaining_total = limits.max_duration_seconds - elapsed
                if remaining_total <= 0:
                    stop_reason = "timeout"
                    break
                wait_s = min(limits.idle_timeout_seconds, remaining_total)
                try:
                    msg = await asyncio.wait_for(socket.receive(), timeout=wait_s)
                except TimeoutError:
                    stop_reason = "timeout"
                    break

                if msg["type"] == "websocket.disconnect":
                    cancelled = True
                    stop_reason = "cancelled"
                    break

                raw_bytes = msg.get("bytes")
                if raw_bytes is not None:
                    if len(raw_bytes) > limits.max_frame_bytes:
                        stop_reason = "frame_too_large"
                        await _send_json_safe(
                            socket,
                            {
                                "type": "error",
                                "recordingId": recording_id,
                                "code": "FRAME_TOO_LARGE",
                                "message": "单帧音频超出上限",
                            },
                        )
                        cancelled = True
                        break
                    if queued_bytes + len(raw_bytes) > limits.max_queue_bytes:
                        stop_reason = "backpressure"
                        await _send_json_safe(
                            socket,
                            {
                                "type": "error",
                                "recordingId": recording_id,
                                "code": "BACKPRESSURE",
                                "message": "音频发送队列拥塞，已停止本次听写",
                            },
                        )
                        cancelled = True
                        break
                    queued_bytes += len(raw_bytes)
                    audio_queue.put_nowait(raw_bytes)
                    continue

                raw_text = msg.get("text")
                if raw_text:
                    try:
                        ctrl = json.loads(raw_text)
                    except ValueError:
                        continue
                    if not isinstance(ctrl, dict):
                        continue
                    ctrl_type = ctrl.get("type")
                    if ctrl_type == "stop":
                        stop_reason = "completed"
                        break
                    if ctrl_type == "cancel":
                        cancelled = True
                        stop_reason = "cancelled"
                        break

            # 收尾：正常 stop 等发送完毕与尾句 session.closed；cancel 立即取消
            audio_queue.put_nowait(None)
            if cancelled:
                send_task.cancel()
                recv_task.cancel()
            else:
                with contextlib.suppress(TimeoutError, Exception):
                    await asyncio.wait_for(send_task, timeout=5.0)
                with contextlib.suppress(TimeoutError, Exception):
                    await asyncio.wait_for(recv_task, timeout=5.0)

            await _send_json_safe(
                socket,
                {
                    "type": "closed",
                    "recordingId": recording_id,
                    "reason": stop_reason,
                    "finalText": "" if cancelled else tracker.finalized_text(),
                },
            )
        finally:
            send_task.cancel()
            recv_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await send_task
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await recv_task
    finally:
        with contextlib.suppress(Exception):
            await upstream_cm.__aexit__(None, None, None)
        registry.release(session_id, recording_id)
