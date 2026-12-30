"""DeepSeek 非流式语音转文字（ASR）协议、校验、探测与桥接测试。"""

from __future__ import annotations

import asyncio
import json
import struct
from typing import Any

import pytest

from xsgent.app.sources import (
    DEEPSEEK_ASR_PROTOCOL,
    DOUBAO_REALTIME_PROTOCOL,
    speech_presets,
    validate_speech_sources,
)
from xsgent.app.sources import test_speech_source as probe_speech_source
from xsgent.app.speech_transport import (
    DEEPSEEK_ASR_DEFAULT_MODEL,
    DEEPSEEK_ASR_OFFICIAL_HOST,
    DEEPSEEK_ASR_URL,
    DOUBAO_DEFAULT_MODEL,
    DOUBAO_REALTIME_WSS_URL,
    SpeechHttpStatusError,
    deepseek_asr_endpoint,
    encode_pcm16_wav,
)
from xsgent.web.speech_bridge import (
    SpeechBridgeLimits,
    SpeechSessionRegistry,
    run_speech_bridge,
)


class _FakeWebSocket:
    def __init__(self, incoming: list[dict[str, Any]]) -> None:
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        for item in incoming:
            self._queue.put_nowait(item)
        self.sent: list[dict[str, Any]] = []

    async def receive(self) -> dict[str, Any]:
        return await self._queue.get()

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


def test_deepseek_asr_preset_endpoint_and_wav_header() -> None:
    presets = {item["protocol"]: item for item in speech_presets()}
    assert DEEPSEEK_ASR_PROTOCOL in presets
    assert presets[DEEPSEEK_ASR_PROTOCOL]["endpoint"] == DEEPSEEK_ASR_URL
    assert presets[DEEPSEEK_ASR_PROTOCOL]["streaming"] is False

    assert deepseek_asr_endpoint("") == DEEPSEEK_ASR_URL
    assert deepseek_asr_endpoint(DEEPSEEK_ASR_URL) == DEEPSEEK_ASR_URL
    with pytest.raises(ValueError):
        deepseek_asr_endpoint("https://evil.example/v1/tools/asr")
    with pytest.raises(ValueError):
        deepseek_asr_endpoint(DOUBAO_REALTIME_WSS_URL)

    pcm = b"\x01\x02" * 160
    wav = encode_pcm16_wav(pcm, sample_rate=16000)
    assert len(wav) == 44 + len(pcm)
    assert wav[:4] == b"RIFF"
    assert wav[8:16] == b"WAVEfmt "
    assert struct.unpack("<HHIIHH", wav[20:36]) == (1, 1, 16000, 32000, 2, 16)
    assert wav[36:40] == b"data"
    assert struct.unpack("<I", wav[40:44])[0] == len(pcm)
    assert wav[44:] == pcm


def test_deepseek_asr_validation_and_cross_protocol_secret_isolation() -> None:
    saved = validate_speech_sources(
        {
            "schemaVersion": 1,
            "enabled": True,
            "defaultSourceId": "ds-1",
            "sources": [
                {
                    "id": "ds-1",
                    "name": "DeepSeek ASR",
                    "company": "DeepSeek",
                    "protocol": DEEPSEEK_ASR_PROTOCOL,
                    "endpoint": DEEPSEEK_ASR_URL,
                    "model": DEEPSEEK_ASR_DEFAULT_MODEL,
                    "enabled": True,
                    "apiKey": "sk-deepseek-secret-12345",
                }
            ],
        }
    )
    assert saved["sources"][0]["protocol"] == DEEPSEEK_ASR_PROTOCOL
    assert saved["sources"][0]["endpoint"] == DEEPSEEK_ASR_URL

    # 同协议同地址留空可保留已保存密钥
    kept = validate_speech_sources(
        {
            "schemaVersion": 1,
            "enabled": True,
            "defaultSourceId": "ds-1",
            "sources": [
                {
                    "id": "ds-1",
                    "name": "DeepSeek ASR 重命名",
                    "company": "DeepSeek",
                    "protocol": DEEPSEEK_ASR_PROTOCOL,
                    "endpoint": DEEPSEEK_ASR_URL,
                    "model": DEEPSEEK_ASR_DEFAULT_MODEL,
                    "enabled": True,
                    "apiKey": "",
                }
            ],
        },
        saved,
    )
    assert kept["sources"][0]["api_key"] == "sk-deepseek-secret-12345"

    # 跨协议切换禁止沿用旧密钥
    with pytest.raises(ValueError):
        validate_speech_sources(
            {
                "schemaVersion": 1,
                "enabled": True,
                "defaultSourceId": "ds-1",
                "sources": [
                    {
                        "id": "ds-1",
                        "name": "切换到豆包",
                        "company": "火山引擎",
                        "protocol": DOUBAO_REALTIME_PROTOCOL,
                        "endpoint": DOUBAO_REALTIME_WSS_URL,
                        "model": DOUBAO_DEFAULT_MODEL,
                        "enabled": True,
                        "apiKey": "",
                    }
                ],
            },
            saved,
        )


async def test_deepseek_asr_draft_probe_and_auth_error() -> None:
    captured: dict[str, Any] = {}

    def fake_ok(url: str, *, headers: dict[str, str], body: bytes, timeout: float):
        captured["url"] = url
        captured["headers"] = headers
        captured["body"] = body
        captured["timeout"] = timeout
        return 200, json.dumps({"request_id": "req-1", "text": "", "duration_ms": 100}).encode()

    denied_connect = await probe_speech_source(
        {
            "protocol": DEEPSEEK_ASR_PROTOCOL,
            "endpoint": DEEPSEEK_ASR_URL,
            "apiKey": "example-test-key",
        },
        mode="connect",
        http_post=fake_ok,
    )
    assert not denied_connect.ok and not denied_connect.billed
    assert not captured

    result = await probe_speech_source(
        {
            "id": "ds-1",
            "protocol": DEEPSEEK_ASR_PROTOCOL,
            "endpoint": DEEPSEEK_ASR_URL,
            "model": DEEPSEEK_ASR_DEFAULT_MODEL,
            "apiKey": "sk-test-key",
        },
        mode="sample",
        http_post=fake_ok,
    )
    assert result.ok is True
    assert result.target_host == DEEPSEEK_ASR_OFFICIAL_HOST
    assert result.billed is True
    assert captured["url"] == DEEPSEEK_ASR_URL
    assert captured["headers"]["Authorization"] == "Bearer sk-test-key"
    assert b"RIFF" in captured["body"]
    assert b"WAVE" in captured["body"]

    def fake_401(url: str, *, headers: dict[str, str], body: bytes, timeout: float):
        raise SpeechHttpStatusError(401)

    denied = await probe_speech_source(
        {
            "id": "ds-1",
            "protocol": DEEPSEEK_ASR_PROTOCOL,
            "endpoint": DEEPSEEK_ASR_URL,
            "model": DEEPSEEK_ASR_DEFAULT_MODEL,
            "apiKey": "sk-bad-key",
        },
        mode="sample",
        http_post=fake_401,
    )
    assert denied.ok is False
    assert denied.error_kind == "auth"
    assert "sk-bad-key" not in denied.message


async def test_deepseek_asr_bridge_buffers_wav_transcribes_and_redacts() -> None:
    secret = "sk-deepseek-live-secret"
    socket = _FakeWebSocket(
        [
            {"type": "websocket.receive", "bytes": b"\x10\x00" * 800},
            {"type": "websocket.receive", "bytes": b"\x20\x00" * 800},
            {
                "type": "websocket.receive",
                "text": json.dumps({"type": "stop", "recordingId": "rec-ds-1"}),
            },
        ]
    )
    uploaded: dict[str, Any] = {}

    async def fake_post(url: str, *, headers: dict[str, str], body: bytes, timeout: float):
        uploaded["url"] = url
        uploaded["body"] = body
        return 200, json.dumps(
            {
                "request_id": "req-2",
                "text": f"今天上海天气怎么样 {secret}",
                "duration_ms": 100,
            }
        ).encode()

    registry = SpeechSessionRegistry()
    await run_speech_bridge(
        socket,  # type: ignore[arg-type]
        session_id="sess-1",
        recording_id="rec-ds-1",
        source_snapshot={
            "protocol": DEEPSEEK_ASR_PROTOCOL,
            "endpoint": DEEPSEEK_ASR_URL,
            "model": DEEPSEEK_ASR_DEFAULT_MODEL,
            "api_key": secret,
        },
        registry=registry,
        limits=SpeechBridgeLimits(tail_timeout_seconds=5.0),
        http_post=fake_post,
    )

    assert uploaded["url"] == DEEPSEEK_ASR_URL
    assert b"RIFF" in uploaded["body"]
    assert socket.sent[0]["type"] == "ready"
    assert socket.sent[0]["mode"] == "batch"
    assert socket.sent[1]["type"] == "final"
    assert socket.sent[1]["text"] == "今天上海天气怎么样 [REDACTED]"
    assert socket.sent[2]["type"] == "closed"
    assert socket.sent[2]["reason"] == "completed"
    assert secret not in json.dumps(socket.sent, ensure_ascii=False)


async def test_deepseek_idle_timeout_does_not_upload_buffered_audio() -> None:
    socket = _FakeWebSocket(
        [{"type": "websocket.receive", "bytes": b"\x01\x02" * 160}]
    )
    uploaded = False

    async def fake_post(*args: Any, **kwargs: Any):
        nonlocal uploaded
        uploaded = True
        return 200, b'{"text":"unexpected"}'

    registry = SpeechSessionRegistry()
    await run_speech_bridge(
        socket,  # type: ignore[arg-type]
        session_id="sess-timeout",
        recording_id="rec-timeout",
        source_snapshot={
            "protocol": DEEPSEEK_ASR_PROTOCOL,
            "endpoint": DEEPSEEK_ASR_URL,
            "model": DEEPSEEK_ASR_DEFAULT_MODEL,
            "api_key": "example-key",
        },
        registry=registry,
        limits=SpeechBridgeLimits(idle_timeout_seconds=0.01),
        http_post=fake_post,
    )
    assert not uploaded
    assert socket.sent[-1]["code"] == "RECORDING_TIMEOUT"
    assert registry.acquire("sess-timeout", "rec-next")
    registry.release("sess-timeout", "rec-next")
