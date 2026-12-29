"""0045 real Chromium microphone → Worklet → actual speech route, fake upstream.

The only input is a generated PCM WAV consumed by Chromium's virtual device.
No hardware microphone, external HTTP request, vendor key, or paid model.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import struct
import threading
import wave
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from _web_e2e_support import LiveWebE2EServer
from test_web_e2e_playwright import (
    _login_and_wait_hello,
    playwright_sync,
)

from xsgent.app.sources import validate_speech_sources
from xsgent.config import save_speech_sources_store
from xsgent.web.routes import ws as ws_routes


class _SyntheticUpstream:
    """Same JSON wire as the configured bridge, no external connection."""

    def __init__(self, index: int) -> None:
        self.index = index
        self.incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.frames: list[bytes] = []
        self.stopped = False
        self.released = threading.Event()

    async def send(self, data: str) -> None:
        event = json.loads(data)
        if event["type"] == "session.create":
            assert event["event_id"]
            assert event["session"]["type"] == "transcription"
            assert event["session"]["audio"]["input"] == {
                "format": {"type": "pcm", "rate": 16000},
                "transcription": {"model": "seed-asr-realtime-2.0", "delay": "medium"},
                "turn_detection": {"type": "server_vad", "silence_duration_ms": 800},
            }
            self.incoming.put_nowait({"type": "session.created", "session": {"id": "fake"}})
        elif event["type"] == "input_audio_buffer.append":
            frame = base64.b64decode(event["audio"], validate=True)
            self.frames.append(frame)
            if len(self.frames) == 1:
                self.incoming.put_nowait(
                    {
                        "type": "conversation.item.input_audio_transcription.partial",
                        "item_id": "item",
                        "partial_transcript": "临时",
                    }
                )
                self.incoming.put_nowait(
                    {
                        "type": "conversation.item.input_audio_transcription.partial",
                        "item_id": "item",
                        "partial_transcript": "实时预览",
                    }
                )
                # Fourth run simulates a vendor failure after one finalized sentence.
                if self.index == 4:
                    self.incoming.put_nowait(
                        {
                            "type": "conversation.item.input_audio_transcription.completed",
                            "item_id": "item",
                            "transcript": "故障前定稿",
                        }
                    )
                    self.incoming.put_nowait({"type": "error", "message": "synthetic failure"})
        elif event["type"] == "session.close":
            self.stopped = True
            for final in (f"听写{self.index}", "重复定稿"):
                self.incoming.put_nowait(
                    {
                        "type": "conversation.item.input_audio_transcription.completed",
                        "item_id": "item",
                        "transcript": final,
                    }
                )
            self.incoming.put_nowait(
                {
                    "type": "conversation.item.input_audio_transcription.partial",
                    "item_id": "item",
                    "partial_transcript": "迟到临时",
                }
            )
            self.incoming.put_nowait({"type": "session.closed"})

    async def recv(self) -> str:
        return json.dumps(await self.incoming.get(), ensure_ascii=False)

    async def close(self) -> None:
        self.released.set()


@pytest.fixture
def synthetic_speech(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "xsgent_home"
    home.mkdir()
    monkeypatch.setenv("XSGENT_HOME", str(home))
    save_speech_sources_store(
        validate_speech_sources(
            {
                "enabled": True,
                "defaultSourceId": "synthetic",
                "sources": [
                    {
                        "id": "synthetic",
                        "name": "合成语音来源",
                        "protocol": "doubao-asr-realtime",
                        "apiKey": "synthetic-not-a-real-key",
                    }
                ],
            }
        )
    )
    upstreams: list[_SyntheticUpstream] = []

    @asynccontextmanager
    async def connect(*_args: Any, **_kwargs: Any) -> AsyncIterator[_SyntheticUpstream]:
        upstream = _SyntheticUpstream(len(upstreams) + 1)
        upstreams.append(upstream)
        try:
            yield upstream
        finally:
            upstream.released.set()

    bridge = ws_routes.run_speech_bridge

    async def fake_bridge(socket: Any, **kwargs: Any) -> None:
        await bridge(socket, ws_connect=connect, **kwargs)

    monkeypatch.setattr(ws_routes, "run_speech_bridge", fake_bridge)

    wav = tmp_path / "virtual-microphone.wav"
    with wave.open(str(wav), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(48000)
        audio.writeframes(
            b"".join(
                struct.pack("<h", round(math.sin(i * 2 * math.pi * 440 / 48000) * 3500))
                for i in range(48000 * 2)
            )
        )
    return upstreams, wav


def test_browser_speech_capture_stop_manual_cancel_and_error(
    tmp_path: Path,
    synthetic_speech: Any,
) -> None:
    upstreams, wav = synthetic_speech
    server = LiveWebE2EServer(tmp_path)
    switch_target = server.store.create(server.root)
    switch_target.set_title("Speech switch target")
    session = server.store.create(server.root)
    session.set_title("Synthetic speech E2E")
    server.start()
    try:
        with playwright_sync.sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    "--use-fake-device-for-media-stream",
                    "--use-fake-ui-for-media-stream",
                    f"--use-file-for-fake-audio-capture={wav}",
                ],
            )
            context = browser.new_context(
                permissions=["microphone"], viewport={"width": 1440, "height": 900}
            )
            page = context.new_page()
            # Observe hardware lifecycle through real MediaStream tracks while
            # retaining Chromium's virtual device implementation.
            page.add_init_script("""
                window.__speechTracks = [];
                const media = navigator.mediaDevices;
                if (media) {
                  const original = media.getUserMedia.bind(media);
                  media.getUserMedia = async (...args) => {
                    const stream = await original(...args);
                    window.__speechTracks.push(...stream.getTracks());
                    return stream;
                  };
                  window.__speechGetUserMedia = media.getUserMedia;
                }
            """)
            _, page_errors, _ = _login_and_wait_hello(page, server.base_url, server.token)
            page.evaluate("(sid) => location.hash = sid", session.id)
            page.wait_for_function(
                "(sid) => import('/static/js/api.js').then(m => m.state.meta?.id === sid)",
                arg=session.id,
            )
            box = page.locator("textarea.prompt").first
            box.wait_for(state="visible")
            # Worklet is loaded and running using actual sampleRate.
            box.fill("原有草稿")
            box.evaluate("(el) => el.setSelectionRange(2,2)")
            page.get_by_role("button", name="开始语音听写").first.click()
            preview = page.locator(".speech-preview")
            playwright_sync.expect(preview).to_have_text("实时预览", timeout=10_000)
            # Moving the caret alone must not move the insertion destination.
            box.evaluate("(el) => el.setSelectionRange(el.value.length, el.value.length)")
            page.get_by_role("button", name="停止语音听写").first.click()
            playwright_sync.expect(box).to_have_value("原有听写1草稿", timeout=10_000)
            assert upstreams[0].released.wait(5)
            assert upstreams[0].stopped and upstreams[0].frames
            assert all(
                0 < len(frame) <= 2560 and len(frame) % 2 == 0 for frame in upstreams[0].frames
            )
            assert any(any(frame) for frame in upstreams[0].frames)
            assert page.evaluate("() => window.__speechTracks.every(t => t.readyState === 'ended')")

            # An edited draft remains unchanged; manual insertion is one-shot.
            box.fill("草稿")
            page.get_by_role("button", name="开始语音听写").first.click()
            playwright_sync.expect(preview).to_have_text("实时预览", timeout=10_000)
            box.fill("手工编辑")
            page.get_by_role("button", name="停止语音听写").first.click()
            insert = page.get_by_role("button", name="插入已定稿文本")
            insert.wait_for(state="visible")
            assert box.input_value() == "手工编辑"
            box.evaluate("(el) => el.setSelectionRange(0,0)")
            insert.click()
            assert box.input_value() == "听写2手工编辑"
            assert not insert.is_visible()

            # Explicit cancel releases the graph and never inserts or sends.
            page.get_by_role("button", name="开始语音听写").first.click()
            playwright_sync.expect(preview).to_have_text("实时预览", timeout=10_000)
            page.get_by_role("button", name="取消听写").click()
            assert upstreams[2].released.wait(5)
            assert not upstreams[2].stopped
            assert box.input_value() == "听写2手工编辑"
            assert page.evaluate("() => window.__speechTracks.every(t => t.readyState === 'ended')")

            # Finalized text before an error is recoverable, never auto-inserted.
            page.get_by_role("button", name="开始语音听写").first.click()
            insert.wait_for(state="visible", timeout=10_000)
            assert box.input_value() == "听写2手工编辑"
            playwright_sync.expect(preview).to_have_text("故障前定稿")
            assert page.evaluate("() => window.__speechTracks.every(t => t.readyState === 'ended')")
            page.get_by_role("button", name="丢弃听写").click()
            # Permission/device errors occur before any server-side billable connection.
            for name, expected in (
                ("NotAllowedError", "麦克风权限被拒绝"),
                ("NotFoundError", "找不到可用的麦克风"),
            ):
                page.evaluate(
                    "(name) => navigator.mediaDevices.getUserMedia = () => "
                    "Promise.reject(new DOMException('synthetic', name))",
                    name,
                )
                page.get_by_role("button", name="开始语音听写").first.click()
                playwright_sync.expect(page.locator(".speech-status")).to_contain_text(expected)
                assert len(upstreams) == 4
                page.get_by_role("button", name="丢弃听写").click()
            page.evaluate("() => navigator.mediaDevices.getUserMedia = window.__speechGetUserMedia")

            # Switch away while recording; the old audio and late callbacks are discarded.
            page.get_by_role("button", name="开始语音听写").first.click()
            playwright_sync.expect(preview).to_have_text("实时预览", timeout=10_000)
            page.evaluate("(sid) => location.hash = sid", switch_target.id)
            page.wait_for_function(
                "(sid) => import('/static/js/api.js').then(m => m.state.meta?.id === sid)",
                arg=switch_target.id,
            )
            assert upstreams[4].released.wait(5)
            playwright_sync.expect(page.locator(".bc-title")).to_have_text("Speech switch target")
            playwright_sync.expect(box).to_have_value("", timeout=5000)
            assert page.evaluate("() => window.__speechTracks.every(t => t.readyState === 'ended')")
            assert not page.locator(".speech-dictation").is_visible()
            # Closing an active page aborts its actual WS/provider connection.
            page.get_by_role("button", name="开始语音听写").first.click()
            playwright_sync.expect(preview).to_have_text("实时预览", timeout=10_000)
            # No chat input RPC or actual conversation message was submitted.
            assert not any(e.get("type") == "message" for e in server.store.read_events(session.id))
            assert not any(
                e.get("type") == "message" for e in server.store.read_events(switch_target.id)
            )
            assert not page_errors
            context.close()
            assert upstreams[5].released.wait(5)
            browser.close()
    finally:
        server.stop()
