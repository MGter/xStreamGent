"""Security and lifecycle proofs for 0045. Every vendor connection here is mocked."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from starlette.websockets import WebSocket
from websockets.asyncio.client import connect
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from xsgent.app.sources import (
    DOUBAO_REALTIME_WSS_URL,
    resolve_active_speech_source,
    validate_speech_sources,
)
from xsgent.app.sources import test_speech_source as probe
from xsgent.app.speech_transport import MAX_SPEECH_UPSTREAM_CONNECTIONS
from xsgent.config import ConfigError, load_speech_sources_store, speech_sources_store_path
from xsgent.web.speech_bridge import SpeechBridgeLimits, SpeechSessionRegistry, run_speech_bridge

_SECRET = "private-speech-key-should-not-echo"
_SOURCE = {"endpoint": DOUBAO_REALTIME_WSS_URL, "api_key": _SECRET}
_LIMITS = SpeechBridgeLimits(
    max_frame_bytes=32, max_queue_bytes=64, max_audio_bytes=64,
    max_duration_seconds=1, idle_timeout_seconds=0.2, connect_timeout_seconds=0.1,
    tail_timeout_seconds=0.075, io_timeout_seconds=0.1,
)


class Browser:
    def __init__(self) -> None:
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.ready = asyncio.Event()

    async def receive(self) -> dict[str, Any]:
        return await self.inbox.get()

    async def send_text(self, data: str) -> None:
        payload = json.loads(data)
        self.sent.append(payload)
        if payload["type"] == "ready":
            self.ready.set()

    def binary(self, data: bytes) -> None:
        self.inbox.put_nowait({"type": "websocket.receive", "bytes": data})

    def control(self, kind: str, rid: str = "rec-1") -> None:
        self.inbox.put_nowait({
            "type": "websocket.receive",
            "text": json.dumps({"type": kind, "recordingId": rid}),
        })


class Upstream:
    def __init__(self, *, close: bool = True, send_fail: bool = False) -> None:
        self.inbox: asyncio.Queue[Any] = asyncio.Queue()
        self.inbox.put_nowait({"type": "session.created"})
        self.sent: list[dict[str, Any]] = []
        self.close = close
        self.send_fail = send_fail
        self.exited = asyncio.Event()

    async def send(self, data: str) -> None:
        msg = json.loads(data)
        # Independently validate the vendor's documented nested contract.
        assert isinstance(msg.get("event_id"), str) and msg["event_id"]
        assert all(old["event_id"] != msg["event_id"] for old in self.sent)
        if msg["type"] == "session.create":
            assert set(msg) == {"type", "event_id", "session"}
            session = msg["session"]
            assert session["type"] == "transcription"
            inp = session["audio"]["input"]
            assert inp["format"] == {"type": "pcm", "rate": 16000}
            assert inp["transcription"]["model"] == "seed-asr-realtime-2.0"
            assert inp["transcription"]["delay"] in ("low", "medium", "high")
            assert inp["turn_detection"] == {"type": "server_vad", "silence_duration_ms": 800}
        self.sent.append(msg)
        if msg["type"] == "input_audio_buffer.append" and self.send_fail:
            raise RuntimeError(_SECRET)
        if msg["type"] == "session.close" and self.close:
            self.inbox.put_nowait({
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "sentence", "transcript": f"hello {_SECRET}",
            })
            self.inbox.put_nowait({"type": "session.closed"})

    async def recv(self) -> str:
        event = await self.inbox.get()
        if isinstance(event, Exception):
            raise event
        return json.dumps(event)

    @asynccontextmanager
    async def connector(self, *args: Any, **kwargs: Any) -> AsyncIterator[Upstream]:
        del args, kwargs
        try:
            yield self
        finally:
            self.exited.set()


def _run(
    browser: Browser, upstream: Upstream, registry: SpeechSessionRegistry,
    limits: SpeechBridgeLimits = _LIMITS,
) -> asyncio.Task[None]:
    return asyncio.create_task(run_speech_bridge(
        cast(WebSocket, browser), session_id="session", recording_id="rec-1",
        source_snapshot=_SOURCE, registry=registry, limits=limits,
        ws_connect=upstream.connector,
    ))


def _terminal(browser: Browser) -> dict[str, Any]:
    terminal = [msg for msg in browser.sent if msg["type"] in ("closed", "error")]
    assert len(terminal) == 1, browser.sent
    assert _SECRET not in json.dumps(browser.sent)
    return terminal[0]


@pytest.mark.parametrize("endpoint", [
    "wss://evil.example.test/api/v3/speech-to-text/realtime",
    "wss://user@openspeech.bytedance.com/api/v3/speech-to-text/realtime",
    "wss://openspeech.bytedance.com:443/api/v3/speech-to-text/realtime",
    "wss://openspeech.bytedance.com/wrong",
    DOUBAO_REALTIME_WSS_URL + "?foo=bar",
    DOUBAO_REALTIME_WSS_URL + "#fragment",
    DOUBAO_REALTIME_WSS_URL + "/",
])
async def test_invalid_full_url_never_hands_credentials_to_connector(endpoint: str) -> None:
    attempted = False

    def forbidden(*args: Any, **kwargs: Any):
        nonlocal attempted
        attempted = True
        raise AssertionError("invalid URL must never reach connector")

    draft = {"protocol": "doubao-asr-realtime", "endpoint": endpoint, "apiKey": _SECRET}
    result = await probe(draft, ws_connect=forbidden)
    assert not result.ok and result.error_kind == "protocol"
    browser = Browser()
    await run_speech_bridge(
        cast(WebSocket, browser), session_id="s", recording_id="r",
        source_snapshot={**_SOURCE, "endpoint": endpoint},
        registry=SpeechSessionRegistry(), ws_connect=forbidden,
    )
    assert browser.sent[0]["code"] == "INVALID_SPEECH_SOURCE"
    assert not attempted
    store = {
        "schema_version": 1, "enabled": True, "default_source_id": "sp",
        "sources": [{
            "id": "sp", "name": "test", "protocol": "doubao-asr-realtime",
            "api_key": _SECRET, "endpoint": endpoint,
        }],
    }
    assert resolve_active_speech_source(store) is None


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_real_connector_redirect_never_retries_or_reflects_header(
    monkeypatch: pytest.MonkeyPatch, status: int,
) -> None:
    attempts: list[str] = []
    aborted: list[bool] = []

    class RedirectHandshake:
        transport = SimpleNamespace(abort=lambda: aborted.append(True))

        async def handshake(self, additional_headers: Any, *_: Any) -> None:
            assert additional_headers["X-Api-Key"] == _SECRET
            raise InvalidStatus(Response(
                status, "redirect", Headers({"Location": "wss://evil.example.test/redirect"}),
                _SECRET.encode(),
            ))

    async def open_tcp_connection(self: Any) -> Any:
        attempts.append(self.uri)
        assert self.logger.disabled
        return RedirectHandshake()

    monkeypatch.setattr(connect, "open_tcp_connection", open_tcp_connection)
    result = await probe({"apiKey": _SECRET})
    assert not result.ok and result.error_kind == "protocol"
    assert attempts == [DOUBAO_REALTIME_WSS_URL]
    assert aborted == [True]
    assert _SECRET not in json.dumps(result.payload())


async def test_normal_stop_requires_ack_and_redacts_transcript() -> None:
    browser, upstream, registry = Browser(), Upstream(), SpeechSessionRegistry()
    task = _run(browser, upstream, registry)
    await asyncio.wait_for(browser.ready.wait(), 1)
    browser.binary(b"\0" * 8)
    browser.control("stop")
    browser.control("stop")  # idempotent; only one upstream session.close
    await asyncio.wait_for(task, 1)
    result = _terminal(browser)
    assert result["type"] == "closed" and result["reason"] == "completed"
    assert result["finalText"] == "hello [REDACTED]"
    assert [m["type"] for m in upstream.sent] == [
        "session.create", "input_audio_buffer.append", "session.close",
    ]
    assert upstream.exited.is_set() and not registry._active


@pytest.mark.parametrize(
    "case", ["early_close", "upstream_error", "session_failed", "recv_failure", "send_failure"]
)
async def test_upstream_fault_stops_idle_browser_without_completed(case: str) -> None:
    browser = Browser()
    upstream = Upstream(send_fail=case == "send_failure")
    registry = SpeechSessionRegistry()
    task = _run(browser, upstream, registry)
    await asyncio.wait_for(browser.ready.wait(), 1)
    if case == "early_close":
        upstream.inbox.put_nowait({"type": "session.closed"})
    elif case == "upstream_error":
        upstream.inbox.put_nowait({"type": "error", "message": _SECRET})
    elif case == "session_failed":
        upstream.inbox.put_nowait({"type": "session.failed", "error": {"message": _SECRET}})
    elif case == "recv_failure":
        upstream.inbox.put_nowait(RuntimeError(_SECRET))
    else:
        browser.binary(b"\0" * 8)
    await asyncio.wait_for(task, 1)
    assert _terminal(browser)["type"] == "error"
    assert upstream.exited.is_set() and not registry._active


@pytest.mark.parametrize("case,expected", [
    ("zero", "INVALID_AUDIO_FRAME"), ("odd", "INVALID_AUDIO_FRAME"),
    ("oversize", "FRAME_TOO_LARGE"), ("wrong-id", "INVALID_CONTROL_FRAME"),
    ("missing-id", "INVALID_CONTROL_FRAME"), ("duplicate-id", "INVALID_CONTROL_FRAME"),
    ("empty-stop", "EMPTY_RECORDING"), ("audio-total", "AUDIO_TOTAL_LIMIT"),
    ("no-close-ack", "UPSTREAM_CLOSE_TIMEOUT"),
])
async def test_strict_frames_and_tail_timeout(case: str, expected: str) -> None:
    browser, upstream, registry = Browser(), Upstream(close=False), SpeechSessionRegistry()
    task = _run(browser, upstream, registry)
    await asyncio.wait_for(browser.ready.wait(), 1)
    if case == "zero":
        browser.binary(b"")
    elif case == "odd":
        browser.binary(b"\0")
    elif case == "oversize":
        browser.binary(b"\0" * 34)
    elif case == "wrong-id":
        browser.control("stop", "another-recording")
    elif case in ("missing-id", "duplicate-id"):
        browser.inbox.put_nowait({
            "type": "websocket.receive",
            "text": '{"type":"stop"}' if case == "missing-id" else (
                '{"type":"stop","recordingId":"wrong","recordingId":"rec-1"}'
            ),
        })
    elif case == "empty-stop":
        browser.control("stop")
    elif case == "audio-total":
        # Let the sender drain so the specific total rather than queue bound fires.
        for _ in range(3):
            browser.binary(b"\0" * 32)
            await asyncio.sleep(0.002)
    else:
        browser.binary(b"\0" * 8)
        browser.control("stop")
    await asyncio.wait_for(task, 1)
    result = _terminal(browser)
    assert result["type"] == "error" and result["code"] == expected
    assert upstream.exited.is_set() and not registry._active


@pytest.mark.parametrize("client_cancel", [True, False])
async def test_cancel_or_disconnect_during_connect_releases_slots(client_cancel: bool) -> None:
    entered, exited = asyncio.Event(), asyncio.Event()
    browser, registry = Browser(), SpeechSessionRegistry()

    @asynccontextmanager
    async def delayed(*args: Any, **kwargs: Any):
        try:
            entered.set()
            await asyncio.Event().wait()
            yield None
        finally:
            exited.set()

    task = asyncio.create_task(run_speech_bridge(
        cast(WebSocket, browser), session_id="s", recording_id="rec-1",
        source_snapshot=_SOURCE, registry=registry, ws_connect=delayed,
    ))
    await asyncio.wait_for(entered.wait(), 1)
    if client_cancel:
        browser.control("cancel")
    else:
        browser.inbox.put_nowait({"type": "websocket.disconnect"})
    await asyncio.wait_for(task, 1)
    assert exited.is_set() and not registry._active
    if client_cancel:
        assert _terminal(browser)["reason"] == "cancelled"
    else:
        assert not browser.sent
    assert registry.acquire("s", "next")
    registry.release("s", "next")


async def test_global_probe_and_bridge_budget_cancelled_acquire() -> None:
    entered, exited = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def delayed(*args: Any, **kwargs: Any):
        try:
            entered.set()
            await asyncio.Event().wait()
            yield None
        finally:
            exited.set()

    registry = SpeechSessionRegistry()
    for i in range(MAX_SPEECH_UPSTREAM_CONNECTIONS - 1):
        assert registry.acquire(f"s-{i}", f"r-{i}")
    task = asyncio.create_task(probe({"apiKey": _SECRET}, ws_connect=delayed))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert not registry.acquire("overflow", "r-overflow")
        second = await probe({"apiKey": _SECRET}, ws_connect=delayed)
        assert not second.ok and second.error_kind == "rate_limit"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert exited.is_set()
        assert registry.acquire("after", "new")
        registry.release("after", "new")
    finally:
        for i in range(MAX_SPEECH_UPSTREAM_CONNECTIONS - 1):
            registry.release(f"s-{i}", f"r-{i}")
        if not task.done():
            task.cancel()


def test_existing_corrupt_store_is_not_a_new_empty_store(tmp_path: Path) -> None:
    del tmp_path
    path = speech_sources_store_path()
    assert load_speech_sources_store()["enabled"] is False
    malformed = '{"schema_version":99,"sources":[],"enabled":false,"default_source_id":""}'
    path.write_text(malformed, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_speech_sources_store()
    assert path.read_text(encoding="utf-8") == malformed
    with pytest.raises(ValueError):
        validate_speech_sources({"enabled": False}, json.loads(malformed))
    with pytest.raises(ValueError):
        validate_speech_sources({"sources": [{}] * 33})



async def test_continuous_audio_does_not_mask_upstream_idle_timeout() -> None:
    browser, upstream, registry = Browser(), Upstream(close=False), SpeechSessionRegistry()
    task = _run(browser, upstream, registry)
    await asyncio.wait_for(browser.ready.wait(), 1)
    for _ in range(6):
        if task.done():
            break
        browser.binary(b"\0" * 4)
        await asyncio.sleep(0.05)
    await asyncio.wait_for(task, 1)
    assert _terminal(browser)["code"] == "UPSTREAM_IDLE_TIMEOUT"
    assert upstream.exited.is_set() and not registry._active


async def test_sample_probe_only_uploads_fixed_pcm_and_never_echoes_error() -> None:
    import base64

    upstream = Upstream()
    result = await probe({"apiKey": _SECRET, "tier": "fast"}, mode="sample",
                         ws_connect=upstream.connector)
    assert result.ok and result.billed
    assert len(base64.b64decode(upstream.sent[1]["audio"])) == 2560
    assert base64.b64decode(upstream.sent[1]["audio"]) == b"\0" * 2560
    assert upstream.sent[0]["session"]["audio"]["input"]["transcription"]["delay"] == "low"
    assert "tier" not in upstream.sent[0] and "auto_punctuate" not in upstream.sent[0]
    bad = Upstream()
    bad.inbox.get_nowait()
    bad.inbox.put_nowait({"type": _SECRET, "message": _SECRET})
    result = await probe({"apiKey": _SECRET}, ws_connect=bad.connector)
    assert not result.ok and _SECRET not in json.dumps(result.payload())


@pytest.mark.parametrize(
    ("tier", "delay"), [("fast", "low"), ("medium", "medium"), ("accurate", "high")]
)
async def test_documented_session_create_for_each_tier(tier: str, delay: str) -> None:
    upstream = Upstream()
    result = await probe({"apiKey": _SECRET, "tier": tier}, ws_connect=upstream.connector)
    assert result.ok
    create_frame = upstream.sent[0]
    assert create_frame["session"]["audio"]["input"]["transcription"] == {
        "model": "seed-asr-realtime-2.0", "delay": delay,
    }
    # Unsupported model must never reach the transport.
    other = Upstream()
    result = await probe({"apiKey": _SECRET, "model": "invalid-model"},
                         ws_connect=other.connector)
    assert not result.ok and not other.sent
