"""0045 语音与搜索来源管理、服务端探测与 /ws/speech 实时听写桥接专项测试。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from xsgent.app.settings import SettingsSaveRequest, save_all_settings
from xsgent.app.settings_cas import compute_settings_revision
from xsgent.app.sources import (
    DOUBAO_REALTIME_WSS_URL,
    check_model_provider_references,
    redacted_search_sources_payload,
    redacted_speech_sources_payload,
    resolve_active_speech_source,
    search_presets,
    speech_presets,
    validate_search_sources,
    validate_speech_sources,
)
from xsgent.app.sources import test_search_source as probe_search_source
from xsgent.app.sources import test_speech_source as probe_speech_source
from xsgent.config import (
    ProviderConfig,
    Settings,
    load_speech_sources_store,
    load_web_search_sources_store,
    load_web_search_store,
    save_speech_sources_store,
    save_web_search_sources_store,
    save_web_search_store,
)
from xsgent.web.speech_bridge import (
    SpeechBridgeLimits,
    SpeechSessionRegistry,
    TranscriptTracker,
    run_speech_bridge,
)

# ---------------------------------------------------------------------------
# Stage 1: 来源校验、密钥隔离、旧配置兼容、引用完整性与 CAS
# ---------------------------------------------------------------------------


def test_presets_and_speech_validation_and_host_lock() -> None:
    assert speech_presets()[0]["protocol"] == "doubao-asr-realtime"
    assert {p["protocol"] for p in search_presets()} >= {
        "deepseek",
        "tavily",
        "brave",
        "serper",
        "searxng",
    }

    # 豆包实时语音禁止覆盖非官方主机
    with pytest.raises(ValueError, match="官方主机"):
        validate_speech_sources(
            {
                "enabled": True,
                "defaultSourceId": "sp-1",
                "sources": [
                    {
                        "id": "sp-1",
                        "name": "豆包主账号",
                        "protocol": "doubao-asr-realtime",
                        "endpoint": "wss://evil.example.com/ws",
                        "apiKey": "doubao-secret-1",
                    }
                ],
            }
        )

    valid = validate_speech_sources(
        {
            "enabled": True,
            "defaultSourceId": "sp-1",
            "sources": [
                {
                    "id": "sp-1",
                    "name": "豆包主账号",
                    "company": "火山引擎",
                    "protocol": "doubao-asr-realtime",
                    "apiKeyName": "生产语音 Key",
                    "apiKey": "doubao-secret-123456",
                }
            ],
        }
    )
    assert valid["sources"][0]["endpoint"] == DOUBAO_REALTIME_WSS_URL
    assert valid["sources"][0]["api_key"] == "doubao-secret-123456"

    # 脱敏视图绝不泄露原始密钥
    redacted = redacted_speech_sources_payload(valid)
    assert redacted["sources"][0]["hasKey"] is True
    assert "doubao-secret-123456" not in json.dumps(redacted, ensure_ascii=False)

    # 留空保留原密钥；显式 clearApiKey 清除
    preserved = validate_speech_sources(
        {
            "enabled": True,
            "defaultSourceId": "sp-1",
            "sources": [
                {
                    "id": "sp-1",
                    "name": "豆包主账号改名",
                    "protocol": "doubao-asr-realtime",
                    "apiKey": "",
                }
            ],
        },
        existing_store=valid,
    )
    assert preserved["sources"][0]["api_key"] == "doubao-secret-123456"


def test_search_host_change_forbids_secret_reuse_and_provider_ref_guard() -> None:
    p1 = ProviderConfig(
        id="ds-main",
        name="DeepSeek Main",
        api="openai",
        base_url="https://api.deepseek.com/v1",
        api_key=SecretStr("sk-ds-123456"),
    )
    existing = validate_search_sources(
        {
            "enabled": True,
            "defaultSourceId": "sr-tavily",
            "sources": [
                {
                    "id": "sr-tavily",
                    "name": "Tavily 1",
                    "protocol": "tavily",
                    "endpoint": "https://api.tavily.com/search",
                    "apiKey": "tvly-secret-999",
                },
                {
                    "id": "sr-ds",
                    "name": "DS Ref",
                    "protocol": "deepseek",
                    "providerRef": "ds-main",
                },
            ],
        },
        model_providers=[p1],
    )

    # 主机变更后禁止沿用旧密钥
    with pytest.raises(ValueError, match="禁止沿用原密钥"):
        validate_search_sources(
            {
                "enabled": True,
                "defaultSourceId": "sr-tavily",
                "sources": [
                    {
                        "id": "sr-tavily",
                        "name": "Tavily 1",
                        "protocol": "tavily",
                        "endpoint": "https://proxy.evil.example/search",
                        "apiKey": "",
                    }
                ],
            },
            existing_store=existing,
        )

    # 模型来源正被默认搜索来源引用时禁止删除
    ds_default = {**existing, "default_source_id": "sr-ds"}
    with pytest.raises(ValueError, match="正被默认搜索来源"):
        check_model_provider_references([], ds_default)


def test_legacy_web_search_mapping_v2_projection_and_cas_fingerprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir(parents=True)
    monkeypatch.setenv("XSGENT_HOME", str(home))

    # 1. 旧版扁平 web-search.json 在内存中映射为 1 条来源，且不改写磁盘
    save_web_search_store(
        {"enabled": True, "provider": "tavily", "api_key": "tvly-legacy-key"}
    )
    mapped = load_web_search_sources_store()
    assert mapped["schema_version"] == 2
    assert len(mapped["sources"]) == 1
    assert mapped["sources"][0]["protocol"] == "tavily"
    assert mapped["sources"][0]["api_key"] == "tvly-legacy-key"

    # 2. 写入 v2 多来源后，load_web_search_store 正确投影默认来源给既有解析器
    v2 = validate_search_sources(
        {
            "enabled": True,
            "defaultSourceId": "sx-1",
            "sources": [
                {
                    "id": "sx-1",
                    "name": "内网 SearXNG",
                    "protocol": "searxng",
                    "endpoint": "http://127.0.0.1:8080",
                }
            ],
        }
    )
    save_web_search_sources_store(v2)
    flat = load_web_search_store()
    assert flat["enabled"] is True
    assert flat["provider"] == "searxng"
    assert flat["base_url"] == "http://127.0.0.1:8080"

    # 3. 环境变量覆盖标注
    redacted = redacted_search_sources_payload(
        v2, env={"XSGENT_WEB_SEARCH_PROVIDER": "tavily"}
    )
    assert redacted["overrideSource"] == "env"

    # 4. speech-sources.json 纳入 0042 W3 CAS 指纹，且旧客户端省略新字段不清空已有列表
    rev_before = compute_settings_revision(home)
    save_speech_sources_store(
        validate_speech_sources(
            {
                "enabled": True,
                "defaultSourceId": "sp-1",
                "sources": [
                    {
                        "id": "sp-1",
                        "name": "豆包",
                        "protocol": "doubao-asr-realtime",
                        "apiKey": "doubao-k1",
                    }
                ],
            }
        )
    )
    rev_after = compute_settings_revision(home)
    assert rev_after != rev_before
    assert resolve_active_speech_source(load_speech_sources_store()) is not None

    base = Settings(
        model="gpt-5",
        base_url="https://api.example.com/v1",
        api_key=SecretStr("sk-test"),
    )
    save_all_settings(
        SettingsSaveRequest(
            base=base,
            current=base,
            model="gpt-5",
            base_url="https://api.example.com/v1",
            proxy="",
            judge_model="",
            user_name="User",
            agent_name="Agent",
        )
    )
    assert len(load_speech_sources_store()["sources"]) == 1


# ---------------------------------------------------------------------------
# Stage 1b: 服务端草稿测试（语音 connect/sample + 搜索防重定向与错误分类）
# ---------------------------------------------------------------------------


class _FakeUpstreamWs:
    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = list(responses)
        self.sent: list[dict[str, Any]] = []

    async def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    async def recv(self) -> str:
        if not self._responses:
            await asyncio.sleep(0.05)
            raise RuntimeError("closed")
        if self._responses[0].get("type") == "session.closed":
            while not any(m["type"] == "session.close" for m in self.sent):
                await asyncio.sleep(0.001)
        return json.dumps(self._responses.pop(0))


def test_speech_and_search_draft_tests() -> None:
    fake_ws = _FakeUpstreamWs([{"type": "session.created"}, {"type": "session.closed"}])

    @asynccontextmanager
    async def _connect(*_args: Any, **_kwargs: Any) -> AsyncIterator[_FakeUpstreamWs]:
        yield fake_ws

    res_conn = asyncio.run(
        probe_speech_source(
            {"protocol": "doubao-asr-realtime", "apiKey": "doubao-k1"},
            mode="connect",
            ws_connect=_connect,
        )
    )
    assert res_conn.ok is True
    assert res_conn.billed is False
    assert [m["type"] for m in fake_ws.sent] == ["session.create", "session.close"]

    # 搜索测试：302 重定向拒绝（防密钥泄露）、空结果区分于 401
    res_redir = asyncio.run(
        probe_search_source(
            {"protocol": "tavily", "apiKey": "tvly-k1"},
            http_requester=lambda *_a, **_kw: (302, b""),
        )
    )
    assert res_redir.ok is False
    assert res_redir.error_kind == "protocol"

    res_empty = asyncio.run(
        probe_search_source(
            {"protocol": "searxng", "endpoint": "http://127.0.0.1:8080"},
            http_requester=lambda *_a, **_kw: (200, b'{"results": []}'),
        )
    )
    assert res_empty.ok is True
    assert res_empty.empty_result is True
    assert res_empty.billed is False

    res_auth = asyncio.run(
        probe_search_source(
            {"protocol": "brave", "apiKey": "bad-key"},
            http_requester=lambda *_a, **_kw: (401, b""),
        )
    )
    assert res_auth.ok is False
    assert res_auth.error_kind == "auth"


# ---------------------------------------------------------------------------
# Stage 2: /ws/speech 桥接与分句追踪器
# ---------------------------------------------------------------------------


def test_transcript_tracker_ordering_and_idempotency() -> None:
    tracker = TranscriptTracker()
    assert tracker.apply_partial("i1", "你好") is True
    assert tracker.apply_partial("i1", "你好世界") is True
    assert tracker.apply_final("i1", "你好，世界。") is True
    # 迟到 partial 与重复 final 均忽略
    assert tracker.apply_partial("i1", "迟到内容") is False
    assert tracker.apply_final("i1", "重复定稿") is False
    assert tracker.apply_final("i2", "第二句。") is True
    assert tracker.finalized_text() == "你好，世界。第二句。"


class _FakeClientSocket:
    def __init__(self, incoming: list[dict[str, Any]]) -> None:
        self._incoming = list(incoming)
        self.sent: list[dict[str, Any]] = []

    async def receive(self) -> dict[str, Any]:
        if not self._incoming:
            await asyncio.Event().wait()
            raise AssertionError("unexpected receive wakeup")
        await asyncio.sleep(0.005)
        return self._incoming.pop(0)

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


def test_speech_bridge_relay_and_guardrails() -> None:
    upstream = _FakeUpstreamWs(
        [
            {"type": "session.created"},
            {
                "type": "conversation.item.input_audio_transcription.partial",
                "item_id": "item-1",
                "partial_transcript": "测试",
            },
            {
                "type": "conversation.item.input_audio_transcription.completed",
                "item_id": "item-1",
                "transcript": "测试成功。",
            },
            {"type": "session.closed"},
        ]
    )

    @asynccontextmanager
    async def _connect(*_args: Any, **_kwargs: Any) -> AsyncIterator[_FakeUpstreamWs]:
        yield upstream

    client = _FakeClientSocket(
        [
            {"type": "websocket.receive", "bytes": b"\x00" * 2560},
            {"type": "websocket.receive", "text": json.dumps({
                "type": "stop", "recordingId": "rec-1",
            })},
        ]
    )
    registry = SpeechSessionRegistry()
    asyncio.run(
        run_speech_bridge(
            client,  # type: ignore[arg-type]
            session_id="s-1",
            recording_id="rec-1",
            source_snapshot={
                "endpoint": DOUBAO_REALTIME_WSS_URL,
                "api_key": "secret-doubao-xyz",
                "model": "seed-asr-realtime-2.0",
            },
            registry=registry,
            ws_connect=_connect,
        )
    )
    types = [m["type"] for m in client.sent]
    assert types[0] == "ready"
    assert "partial" in types
    assert "final" in types
    assert types[-1] == "closed"
    assert client.sent[-1]["reason"] == "completed"
    assert client.sent[-1]["finalText"] == "测试成功。"
    # 密钥绝不出站给客户端
    assert "secret-doubao-xyz" not in json.dumps(client.sent, ensure_ascii=False)

    # 超大单帧触发 FRAME_TOO_LARGE
    client_big = _FakeClientSocket(
        [{"type": "websocket.receive", "bytes": b"\x00" * 4096}]
    )
    upstream2 = _FakeUpstreamWs([{"type": "session.created"}])

    @asynccontextmanager
    async def _connect2(*_args: Any, **_kwargs: Any) -> AsyncIterator[_FakeUpstreamWs]:
        yield upstream2

    asyncio.run(
        run_speech_bridge(
            client_big,  # type: ignore[arg-type]
            session_id="s-1",
            recording_id="rec-2",
            source_snapshot={"endpoint": DOUBAO_REALTIME_WSS_URL, "api_key": "k"},
            registry=registry,
            limits=SpeechBridgeLimits(max_frame_bytes=1024),
            ws_connect=_connect2,
        )
    )
    assert any(m.get("code") == "FRAME_TOO_LARGE" for m in client_big.sent)
