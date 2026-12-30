"""Private, bounded speech transport. No redirects or logging of vendor payloads."""
from __future__ import annotations

import base64
import inspect
import json
import logging
import struct
import threading
import uuid
from collections.abc import Callable
from typing import Any

DOUBAO_REALTIME_OFFICIAL_HOST = "openspeech.bytedance.com"
DOUBAO_REALTIME_WSS_URL = (
    f"wss://{DOUBAO_REALTIME_OFFICIAL_HOST}/api/v3/speech-to-text/realtime"
)
DOUBAO_DEFAULT_MODEL = "seed-asr-realtime-2.0"
DOUBAO_DEFAULT_TIER = "medium"
DOUBAO_DELAY_BY_TIER = {"fast": "low", "medium": "medium", "accurate": "high"}

DEEPSEEK_ASR_OFFICIAL_HOST = "api.deepseek.com"
DEEPSEEK_ASR_URL = f"https://{DEEPSEEK_ASR_OFFICIAL_HOST}/v1/tools/asr"
DEEPSEEK_ASR_DEFAULT_MODEL = "deepseek-asr"
DEEPSEEK_ASR_MAX_DURATION_SECONDS = 120.0
DEEPSEEK_ASR_MAX_PCM_BYTES = int(DEEPSEEK_ASR_MAX_DURATION_SECONDS * 16000 * 2)
DEEPSEEK_ASR_MAX_FILE_BYTES = 8 * 1024 * 1024

MAX_SPEECH_UPSTREAM_CONNECTIONS = 8
MAX_SPEECH_UPSTREAM_MESSAGE_BYTES = 128 * 1024
_MAX_SPEECH_KEY_BYTES = 4096


class SpeechSlots:
    """Nonblocking, thread-safe admission budget, including concurrent RPC probes."""

    def __init__(self, limit: int):
        self._slots = threading.BoundedSemaphore(limit)

    def acquire(self) -> bool:
        return self._slots.acquire(blocking=False)

    def release(self) -> None:
        self._slots.release()


SPEECH_UPSTREAM_SLOTS = SpeechSlots(MAX_SPEECH_UPSTREAM_CONNECTIONS)


def speech_create_event(model: Any = DOUBAO_DEFAULT_MODEL, tier: Any = DOUBAO_DEFAULT_TIER) -> str:
    """Encode the documented Doubao Realtime transcription session shape.

    The provider fixes this model; the stored fast/medium/accurate labels are
    mapped to the wire's low/medium/high delay values.
    """
    if (model != DOUBAO_DEFAULT_MODEL or not isinstance(tier, str)
            or tier not in DOUBAO_DELAY_BY_TIER):
        raise ValueError("不支持的豆包实时语音模型或识别档位")
    return json.dumps({
        "type": "session.create",
        "event_id": uuid.uuid4().hex,
        "session": {
            "type": "transcription",
            "audio": {"input": {
                "format": {"type": "pcm", "rate": 16000},
                "transcription": {"model": model, "delay": DOUBAO_DELAY_BY_TIER[tier]},
                "turn_detection": {"type": "server_vad", "silence_duration_ms": 800},
            }},
        },
    })


def speech_audio_event(chunk: bytes) -> str:
    return json.dumps({
        "type": "input_audio_buffer.append",
        "event_id": uuid.uuid4().hex,
        "audio": base64.b64encode(chunk).decode("ascii"),
    })


def speech_close_event() -> str:
    return json.dumps({"type": "session.close", "event_id": uuid.uuid4().hex})


def speech_endpoint(raw: Any) -> str:
    # Exactly one complete URL is authorized to receive X-Api-Key. No port,
    # path, query, fragment, userinfo, percent escape or hostname variants.
    if not isinstance(raw, str):
        raise ValueError("豆包实时语音仅允许完整官方主机 WSS 地址")
    if raw.strip() not in ("", DOUBAO_REALTIME_WSS_URL):
        raise ValueError("豆包实时语音仅允许完整官方主机 WSS 地址")
    return DOUBAO_REALTIME_WSS_URL


def deepseek_asr_endpoint(raw: Any) -> str:
    # Exactly one complete URL is authorized to receive the DeepSeek Bearer key.
    if not isinstance(raw, str):
        raise ValueError("DeepSeek 语音识别仅允许完整官方 HTTPS 地址")
    if raw.strip() not in ("", DEEPSEEK_ASR_URL):
        raise ValueError("DeepSeek 语音识别仅允许完整官方 HTTPS 地址")
    return DEEPSEEK_ASR_URL


def encode_pcm16_wav(pcm_bytes: bytes, *, sample_rate: int = 16000) -> bytes:
    """Wrap mono 16-bit signed little-endian PCM bytes in a standard 44-byte WAV header."""
    if not isinstance(pcm_bytes, (bytes, bytearray)) or len(pcm_bytes) % 2:
        raise ValueError("音频必须为 16-bit PCM 对齐字节")
    data_size = len(pcm_bytes)
    if data_size + 44 > DEEPSEEK_ASR_MAX_FILE_BYTES:
        raise ValueError("WAV 音频超出 DeepSeek 8 MiB 上限")
    channels = 1
    bits_per_sample = 16
    byte_rate = sample_rate * channels * (bits_per_sample // 8)
    block_align = channels * (bits_per_sample // 8)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
        b"data",
        data_size,
    )
    return header + bytes(pcm_bytes)


def encode_deepseek_asr_multipart(wav_bytes: bytes) -> tuple[str, bytes]:
    """Encode a single-file multipart/form-data payload for DeepSeek ASR."""
    boundary = f"----xsgent-asr-{uuid.uuid4().hex}"
    head = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="speech.wav"\r\n'
        "Content-Type: audio/wav\r\n\r\n"
    ).encode("ascii")
    tail = f"\r\n--{boundary}--\r\n".encode("ascii")
    return f"multipart/form-data; boundary={boundary}", head + wav_bytes + tail


def decode_deepseek_asr_response(raw: bytes) -> dict[str, Any]:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_SPEECH_UPSTREAM_MESSAGE_BYTES:
        raise SpeechProtocolError("语音服务响应超出上限")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise SpeechProtocolError("语音服务响应格式异常") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
        raise SpeechProtocolError("语音服务响应缺少 text 字段")
    return payload


class SpeechHttpStatusError(RuntimeError):
    """Non-2xx HTTP response from a bounded speech endpoint (body never echoed)."""

    def __init__(self, status_code: int):
        super().__init__(f"speech upstream status {status_code}")
        self.status_code = status_code


def speech_key(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("语音密钥格式不合法")
    key = raw.strip()
    if not key:
        return ""
    # Header values must not include user-controlled separators, control
    # characters or oversized fields. Keys are opaque printable ASCII.
    if len(key) > _MAX_SPEECH_KEY_BYTES or any(not 33 <= ord(char) <= 126 for char in key):
        raise ValueError("语音密钥格式不合法")
    return key


class SpeechProtocolError(RuntimeError):
    """The bounded provider response does not match the speech wire contract."""


def decode_speech_event(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str) or len(raw) > MAX_SPEECH_UPSTREAM_MESSAGE_BYTES:
        raise SpeechProtocolError("语音服务消息格式异常")
    try:
        if len(raw.encode("utf-8")) > MAX_SPEECH_UPSTREAM_MESSAGE_BYTES:
            raise SpeechProtocolError("语音服务消息超出上限")
        event = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise SpeechProtocolError("语音服务消息格式异常") from exc
    if (
        not isinstance(event, dict)
        or not isinstance(event.get("type"), str)
        or not 1 <= len(event["type"]) <= 128
    ):
        raise SpeechProtocolError("语音服务消息格式异常")
    return event


def connection_error_kind(exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate_limit"
    if isinstance(status, int) and 300 <= status < 400:
        return "protocol"
    if isinstance(status, int) and 400 <= status < 600:
        return "protocol"
    if isinstance(exc, SpeechProtocolError):
        return "protocol"
    return "network"


def _quiet_wire_logger() -> logging.Logger:
    # Even debug logging MUST NOT include request headers or audio/transcripts.
    logger = logging.Logger("xsgent.private_speech_wire", logging.CRITICAL + 1)
    logger.disabled = True
    logger.propagate = False
    return logger


def connect_speech_upstream(
    endpoint: str,
    api_key: str,
    *,
    timeout_seconds: float,
    ws_connect: Callable[..., Any] | None = None,
) -> Any:
    """Return a bounded async context manager for the exact official WSS URL.

    The injected connector is only for tests; all production connections use
    the same redirect policy for both draft probes and live dictation.
    """
    endpoint = speech_endpoint(endpoint)
    api_key = speech_key(api_key)
    if not api_key:
        raise ValueError("缺少语音密钥")
    options: dict[str, Any] = dict(
        additional_headers={"X-Api-Key": api_key},
        open_timeout=timeout_seconds,
        close_timeout=2.0,
        max_size=MAX_SPEECH_UPSTREAM_MESSAGE_BYTES,
        max_queue=8,
        compression=None,
        logger=_quiet_wire_logger(),
    )
    if ws_connect is None:
        from websockets.asyncio.client import connect

        if not callable(getattr(connect, "process_redirect", None)):
            raise RuntimeError("语音连接器不支持安全重定向控制")

        class NoRedirectSpeechConnect(connect):
            def process_redirect(self, exc: Exception) -> Exception:
                # websockets otherwise strips only known auth headers; a
                # provider-specific X-Api-Key could survive a cross-origin hop.
                # Returning the original exception prevents every redirect.
                return exc

        if "proxy" in inspect.signature(connect).parameters:
            options["proxy"] = None
        ws_connect = NoRedirectSpeechConnect
    return ws_connect(endpoint, **options)


async def transcribe_deepseek_asr(
    endpoint: str,
    api_key: str,
    wav_bytes: bytes,
    *,
    timeout_seconds: float,
    http_post: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Upload a bounded WAV buffer to DeepSeek's official ASR tool endpoint.

    No redirects, no disk writes, bounded response read, and zero payload logging.
    """
    import asyncio

    url = deepseek_asr_endpoint(endpoint)
    key = speech_key(api_key)
    if not key:
        raise ValueError("缺少语音密钥")
    if not isinstance(wav_bytes, (bytes, bytearray)) or not wav_bytes:
        raise ValueError("缺少待上传音频")
    if len(wav_bytes) > DEEPSEEK_ASR_MAX_FILE_BYTES:
        raise ValueError("WAV 音频超出 DeepSeek 8 MiB 上限")
    content_type, body = encode_deepseek_asr_multipart(bytes(wav_bytes))
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": content_type,
        "Accept": "application/json",
    }
    if http_post is not None:
        res = http_post(url, headers=headers, body=body, timeout=timeout_seconds)
        if inspect.isawaitable(res):
            status, raw = await res
        else:
            status, raw = res
    else:
        import httpx2

        async with asyncio.timeout(timeout_seconds):
            async with (
                httpx2.AsyncClient(
                    follow_redirects=False,
                    timeout=httpx2.Timeout(timeout_seconds),
                ) as client,
                client.stream("POST", url, headers=headers, content=body) as response,
            ):
                status = response.status_code
                if not 200 <= status < 300:
                    raise SpeechHttpStatusError(status)
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > MAX_SPEECH_UPSTREAM_MESSAGE_BYTES:
                        raise SpeechProtocolError("语音服务响应超出上限")
                    content.extend(chunk)
                raw = bytes(content)
    if not 200 <= status < 300:
        raise SpeechHttpStatusError(status)
    return decode_deepseek_asr_response(raw)
