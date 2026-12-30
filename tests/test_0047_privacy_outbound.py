"""47-C 运行时 LLM 出站隐私脱敏代理测试（R21–R29）。"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import SecretStr

from xsgent.config import PrivacyProxySettings, Settings, parse_privacy_proxy, resolve_model
from xsgent.llm import LLM, LLMError, TextDelta, TurnComplete
from xsgent.privacy_proxy import (
    ACTIVE_PRIVACY_CONTEXT,
    ActivePrivacyContext,
    PrivacyPolicySnapshot,
    PrivacyProxyError,
    PrivacyScope,
    StreamRehydrator,
    transform_outbound_request,
)
from xsgent.redact_engine import CustomTermRule


class _FakeChunk:
    def __init__(self, text: str = "", finish_reason: str | None = None) -> None:
        delta = SimpleNamespace(content=text, reasoning_content=None, tool_calls=None)
        choice = SimpleNamespace(delta=delta, finish_reason=finish_reason)
        self.choices = [choice]
        self.usage = None


class _FakeStream:
    def __init__(self, chunks: list[_FakeChunk]) -> None:
        self._chunks = list(chunks)

    def __aiter__(self) -> _FakeStream:
        return self

    async def __anext__(self) -> _FakeChunk:
        if not self._chunks:
            raise StopAsyncIteration
        return self._chunks.pop(0)

    async def close(self) -> None:
        pass


class _RecordingFakeClient:
    """记录所有发往上游的 messages/tools，不发起任何真实网络请求。"""

    def __init__(self, reply_chunks: list[str] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._reply_chunks = reply_chunks or ["ok"]
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs: Any) -> _FakeStream:
        self.calls.append(kwargs)
        chunks = [_FakeChunk(c) for c in self._reply_chunks]
        chunks.append(_FakeChunk("", finish_reason="stop"))
        return _FakeStream(chunks)


def test_r21_default_off_and_upgrade_never_auto_enables() -> None:
    """R21: 默认配置下代理关闭，mask_project_titles 默认关闭，L1 凭据不可关闭。"""
    s = Settings(api_key=SecretStr("sk-synthetic-0000"), model="test-model")
    assert s.privacy_proxy.enabled is False
    assert s.privacy_proxy.mask_project_titles is False
    assert s.privacy_proxy.mask_secrets is True

    # 即使显式尝试在 config 中关闭 mask_secrets 也会被强制修正为 True
    parsed = parse_privacy_proxy({"enabled": True, "mask_secrets": False})
    assert parsed.enabled is True
    assert parsed.mask_secrets is True


@pytest.mark.asyncio
async def test_r21_disabled_proxy_is_noop_passthrough() -> None:
    """R21: 代理关闭时原样透传，不改写任何消息且不产生脱敏事件。"""
    client = _RecordingFakeClient(["hello"])
    settings = Settings(
        api_key=SecretStr("sk-synthetic-0000"),
        model="test-model",
        privacy_proxy=PrivacyProxySettings(enabled=False),
    )
    llm = LLM(settings, client=client)  # type: ignore[arg-type]
    events: list[dict[str, Any]] = []
    llm.configure_privacy(event_sink=events.append)

    raw_msg = {"role": "user", "content": "email=alice@corp.internal"}
    out_text = ""
    async for ev in llm.stream_turn([raw_msg]):  # type: ignore[list-item]
        if isinstance(ev, TextDelta):
            out_text += ev.text

    assert out_text == "hello"
    assert len(client.calls) == 1
    assert client.calls[0]["messages"][0]["content"] == "email=alice@corp.internal"
    assert events == []
    assert llm.last_privacy_view is None


def test_r22_provider_filter() -> None:
    """R22: providers 白名单仅对匹配提供商生效，空列表对全部生效。"""
    p_all = PrivacyPolicySnapshot(enabled=True, providers=())
    assert p_all.applies_to_provider("default") is True
    assert p_all.applies_to_provider("anthropic") is True

    p_only = PrivacyPolicySnapshot(enabled=True, providers=("openai", "deepseek"))
    assert p_only.applies_to_provider("OpenAI") is True
    assert p_only.applies_to_provider("anthropic") is False


@pytest.mark.asyncio
async def test_r23_fail_closed_blocks_unsupported_images_before_network() -> None:
    """R23: 含图片/音频/data:image base64 附件时在发包前 Fail-closed，绝不调用上游客户端。"""
    client = _RecordingFakeClient(["never"])
    settings = Settings(
        api_key=SecretStr("sk-synthetic-0000"),
        model="test-model",
        privacy_proxy=PrivacyProxySettings(enabled=True),
    )
    llm = LLM(settings, client=client)  # type: ignore[arg-type]

    img_msg = {
        "role": "user",
        "content": [
            {"type": "text", "text": "describe this"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        ],
    }
    with pytest.raises(LLMError) as exc_info:
        async for _ in llm.stream_turn([img_msg]):  # type: ignore[list-item]
            pass
    assert exc_info.value.kind == "PRIVACY_UNSUPPORTED"
    assert client.calls == []  # 零出站网络调用


def test_r24_protocol_fields_preserved_and_caller_unmutated() -> None:
    """R24: 保留 role/id/tool_call_id/name/enum/required/signature，不修改调用方原对象。"""
    scope = PrivacyScope(scope_id="proto-test", key=b"P" * 32)
    policy = PrivacyPolicySnapshot(
        enabled=True,
        workspaces=("/home/demo/OrchidDemo",),
        project_titles=("OrchidDemo",),
        custom_terms=(CustomTermRule(term="SecretCodename"),),
    )
    orig_messages = [
        {
            "role": "assistant",
            "content": "checking OrchidDemo at /home/demo/OrchidDemo/main.py",
            "thought_signature": "sig-opaque-keep-verbatim",
            "tool_calls": [
                {
                    "id": "call_123",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": json.dumps(
                            {"path": "/home/demo/OrchidDemo/main.py", "offset": 1}
                        ),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_123",
            "content": "found SecretCodename with sk-SYNTHETICTESTKEY1234567890abcdef",
        },
    ]
    orig_tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read files in /home/demo/OrchidDemo",
                "parameters": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {
                        "path": {"type": "string", "description": "Path inside OrchidDemo"},
                        "mode": {"type": "string", "enum": ["text", "binary"]},
                    },
                },
            },
        }
    ]
    snapshot_before = json.dumps({"m": orig_messages, "t": orig_tools}, sort_keys=True)

    view = transform_outbound_request(
        orig_messages,
        orig_tools,
        policy=policy,
        scope=scope,
        provider="openai",
        protocol="chat_completions",
    )

    # 调用方原对象零篡改
    assert json.dumps({"m": orig_messages, "t": orig_tools}, sort_keys=True) == snapshot_before

    # 协议结构字段完整保留
    m0 = view.redacted_messages[0]
    assert m0["role"] == "assistant"
    assert m0["thought_signature"] == "sig-opaque-keep-verbatim"
    assert m0["tool_calls"][0]["id"] == "call_123"
    assert m0["tool_calls"][0]["function"]["name"] == "read_file"
    parsed_args = json.loads(m0["tool_calls"][0]["function"]["arguments"])
    assert set(parsed_args.keys()) == {"path", "offset"}
    assert parsed_args["offset"] == 1
    assert "OrchidDemo" not in parsed_args["path"]
    assert "{{WORKSPACE_" in parsed_args["path"]

    m1 = view.redacted_messages[1]
    assert m1["tool_call_id"] == "call_123"
    assert "SecretCodename" not in m1["content"]
    assert "sk-SYNTHETICTESTKEY" not in m1["content"]
    assert "<REDACTED:api_key_sk>" in m1["content"]

    assert view.redacted_tools is not None
    t0 = view.redacted_tools[0]["function"]
    assert t0["name"] == "read_file"
    assert t0["parameters"]["required"] == ["path"]
    assert t0["parameters"]["properties"]["mode"]["enum"] == ["text", "binary"]
    assert "OrchidDemo" not in t0["description"]
    assert "OrchidDemo" not in t0["parameters"]["properties"]["path"]["description"]


def test_r26_project_title_toggleable_independently() -> None:
    """R26: mask_project_titles 可独立开关，关闭时保留 Project 标题但仍脱敏凭据与工作区。"""
    scope = PrivacyScope(scope_id="proj-toggle", key=b"Q" * 32)
    policy_off = PrivacyPolicySnapshot(
        enabled=True,
        mask_project_titles=False,
        workspaces=("/home/demo/OrchidDemo",),
        project_titles=("OrchidDemo",),
    )
    view = transform_outbound_request(
        [{"role": "user", "content": "title=OrchidDemo key=sk-SYNTHETICTESTKEY1234567890abcdef"}],
        None,
        policy=policy_off,
        scope=scope,
    )
    assert "OrchidDemo" in view.redacted_messages[0]["content"]
    assert "sk-SYNTHETICTESTKEY" not in view.redacted_messages[0]["content"]
    assert view.project_hits == 0
    assert view.secret_hits == 1


def test_r27_scope_reset_rotates_generation_and_invalidates_old_aliases() -> None:
    """R27: scope.reset() 轮换密钥并递增 generation，旧别名立即可判定失效。"""
    scope = PrivacyScope(scope_id="rot", key=b"R" * 32)
    policy = PrivacyPolicySnapshot(enabled=True, workspaces=("/home/demo/OrchidDemo",))
    view = transform_outbound_request(
        [{"role": "user", "content": "open /home/demo/OrchidDemo/a.py"}],
        None,
        policy=policy,
        scope=scope,
    )
    ws_alias = next(a for a in view.issued_aliases if a.startswith("{{WORKSPACE_"))
    assert scope.resolve_alias(ws_alias, expected_generation=1) == "/home/demo/OrchidDemo"

    ev = scope.reset(reason="user_requested")
    assert ev["type"] == "privacy/scope_reset"
    assert ev["previous_generation"] == 1
    assert ev["generation"] == 2
    assert scope.resolve_alias(ws_alias) is None
    assert scope.resolve_alias(ws_alias, expected_generation=1) is None


def test_r28_stream_rehydrator_handles_split_chunks_and_leaves_l1_and_unknown_untouched() -> None:
    """R28: StreamRehydrator 跨 chunk 边界精准还原已签发别名，不触碰 L1 与未知占位符。"""
    scope = PrivacyScope(scope_id="stream", key=b"S" * 32)
    policy = PrivacyPolicySnapshot(
        enabled=True,
        workspaces=("/home/demo/OrchidDemo",),
        project_titles=("OrchidDemo",),
    )
    view = transform_outbound_request(
        [{"role": "user", "content": "check /home/demo/OrchidDemo and OrchidDemo"}],
        None,
        policy=policy,
        scope=scope,
    )
    ws_alias = next(a for a in view.issued_aliases if a.startswith("{{WORKSPACE_"))
    proj_alias = next(a for a in view.issued_aliases if "Project_" in a)

    rehydrator = StreamRehydrator(scope, expected_generation=view.scope_generation)
    # 故意在别名中间任意切分 chunk
    full_reply = (
        f"Look at {ws_alias}/app.py in {proj_alias}, "
        "secret=<REDACTED:api_key_sk> unknown={{WS_aaaaaaaaaaaa}}"
    )
    chunks = [full_reply[i : i + 5] for i in range(0, len(full_reply), 5)]
    out = "".join(rehydrator.feed(c) for c in chunks) + rehydrator.flush()

    assert "/home/demo/OrchidDemo/app.py" in out
    assert "in OrchidDemo," in out
    assert "<REDACTED:api_key_sk>" in out
    assert "{{WS_aaaaaaaaaaaa}}" in out


@pytest.mark.asyncio
async def test_r25_r28_r29_end_to_end_llm_stream_redacts_wire_rehydrates_display_and_emits_safe_events() -> (  # noqa: E501
    None
):
    """R25/R28/R29: LLM.stream_turn 脱敏出站、流式还原展示，并发出零原文安全统计事件。"""
    scope = PrivacyScope(scope_id="e2e", key=b"E" * 32)
    policy = PrivacyPolicySnapshot(
        enabled=True,
        workspaces=("/home/demo/OrchidDemo",),
        project_titles=("OrchidDemo",),
    )
    settings = Settings(api_key=SecretStr("sk-synthetic-0000"), model="test-model")
    provider = resolve_model(settings, settings.model).provider
    receiver = scope.partition(provider.id, provider.base_url, "sk-synthetic-0000", provider.api)
    # 预先推导接收方实际短码，构造模拟上游返回。
    probe = transform_outbound_request(
        [{"role": "user", "content": "/home/demo/OrchidDemo"}],
        None,
        policy=policy,
        scope=receiver,
    )
    ws_alias = next(a for a in probe.issued_aliases if a.startswith("{{WORKSPACE_"))

    # 模拟上游流式逐片返回别名
    client = _RecordingFakeClient(["Found ", ws_alias[:7], ws_alias[7:], "/src.py"])
    llm = LLM(settings, client=client)  # type: ignore[arg-type]

    safe_events: list[dict[str, Any]] = []
    token = ACTIVE_PRIVACY_CONTEXT.set(
        ActivePrivacyContext(
            policy=policy,
            scope=scope,
            call_site="main_turn",
            event_sink=safe_events.append,
        )
    )
    try:
        display = ""
        completed = False
        async for ev in llm.stream_turn(
            [
                {
                    "role": "user",
                    "content": (
                        "inspect /home/demo/OrchidDemo with sk-SYNTHETICTESTKEY1234567890abcdef"
                    ),
                }
            ]
        ):  # type: ignore[list-item]
            if isinstance(ev, TextDelta):
                display += ev.text
            elif isinstance(ev, TurnComplete):
                completed = True
    finally:
        ACTIVE_PRIVACY_CONTEXT.reset(token)

    assert completed is True
    # 出站 wire 不含真实路径和密钥
    sent_content = client.calls[0]["messages"][0]["content"]
    assert "/home/demo/OrchidDemo" not in sent_content
    assert "sk-SYNTHETICTESTKEY" not in sent_content
    assert ws_alias in sent_content
    assert "<REDACTED:api_key_sk>" in sent_content

    # 本地流式展示已将别名还原为真实路径
    assert display == "Found /home/demo/OrchidDemo/src.py"

    # 安全遥测事件完整且零原文泄露
    types = [e["type"] for e in safe_events]
    assert types == ["privacy/request_checked", "privacy/request_sent"]
    raw_events_json = json.dumps(safe_events)
    assert "OrchidDemo" not in raw_events_json
    assert "sk-SYNTHETICTESTKEY" not in raw_events_json
    assert safe_events[1]["secret_hits"] == 1
    assert safe_events[1]["total_hits"] >= 2


def test_r23_inline_data_url_in_text_fails_closed() -> None:
    """R23: 纯文本中夹带 data:image/...;base64, 时同样 Fail-closed。"""
    scope = PrivacyScope(scope_id="dataurl", key=b"D" * 32)
    policy = PrivacyPolicySnapshot(enabled=True)
    with pytest.raises(PrivacyProxyError) as exc_info:
        transform_outbound_request(
            [{"role": "user", "content": "img=data:image/png;base64,AAAA"}],
            None,
            policy=policy,
            scope=scope,
        )
    assert exc_info.value.code == "PRIVACY_UNSUPPORTED"


@pytest.mark.asyncio
async def test_sdk_wire_masks_structured_credentials_schema_and_remembered_reasoning() -> None:
    """Production SDK entry: nested L1, plain quoted values and schema annotations."""
    client = _RecordingFakeClient()
    settings = Settings(api_key=SecretStr("sk-local-only-fixture"), model="test-model")
    llm = LLM(settings, client=client)  # type: ignore[arg-type]
    scope = PrivacyScope()
    policy = PrivacyPolicySnapshot(
        enabled=True,
        project_titles=("SyntheticProject",),
        workspaces=("/home/demo/SyntheticProject",),
    )
    provider = resolve_model(settings, settings.model).provider
    receiver = scope.partition(
        provider.id, provider.base_url, "sk-local-only-fixture", provider.api
    )
    receiver.chat_reasoning["call_a"] = 'password="fixture quoted passphrase"'
    token = ACTIVE_PRIVACY_CONTEXT.set(ActivePrivacyContext(policy, scope))
    try:
        messages = [
            {"role": "user", "content": "Inspect SyntheticProject"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_a",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps(
                                {
                                    "credentials": {"password": "ordinary multiword fixture pass"},
                                    "copy": "ordinary multiword fixture pass",
                                    "path": "/home/demo/SyntheticProject/notes.txt",
                                }
                            ),
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_a",
                "content": "ordinary multiword fixture pass",
            },
        ]
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "password": {"type": "string", "default": "fixture default pass"},
                            "path": {"type": "string", "examples": ["/home/demo/SyntheticProject"]},
                        },
                    },
                },
            }
        ]
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "report",
                "schema": {
                    "type": "object",
                    "properties": {
                        "summary": {"type": "string", "example": "SyntheticProject"},
                    },
                },
            },
        }
        async for _ in llm.stream_turn(
            messages,
            cast(Any, tools),
            response_format=response_format,  # type: ignore[arg-type]
        ):
            pass
    finally:
        ACTIVE_PRIVACY_CONTEXT.reset(token)
    wire = json.dumps(client.calls[0])
    for secret in (
        "ordinary multiword fixture pass",
        "fixture quoted passphrase",
        "fixture default pass",
        "SyntheticProject",
        "sk-local-only-fixture",
    ):
        assert secret not in wire
    assert "<REDACTED:secret>" in wire
    assert "{{WORKSPACE_" in wire
    assert "reasoning_content" in wire
    assert "response_format" in client.calls[0]


def test_receiver_identity_and_history_alias_capabilities() -> None:
    root = PrivacyScope()
    a = root.partition("provider", "https://a.example.com", "account-a", "openai-chat")
    b = root.partition("provider", "https://a.example.com", "account-b", "openai-chat")
    c = root.partition("provider", "https://b.example.com", "account-a", "openai-chat")
    d = PrivacyScope().partition("provider", "https://a.example.com", "account-a", "openai-chat")
    policy = PrivacyPolicySnapshot(enabled=True, workspaces=("/home/demo/ProjectAlpha",))
    request = [{"role": "user", "content": "/home/demo/ProjectAlpha"}]
    views = [
        transform_outbound_request(request, None, policy=policy, scope=s) for s in (a, b, c, d)
    ]
    aliases = [next(iter(v.issued_aliases)) for v in views]
    assert len(set(aliases)) == 4
    alias = aliases[0]
    previous = [{"role": "assistant", "content": alias}]
    assert not transform_outbound_request(previous, None, policy=policy, scope=a).issued_aliases
    a.confirm_issued(views[0].issued_aliases, views[0].scope_generation)
    assert transform_outbound_request(previous, None, policy=policy, scope=a).issued_aliases == {
        alias
    }
    assert not transform_outbound_request(previous, None, policy=policy, scope=b).issued_aliases
    assert not transform_outbound_request(
        [{"role": "user", "content": alias}],
        None,
        policy=policy,
        scope=a,
    ).issued_aliases
    root.reset()
    assert a.resolve_alias(alias) is None


@pytest.mark.asyncio
async def test_unselected_provider_never_falls_back_to_raw_request() -> None:
    client = _RecordingFakeClient()
    settings = Settings(
        api_key=SecretStr("fixture-account"),
        model="test-model",
        privacy_proxy=PrivacyProxySettings(enabled=True, providers=["another"]),
    )
    llm = LLM(settings, client=client)  # type: ignore[arg-type]
    with pytest.raises(LLMError):
        async for _ in llm.stream_turn([{"role": "user", "content": "local data"}]):
            pass
    assert not client.calls


@pytest.mark.asyncio
async def test_transport_failure_does_not_count_sent_or_authorize_alias() -> None:
    class FailedClient(_RecordingFakeClient):
        async def _create(self, **kwargs: Any) -> _FakeStream:
            self.calls.append(kwargs)
            raise ValueError("fixture local transport failure")

    client = FailedClient()
    settings = Settings(api_key=SecretStr("fixture-account"), model="test-model")
    llm = LLM(settings, client=client)  # type: ignore[arg-type]
    events: list[dict[str, Any]] = []
    scope = PrivacyScope()
    policy = PrivacyPolicySnapshot(enabled=True, project_titles=("SyntheticProject",))
    active = ActivePrivacyContext(policy, scope, event_sink=events.append, session_id="fixture")
    token = ACTIVE_PRIVACY_CONTEXT.set(active)
    try:
        with pytest.raises((ValueError, LLMError)):
            async for _ in llm.stream_turn([{"role": "user", "content": "SyntheticProject"}]):
                pass
    finally:
        ACTIVE_PRIVACY_CONTEXT.reset(token)
    assert any(e["type"] == "privacy/request_checked" for e in events)
    assert all(e["type"] != "privacy/request_sent" for e in events)
    assert active.binding_for("call_a") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["openai-responses", "anthropic", "gemini"])
async def test_actual_adapter_http_body_masks_and_counts_transport(
    monkeypatch: pytest.MonkeyPatch,
    api: str,
) -> None:
    """Use real protocol conversion and an HTTP MockTransport, not a helper-only test."""
    import httpx2

    from xsgent import protocols

    bodies: list[dict[str, Any]] = []

    async def respond(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        # Deliberately return a non-retriable response to prove actual request body
        # and accurate sent computation even though no model answer is accepted.
        return httpx2.Response(400, json={"error": {"message": "invalid request fixture"}})

    monkeypatch.setattr(
        protocols,
        "new_client",
        lambda endpoint: httpx2.AsyncClient(transport=httpx2.MockTransport(respond)),
    )
    settings = Settings(
        api=api,
        api_key=SecretStr("fixture-account"),
        model="test-model",
        privacy_proxy=PrivacyProxySettings(enabled=True),
    )
    context = ActivePrivacyContext(
        PrivacyPolicySnapshot(enabled=True, project_titles=("SyntheticProject",)),
        PrivacyScope(),
        event_sink=(events := []).append,  # type: ignore[var-annotated]
        session_id="fixture",
    )
    token = ACTIVE_PRIVACY_CONTEXT.set(context)
    llm = LLM(settings)
    try:
        with pytest.raises(LLMError):
            async for _ in llm.stream_turn(
                [
                    {
                        "role": "user",
                        "content": json.dumps(
                            {"password": "fixture ordinary password", "note": "SyntheticProject"}
                        ),
                    }
                ]
            ):
                pass
    finally:
        await llm.aclose()
        ACTIVE_PRIVACY_CONTEXT.reset(token)
    assert bodies
    assert "fixture ordinary password" not in json.dumps(bodies)
    assert "SyntheticProject" not in json.dumps(bodies)
    assert "<REDACTED:secret>" in json.dumps(bodies)
    assert sum(e["type"] == "privacy/request_sent" for e in events) == len(bodies)


@pytest.mark.asyncio
async def test_only_actual_request_aliases_bind_to_completed_tool_call() -> None:
    settings = Settings(api_key=SecretStr("fixture-account"), model="test-model")
    scope = PrivacyScope()
    provider = resolve_model(settings, settings.model).provider
    receiver = scope.partition(provider.id, provider.base_url, "fixture-account", provider.api)
    policy = PrivacyPolicySnapshot(enabled=True, workspaces=("/home/demo/ProjectAlpha",))
    stale = transform_outbound_request(
        [{"role": "user", "content": "/home/demo/ProjectAlpha/stale.txt"}],
        None,
        policy=policy,
        scope=receiver,
    )
    # Create a different unused alias in the same receiver's map. Precomputation
    # alone is never permission to restore it.
    unknown = receiver.engine_scope.alias_for("PATH", "/home/fixture/private.txt")

    class ToolClient(_RecordingFakeClient):
        async def _create(self, **kwargs: Any) -> _FakeStream:
            self.calls.append(kwargs)
            chunk = _FakeChunk()
            chunk.choices[0].delta.tool_calls = [
                SimpleNamespace(
                    index=0,
                    id="fixture_call",
                    function=SimpleNamespace(
                        name="read_file",
                        arguments=json.dumps({"path": unknown}),
                    ),
                )
            ]
            return _FakeStream([chunk, _FakeChunk("", finish_reason="tool_calls")])

    client = ToolClient()
    llm = LLM(settings, client=client)  # type: ignore[arg-type]
    active = ActivePrivacyContext(policy, scope)
    token = ACTIVE_PRIVACY_CONTEXT.set(active)
    try:
        async for _ in llm.stream_turn(
            [{"role": "user", "content": "/home/demo/ProjectAlpha/file.txt"}],
            [
                {
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "parameters": {
                            "type": "object",
                            "properties": {"path": {"type": "string"}},
                        },
                    },
                }
            ],  # type: ignore[arg-type]
        ):
            pass
    finally:
        ACTIVE_PRIVACY_CONTEXT.reset(token)
    binding = active.binding_for("fixture_call")
    assert binding is not None
    assert binding.scope is receiver
    assert binding.issued_aliases == stale.issued_aliases  # same WS root still in actual wire
    assert unknown not in binding.issued_aliases
    assert (
        binding.scope.resolve_alias(
            unknown,
            expected_generation=binding.generation,
            issued_aliases=binding.issued_aliases,
        )
        is None
    )
