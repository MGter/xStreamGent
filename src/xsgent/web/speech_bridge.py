"""WebSocket 实时语音听写桥接（0045：``/ws/speech`` → 豆包实时语音识别 WSS）。

安全与资源边界：
- 密钥仅在服务端使用，绝不发回浏览器，绝不写入日志、事件或错误文本。
- 音频二进制流仅在内存转发（Base64），绝不落盘、不广播、不进会话历史或审计正文。
- 单会话最多 1 路活跃录音，强制单帧大小、录音总时长、排队字节数与空闲超时上限。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from starlette.websockets import WebSocket, WebSocketDisconnect

from xsgent.app.sources import DEEPSEEK_ASR_PROTOCOL, DOUBAO_REALTIME_PROTOCOL
from xsgent.app.speech_transport import (
    DEEPSEEK_ASR_DEFAULT_MODEL,
    DEEPSEEK_ASR_MAX_DURATION_SECONDS,
    DEEPSEEK_ASR_MAX_PCM_BYTES,
    DOUBAO_DEFAULT_MODEL,
    DOUBAO_DEFAULT_TIER,
    MAX_SPEECH_UPSTREAM_CONNECTIONS,
    SPEECH_UPSTREAM_SLOTS,
    SpeechProtocolError,
    connect_speech_upstream,
    connection_error_kind,
    decode_speech_event,
    deepseek_asr_endpoint,
    encode_pcm16_wav,
    speech_audio_event,
    speech_close_event,
    speech_create_event,
    speech_endpoint,
    speech_key,
    transcribe_deepseek_asr,
)

MAX_CONCURRENT_RECORDINGS_PER_SESSION = 1
MAX_AUDIO_FRAME_BYTES = 32 * 1024
MAX_RECORDING_SECONDS = 180.0
MAX_OUTBOUND_QUEUE_BYTES = 512 * 1024
IDLE_TIMEOUT_SECONDS = 30.0
MAX_AUDIO_BYTES = int(MAX_RECORDING_SECONDS * 16000 * 2)
MAX_CONTROL_BYTES = 1024
MAX_PENDING_SPEECH_STARTS = 8
RECORDING_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")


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
    """Bound every queue, wire message, recording, handshake and cleanup."""

    max_frame_bytes: int = MAX_AUDIO_FRAME_BYTES
    max_duration_seconds: float = MAX_RECORDING_SECONDS
    max_queue_bytes: int = MAX_OUTBOUND_QUEUE_BYTES
    idle_timeout_seconds: float = IDLE_TIMEOUT_SECONDS
    connect_timeout_seconds: float = 12.0
    tail_timeout_seconds: float = 5.0
    io_timeout_seconds: float = 5.0
    max_audio_bytes: int = MAX_AUDIO_BYTES
    max_queue_frames: int = 256
    max_transcript_chars: int = 32768
    max_upstream_events: int = 4096


@dataclass
class SpeechSessionRegistry:
    """Per-app/session bound plus a process-wide shared upstream budget."""

    max_per_session: int = MAX_CONCURRENT_RECORDINGS_PER_SESSION
    max_total: int = MAX_SPEECH_UPSTREAM_CONNECTIONS
    _active: dict[str, set[str]] = field(default_factory=dict)
    _lock: Any = field(default_factory=threading.Lock, repr=False)

    def acquire(self, session_id: str, recording_id: str) -> bool:
        with self._lock:
            bucket = self._active.get(session_id, set())
            if (
                recording_id in bucket
                or len(bucket) >= self.max_per_session
                or sum(map(len, self._active.values())) >= self.max_total
                or not SPEECH_UPSTREAM_SLOTS.acquire()
            ):
                return False
            self._active.setdefault(session_id, set()).add(recording_id)
            return True

    def release(self, session_id: str, recording_id: str) -> None:
        with self._lock:
            bucket = self._active.get(session_id)
            if not bucket or recording_id not in bucket:
                return
            bucket.remove(recording_id)
            if not bucket:
                self._active.pop(session_id, None)
            SPEECH_UPSTREAM_SLOTS.release()


def valid_recording_id(value: Any) -> bool:
    return isinstance(value, str) and bool(RECORDING_ID_RE.fullmatch(value))


def decode_speech_control(raw: Any) -> dict[str, Any]:
    """A bounded JSON object without ambiguous duplicate keys."""
    if not isinstance(raw, str) or not 1 <= len(raw) <= MAX_CONTROL_BYTES:
        raise ValueError("invalid speech control")
    if len(raw.encode("utf-8")) > MAX_CONTROL_BYTES:
        raise ValueError("invalid speech control")

    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj: dict[str, Any] = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("duplicate speech control key")
            obj[key] = value
        return obj

    data = json.loads(raw, object_pairs_hook=unique)
    if not isinstance(data, dict):
        raise ValueError("invalid speech control")
    return data


class _BridgeError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class _ClientGone(Exception):
    pass


class _RecordTimeout(Exception):
    pass


async def _send_json(socket: WebSocket, payload: dict[str, Any], timeout: float) -> None:
    try:
        async with asyncio.timeout(timeout):
            await socket.send_text(json.dumps(payload, ensure_ascii=False))
    except (TimeoutError, RuntimeError, WebSocketDisconnect, OSError) as exc:
        raise _ClientGone from exc


async def _send_json_safe(socket: WebSocket, payload: dict[str, Any], timeout: float) -> None:
    with contextlib.suppress(_ClientGone):
        await _send_json(socket, payload, timeout)


async def _cancel_tasks(*tasks: asyncio.Task[Any]) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _run_deepseek_asr_bridge(
    socket: WebSocket,
    *,
    session_id: str,
    recording_id: str,
    source_snapshot: Mapping[str, Any],
    registry: SpeechSessionRegistry,
    limits: SpeechBridgeLimits,
    http_post: Callable[..., Any] | None = None,
) -> None:
    """In-memory PCM16 capture -> WAV upload bridge for DeepSeek non-streaming ASR."""

    async def error(code: str, message: str, final_text: str = "") -> None:
        await _send_json_safe(
            socket,
            {
                "type": "error",
                "recordingId": recording_id,
                "code": code,
                "message": message,
                "finalText": final_text,
            },
            limits.io_timeout_seconds,
        )

    try:
        endpoint = deepseek_asr_endpoint(source_snapshot.get("endpoint", ""))
        api_key = speech_key(source_snapshot.get("api_key", ""))
        model = source_snapshot.get("model", DEEPSEEK_ASR_DEFAULT_MODEL)
        if model != DEEPSEEK_ASR_DEFAULT_MODEL:
            raise ValueError("invalid deepseek speech model")
    except (ValueError, UnicodeError):
        await error("INVALID_SPEECH_SOURCE", "语音来源协议、端点或字段不合法")
        return
    if not api_key:
        await error("MISSING_SPEECH_KEY", "语音来源缺少 DeepSeek API Key")
        return
    if not registry.acquire(session_id, recording_id):
        await error("CONCURRENT_RECORDING_LIMIT", "语音服务并发已满，请先停止旧录音或稍后重试")
        return

    max_duration = min(limits.max_duration_seconds, DEEPSEEK_ASR_MAX_DURATION_SECONDS)
    max_pcm_bytes = min(
        limits.max_audio_bytes,
        DEEPSEEK_ASR_MAX_PCM_BYTES,
        int(max_duration * 16000 * 2),
    )
    upload_timeout = max(limits.tail_timeout_seconds, 35.0)

    def redact(text: str) -> str:
        return text.replace(api_key, "[REDACTED]")

    pcm = bytearray()
    started = time.monotonic()
    try:
        await _send_json(
            socket,
            {
                "type": "ready",
                "recordingId": recording_id,
                "mode": "batch",
                "maxDurationSeconds": int(max_duration),
            },
            limits.io_timeout_seconds,
        )

        # Phase 1: buffer 16kHz mono PCM16 frames strictly in memory until stop/limit.
        while True:
            remaining = max_duration - (time.monotonic() - started)
            if remaining <= 0:
                raise _BridgeError("RECORDING_TIMEOUT", "录音超时，未上传音频")
            try:
                async with asyncio.timeout(min(remaining, limits.idle_timeout_seconds)):
                    msg = await socket.receive()
            except TimeoutError:
                if pcm:
                    raise _BridgeError("RECORDING_TIMEOUT", "录音超时，未上传音频") from None
                raise _BridgeError("EMPTY_RECORDING", "本次录音未收到音频") from None
            except (RuntimeError, WebSocketDisconnect, OSError) as exc:
                raise _ClientGone from exc

            if msg.get("type") == "websocket.disconnect":
                raise _ClientGone
            if msg.get("type") != "websocket.receive":
                raise _BridgeError("INVALID_CONTROL_FRAME", "非法语音控制消息")
            raw_bytes = msg.get("bytes")
            if raw_bytes is not None:
                if not isinstance(raw_bytes, bytes) or not raw_bytes or len(raw_bytes) % 2:
                    raise _BridgeError("INVALID_AUDIO_FRAME", "音频必须是非空 PCM16 对齐帧")
                if len(raw_bytes) > limits.max_frame_bytes:
                    raise _BridgeError("FRAME_TOO_LARGE", "单帧音频超出上限")
                if len(pcm) + len(raw_bytes) > max_pcm_bytes:
                    raise _BridgeError("AUDIO_TOTAL_LIMIT", "音频总量超出 120 秒上限")
                pcm.extend(raw_bytes)
                continue

            try:
                ctrl = decode_speech_control(msg.get("text"))
            except (ValueError, UnicodeError, RecursionError) as exc:
                raise _BridgeError("INVALID_CONTROL_FRAME", "非法语音控制消息") from exc
            if (
                not isinstance(ctrl, dict)
                or set(ctrl) != {"type", "recordingId"}
                or ctrl.get("recordingId") != recording_id
                or ctrl.get("type") not in ("stop", "cancel")
            ):
                raise _BridgeError("INVALID_CONTROL_FRAME", "控制消息与当前录音不匹配")
            if ctrl["type"] == "cancel":
                await _send_json_safe(
                    socket,
                    {
                        "type": "closed",
                        "recordingId": recording_id,
                        "reason": "cancelled",
                        "finalText": "",
                    },
                    limits.io_timeout_seconds,
                )
                return
            break

        if not pcm:
            raise _BridgeError("EMPTY_RECORDING", "本次录音未收到音频")

        wav_bytes = encode_pcm16_wav(bytes(pcm), sample_rate=16000)
        pcm.clear()

        # Phase 2: upload WAV while still honoring client cancel / disconnect.
        async def watch_cancel() -> str:
            while True:
                try:
                    msg = await socket.receive()
                except (RuntimeError, WebSocketDisconnect, OSError) as exc:
                    raise _ClientGone from exc
                if msg.get("type") == "websocket.disconnect":
                    raise _ClientGone
                if msg.get("type") != "websocket.receive":
                    continue
                if msg.get("bytes") is not None:
                    raise _BridgeError("INVALID_AUDIO_STATE", "当前录音状态不允许音频")
                try:
                    ctrl = decode_speech_control(msg.get("text"))
                except (ValueError, UnicodeError, RecursionError) as exc:
                    raise _BridgeError("INVALID_CONTROL_FRAME", "非法语音控制消息") from exc
                if (
                    isinstance(ctrl, dict)
                    and set(ctrl) == {"type", "recordingId"}
                    and ctrl.get("recordingId") == recording_id
                ):
                    if ctrl.get("type") == "cancel":
                        return "cancelled"
                    if ctrl.get("type") == "stop":
                        continue
                raise _BridgeError("INVALID_CONTROL_FRAME", "控制消息与当前录音不匹配")

        upload_task = asyncio.create_task(
            transcribe_deepseek_asr(
                endpoint,
                api_key,
                wav_bytes,
                timeout_seconds=upload_timeout,
                http_post=http_post,
            )
        )
        cancel_task = asyncio.create_task(watch_cancel())
        try:
            done, _ = await asyncio.wait(
                {upload_task, cancel_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_task in done:
                cancel_reason = cancel_task.result()
                await _cancel_tasks(upload_task)
                if cancel_reason == "cancelled":
                    await _send_json_safe(
                        socket,
                        {
                            "type": "closed",
                            "recordingId": recording_id,
                            "reason": "cancelled",
                            "finalText": "",
                        },
                        limits.io_timeout_seconds,
                    )
                return
            payload = upload_task.result()
        except TimeoutError as exc:
            raise _BridgeError("UPSTREAM_IO_TIMEOUT", "DeepSeek 语音识别上传或响应超时") from exc
        except SpeechProtocolError as exc:
            raise _BridgeError("UPSTREAM_PROTOCOL_ERROR", "DeepSeek 语音服务响应格式异常") from exc
        except (_BridgeError, _ClientGone):
            raise
        except Exception as exc:
            kind = connection_error_kind(exc)
            codes = {
                "auth": ("UPSTREAM_AUTH_ERROR", "语音服务鉴权失败，请检查 DeepSeek API Key"),
                "rate_limit": ("UPSTREAM_RATE_LIMIT", "语音服务限流，请稍后重试"),
                "protocol": ("UPSTREAM_PROTOCOL_ERROR", "语音服务协议异常或重定向被拒绝"),
                "network": ("UPSTREAM_IO_ERROR", "语音服务连接或上传异常"),
            }
            raise _BridgeError(*codes[kind]) from exc
        finally:
            await _cancel_tasks(upload_task, cancel_task)

        raw_text = payload.get("text", "")
        if not isinstance(raw_text, str) or len(raw_text) > limits.max_transcript_chars:
            raise _BridgeError("TRANSCRIPT_LIMIT", "转写内容不合法或超出上限")
        try:
            raw_text.encode("utf-8")
        except UnicodeError as exc:
            raise _BridgeError("UPSTREAM_PROTOCOL_ERROR", "语音服务转写字段编码不合法") from exc
        final_text = redact(raw_text)
        if final_text:
            await _send_json(
                socket,
                {
                    "type": "final",
                    "recordingId": recording_id,
                    "itemId": "deepseek-1",
                    "text": final_text,
                },
                limits.io_timeout_seconds,
            )
        await _send_json_safe(
            socket,
            {
                "type": "closed",
                "recordingId": recording_id,
                "reason": "completed",
                "finalText": final_text,
            },
            limits.io_timeout_seconds,
        )
    except _BridgeError as exc:
        await error(exc.code, exc.message)
    except _ClientGone:
        pass
    finally:
        pcm.clear()
        registry.release(session_id, recording_id)


async def run_speech_bridge(
    socket: WebSocket,
    *,
    session_id: str,
    recording_id: str,
    source_snapshot: Mapping[str, Any],
    registry: SpeechSessionRegistry,
    limits: SpeechBridgeLimits = SpeechBridgeLimits(),
    ws_connect: Callable[..., Any] | None = None,
    http_post: Callable[..., Any] | None = None,
) -> None:
    """One browser recording owns one upstream session and exactly one terminal event."""

    async def error(code: str, message: str, final_text: str = "") -> None:
        await _send_json_safe(socket, {
            "type": "error", "recordingId": recording_id, "code": code,
            "message": message, "finalText": final_text,
        }, limits.io_timeout_seconds)

    if not valid_recording_id(recording_id):
        # An invalid ID might itself contain sensitive text; never echo it.
        await _send_json_safe(socket, {
            "type": "error", "code": "INVALID_RECORDING_ID", "message": "录音 ID 不合法",
        }, limits.io_timeout_seconds)
        return
    protocol = source_snapshot.get("protocol", DOUBAO_REALTIME_PROTOCOL)
    if protocol == DEEPSEEK_ASR_PROTOCOL:
        await _run_deepseek_asr_bridge(
            socket,
            session_id=session_id,
            recording_id=recording_id,
            source_snapshot=source_snapshot,
            registry=registry,
            limits=limits,
            http_post=http_post,
        )
        return
    try:
        if protocol != DOUBAO_REALTIME_PROTOCOL:
            raise ValueError("invalid speech protocol")
        # Persisted source normally resolves to the exact official URL. Repeat
        # validation here before any credential is passed to a connector.
        endpoint = speech_endpoint(source_snapshot.get("endpoint", ""))
        api_key = speech_key(source_snapshot.get("api_key", ""))
        model = source_snapshot.get("model", DOUBAO_DEFAULT_MODEL)
        create_frame = speech_create_event(model, source_snapshot.get("tier", DOUBAO_DEFAULT_TIER))
    except (ValueError, UnicodeError):
        await error("INVALID_SPEECH_SOURCE", "语音来源协议、端点或字段不合法")
        return
    if not api_key:
        await error("MISSING_SPEECH_KEY", "语音来源缺少 API Key")
        return
    if not registry.acquire(session_id, recording_id):
        await error("CONCURRENT_RECORDING_LIMIT", "语音服务并发已满，请先停止旧录音或稍后重试")
        return

    tracker = TranscriptTracker()
    audio_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
    ready = asyncio.Event()
    closing = asyncio.Event()
    stop_at: float | None = None
    queued_bytes = 0
    queued_frames = 0
    audio_bytes = 0
    started = time.monotonic()

    def redact(text: str) -> str:
        # Provider error messages are never passed through at all. Also guard
        # malicious transcripts against direct reflection of the exact key.
        return text.replace(api_key, "[REDACTED]")

    def final_text() -> str:
        return redact(tracker.finalized_text())

    async def closed(reason: str) -> None:
        await _send_json_safe(socket, {
            "type": "closed", "recordingId": recording_id, "reason": reason,
            "finalText": "" if reason == "cancelled" else final_text(),
        }, limits.io_timeout_seconds)

    async def client_reader() -> str:
        nonlocal stop_at, queued_bytes, queued_frames, audio_bytes
        while True:
            now = time.monotonic()
            remaining = (
                limits.max_duration_seconds - (now - started) if stop_at is None
                else limits.tail_timeout_seconds - (now - stop_at)
            )
            if remaining <= 0:
                if stop_at is not None:
                    raise _BridgeError("UPSTREAM_CLOSE_TIMEOUT", "等待语音服务关闭超时")
                raise _RecordTimeout
            try:
                async with asyncio.timeout(min(remaining, limits.idle_timeout_seconds)):
                    msg = await socket.receive()
            except TimeoutError as exc:
                if stop_at is not None:
                    raise _BridgeError("UPSTREAM_CLOSE_TIMEOUT", "等待语音服务关闭超时") from exc
                raise _RecordTimeout from exc
            except (RuntimeError, WebSocketDisconnect, OSError) as exc:
                raise _ClientGone from exc

            if msg.get("type") == "websocket.disconnect":
                raise _ClientGone
            if msg.get("type") != "websocket.receive":
                raise _BridgeError("INVALID_CONTROL_FRAME", "非法语音控制消息")
            raw_bytes = msg.get("bytes")
            if raw_bytes is not None:
                if not ready.is_set() or stop_at is not None:
                    raise _BridgeError("INVALID_AUDIO_STATE", "当前录音状态不允许音频")
                if not isinstance(raw_bytes, bytes) or not raw_bytes or len(raw_bytes) % 2:
                    raise _BridgeError("INVALID_AUDIO_FRAME", "音频必须是非空 PCM16 对齐帧")
                if len(raw_bytes) > limits.max_frame_bytes:
                    raise _BridgeError("FRAME_TOO_LARGE", "单帧音频超出上限")
                audio_bytes += len(raw_bytes)
                if audio_bytes > min(
                    limits.max_audio_bytes, int(limits.max_duration_seconds * 16000 * 2),
                ):
                    raise _BridgeError("AUDIO_TOTAL_LIMIT", "音频总量超出录音上限")
                if (
                    queued_bytes + len(raw_bytes) > limits.max_queue_bytes
                    or queued_frames >= limits.max_queue_frames
                ):
                    raise _BridgeError("BACKPRESSURE", "音频发送队列拥塞，已停止本次听写")
                queued_bytes += len(raw_bytes)
                queued_frames += 1
                audio_queue.put_nowait(raw_bytes)
                continue

            raw_text = msg.get("text")
            try:
                ctrl = decode_speech_control(raw_text)
            except (ValueError, UnicodeError, RecursionError) as exc:
                raise _BridgeError("INVALID_CONTROL_FRAME", "非法语音控制消息") from exc
            if (
                not isinstance(ctrl, dict)
                or set(ctrl) != {"type", "recordingId"}
                or ctrl.get("recordingId") != recording_id
                or ctrl.get("type") not in ("stop", "cancel")
            ):
                raise _BridgeError("INVALID_CONTROL_FRAME", "控制消息与当前录音不匹配")
            if ctrl["type"] == "cancel":
                return "cancelled"
            if stop_at is not None:
                continue  # duplicate stop idempotent; no repeated session.close
            if not ready.is_set():
                raise _BridgeError("INVALID_AUDIO_STATE", "语音服务尚未就绪")
            if audio_bytes == 0:
                raise _BridgeError("EMPTY_RECORDING", "本次录音未收到音频")
            stop_at = time.monotonic()
            audio_queue.put_nowait(None)
            # Continue to observe disconnect/cancel while waiting for tail text.

    async def upstream_worker() -> str:
        nonlocal queued_bytes, queued_frames
        try:
            # Bound cancellation during __aenter__, handshake and initial send.
            async with contextlib.AsyncExitStack() as stack:
                async with asyncio.timeout(limits.connect_timeout_seconds):
                    upstream = await stack.enter_async_context(connect_speech_upstream(
                        endpoint, api_key, timeout_seconds=limits.connect_timeout_seconds,
                        ws_connect=ws_connect,
                    ))
                    await upstream.send(create_frame)
                    first = decode_speech_event(await upstream.recv())
                    if first["type"] != "session.created":
                        raise SpeechProtocolError("语音服务未正常建立会话")

                ready.set()
                await _send_json(
                    socket, {"type": "ready", "recordingId": recording_id},
                    limits.io_timeout_seconds,
                )

                async def send_audio() -> None:
                    nonlocal queued_bytes, queued_frames
                    while True:
                        chunk = await audio_queue.get()
                        if chunk is None:
                            closing.set()
                            async with asyncio.timeout(limits.io_timeout_seconds):
                                await upstream.send(speech_close_event())
                            return
                        # In-flight bytes count until send actually completes.
                        async with asyncio.timeout(limits.io_timeout_seconds):
                            await upstream.send(speech_audio_event(chunk))
                        queued_bytes -= len(chunk)
                        queued_frames -= 1

                async def receive_text() -> None:
                    for _ in range(limits.max_upstream_events):
                        # Conservative no-response ceiling even if the browser
                        # keeps sending PCM. Long silent periods may terminate;
                        # already finalized text remains recoverable manually.
                        try:
                            async with asyncio.timeout(limits.idle_timeout_seconds):
                                raw_event = await upstream.recv()
                        except TimeoutError as exc:
                            raise _BridgeError(
                                "UPSTREAM_IDLE_TIMEOUT", "语音服务长时间无响应",
                            ) from exc
                        evt = decode_speech_event(raw_event)
                        evt_type = evt["type"]
                        if evt_type == "session.closed":
                            if not closing.is_set():
                                raise SpeechProtocolError("语音服务提前关闭会话")
                            return
                        if evt_type in ("error", "session.failed"):
                            raise _BridgeError("UPSTREAM_ERROR", "语音服务返回识别异常")
                        if evt_type not in (
                            "conversation.item.input_audio_transcription.partial",
                            "conversation.item.input_audio_transcription.completed",
                        ):
                            continue
                        final = evt_type.endswith(".completed")
                        item_id = evt.get("item_id")
                        raw = evt.get("transcript" if final else "partial_transcript")
                        if (
                            not isinstance(item_id, str) or not _ITEM_ID_RE.fullmatch(item_id)
                            or api_key in item_id
                            or not isinstance(raw, str)
                            or len(raw) > limits.max_transcript_chars
                        ):
                            raise SpeechProtocolError("语音服务转写字段不合法")
                        try:
                            raw.encode("utf-8")
                        except UnicodeError as exc:
                            raise SpeechProtocolError("语音服务转写字段编码不合法") from exc
                        value = redact(raw)
                        applied = tracker.apply_final(item_id, value) if final else (
                            tracker.apply_partial(item_id, value)
                        )
                        if len(tracker.preview_text()) > limits.max_transcript_chars:
                            raise _BridgeError("TRANSCRIPT_LIMIT", "转写内容超出上限")
                        if applied:
                            await _send_json(socket, {
                                "type": "final" if final else "partial",
                                "recordingId": recording_id, "itemId": item_id, "text": value,
                            }, limits.io_timeout_seconds)
                    raise _BridgeError("UPSTREAM_EVENT_LIMIT", "语音服务消息数量超出上限")

                send_task = asyncio.create_task(send_audio())
                recv_task = asyncio.create_task(receive_text())
                try:
                    await asyncio.wait({send_task, recv_task}, return_when=asyncio.FIRST_COMPLETED)
                    # Both send success and real session.closed are required.
                    # A failing or premature recv cancels the sender immediately.
                    for task in (send_task, recv_task):
                        if task.done():
                            task.result()
                    async with asyncio.timeout(limits.tail_timeout_seconds):
                        await asyncio.gather(send_task, recv_task)
                finally:
                    await _cancel_tasks(send_task, recv_task)
                return "completed"
        except TimeoutError as exc:
            code = "UPSTREAM_IO_TIMEOUT" if ready.is_set() else "UPSTREAM_CONNECT_TIMEOUT"
            raise _BridgeError(code, "连接、传输或关闭语音服务超时") from exc
        except SpeechProtocolError as exc:
            raise _BridgeError("UPSTREAM_PROTOCOL_ERROR", "语音服务消息或关闭顺序异常") from exc
        except (_BridgeError, _ClientGone):
            raise
        except Exception as exc:
            kind = connection_error_kind(exc)
            codes = {
                "auth": ("UPSTREAM_AUTH_ERROR", "语音服务鉴权失败，请检查豆包语音 API Key"),
                "rate_limit": ("UPSTREAM_RATE_LIMIT", "语音服务限流，请稍后重试"),
                "protocol": ("UPSTREAM_PROTOCOL_ERROR", "语音服务协议异常或重定向被拒绝"),
                "network": (
                    "UPSTREAM_IO_ERROR" if ready.is_set() else "UPSTREAM_CONNECT_ERROR",
                    "语音服务连接或传输异常",
                ),
            }
            raise _BridgeError(*codes[kind]) from exc

    reader_task = asyncio.create_task(client_reader())
    worker_task = asyncio.create_task(upstream_worker())
    try:
        done, _ = await asyncio.wait(
            {reader_task, worker_task}, return_when=asyncio.FIRST_COMPLETED,
        )
        terminal_error: _BridgeError | None = None
        reason: str | None = None
        try:
            # Cancellation/disconnect wins if they race with normal tail closure.
            reason = reader_task.result() if reader_task in done else worker_task.result()
        except _BridgeError as exc:
            terminal_error = exc
        except _ClientGone:
            pass
        except _RecordTimeout:
            reason = "timeout"
        finally:
            await _cancel_tasks(reader_task, worker_task)
        if terminal_error is not None:
            await error(terminal_error.code, terminal_error.message, final_text())
        elif reason is not None:
            await closed(reason)
    finally:
        try:
            await _cancel_tasks(reader_task, worker_task)
        finally:
            # Even cancelled __aenter__, send, recv, tail, or cleanup cannot
            # orphan the process-wide or per-session admission slot.
            registry.release(session_id, recording_id)
