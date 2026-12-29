"""Private, bounded speech transport. No redirects or logging of vendor payloads."""
from __future__ import annotations

import inspect
import json
import logging
import threading
from collections.abc import Callable
from typing import Any

DOUBAO_REALTIME_OFFICIAL_HOST = "openspeech.bytedance.com"
DOUBAO_REALTIME_WSS_URL = (
    f"wss://{DOUBAO_REALTIME_OFFICIAL_HOST}/api/v3/speech-to-text/realtime"
)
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


def speech_endpoint(raw: Any) -> str:
    # Exactly one complete URL is authorized to receive X-Api-Key. No port,
    # path, query, fragment, userinfo, percent escape or hostname variants.
    if not isinstance(raw, str):
        raise ValueError("豆包实时语音仅允许完整官方主机 WSS 地址")
    if raw.strip() not in ("", DOUBAO_REALTIME_WSS_URL):
        raise ValueError("豆包实时语音仅允许完整官方主机 WSS 地址")
    return DOUBAO_REALTIME_WSS_URL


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
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate_limit"
    if isinstance(status, int) and 300 <= status < 400:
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
