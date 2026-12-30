"""Local text must remain useful after the in-memory privacy scope disappears."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import SecretStr
from test_llm import FakeStream, _chunk, _tool_delta

from xsgent.agent.compaction import compact_session
from xsgent.agent.loop import assistant_message
from xsgent.agent.privacy_context import bind_session_privacy
from xsgent.agent.session import SessionStore
from xsgent.agent.suggest import generate_structured_suggestions
from xsgent.agent.title import generate_session_title
from xsgent.config import PrivacyProxySettings, Settings
from xsgent.llm import LLM, AssistantTurn, LLMError, ReasoningDelta, TextDelta, TurnComplete
from xsgent.privacy_proxy import CallPrivacyBinding, PrivacyPolicySnapshot, PrivacyScope
from xsgent.redact_engine import CustomTermRule

_ALIAS = re.compile(r"\{\{(?:WORKSPACE|CUSTOM_TERM|WS|TERM|Project)_[a-z2-7]{12}\}\}")
_PROJECT = "OrchidLocalFixture"


@pytest.fixture
def local_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path / "home"))
    return Settings(
        api_key=SecretStr("fixture-account"),
        model="test-model",
        privacy_proxy=PrivacyProxySettings(enabled=True),
    )


class EchoClient:
    def __init__(self, raw: str, *, answer: str = "Inspect {alias}", tool: bool = False) -> None:
        self.raw = raw
        self.answer = answer
        self.tool = tool
        self.aliases: list[str] = []
        self.calls: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs: Any) -> FakeStream:
        self.calls.append(kwargs)
        serialized = json.dumps(kwargs["messages"], ensure_ascii=False)
        assert self.raw not in serialized
        matches = _ALIAS.findall(serialized)
        assert matches, serialized
        alias = matches[0]
        self.aliases.append(alias)
        output = self.answer.replace("{alias}", alias)
        # Character-at-a-time actual SDK stream, including partial alias lookahead.
        chunks = [_chunk(ch) for ch in output]
        for ch in alias:
            reasoning = _chunk()
            reasoning.choices[0].delta.reasoning_content = ch
            chunks.append(reasoning)
        if self.tool:
            chunks.append(
                _chunk(
                    tool_calls=[
                        _tool_delta(
                            0,
                            call_id="fixture_call",
                            name="read_file",
                            arguments=json.dumps({"path": alias + "/proof.txt"}),
                        )
                    ]
                )
            )
        return FakeStream(chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        "Local: {alias}/proof.txt",
        "```bash\ncd {alias}/proof.txt\n```\nLocal: {alias}",
        "```python\npath = '{alias}/proof.txt'\n```\nLocal: {alias}",
        "```yaml\npath: {alias}/proof.txt\n```\nLocal: {alias}",
        "```\n{alias}/proof.txt\n```\nLocal: {alias}",
    ],
)
async def test_sdk_stream_final_and_reloaded_history(
    tmp_path: Path,
    local_settings: Settings,
    answer: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "xsg-home"
    home.mkdir()
    monkeypatch.setenv("XSGENT_HOME", str(home))
    workspace = tmp_path / _PROJECT
    workspace.mkdir()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(workspace)
    session.append_message({"role": "user", "content": f"Inspect {workspace}"})
    policy = PrivacyPolicySnapshot(enabled=True, workspaces=(str(workspace),))
    client = EchoClient(str(workspace), answer=answer, tool=True)
    llm = LLM(local_settings, client=cast(Any, client))
    tools = [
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
    ]
    with bind_session_privacy(session, policy) as active:
        text: list[str] = []
        reasoning: list[str] = []
        turn = None
        async for event in llm.stream_turn(session.messages, cast(Any, tools)):
            if isinstance(event, TextDelta):
                text.append(event.text)
            elif isinstance(event, ReasoningDelta):
                reasoning.append(event.text)
            elif isinstance(event, TurnComplete):
                turn = event.turn
        assert turn is not None and active is not None
        alias = client.aliases[0]
        expected = answer.replace("{alias}", str(workspace))
        assert turn.content == "".join(text) == expected
        assert turn.parser_content == answer.replace("{alias}", alias)
        assert turn.reasoning == "".join(reasoning) == str(workspace)
        assert json.loads(turn.tool_calls[0].arguments)["path"] == alias + "/proof.txt"
        assert active.binding_for("fixture_call") is not None
        # Local reasoning goes to local consumers; the vendor cache must stay masked.
        provider = llm._route.provider
        receiver = active.scope.partition(
            provider.id, provider.base_url, "fixture-account", provider.api, session_id=session.id
        )
        assert receiver.chat_reasoning["fixture_call"] == alias
        # Generic deepcopy cannot traverse a live scope lock.
        assert copy.deepcopy(turn).content == turn.content
        # Session stores only its canonical local text, no mapping/capability.
        session.append_message(assistant_message(turn))
        session.append_message({"role": "tool", "tool_call_id": "fixture_call", "content": "done"})
    # Reopen from disk and deliberately use a fresh scope.
    reopened = store.load(session.id)
    assert reopened._privacy_scope is None
    assert any(message.get("content") == expected for message in reopened.messages)
    second = EchoClient(str(workspace), answer="Reopened {alias}")
    with bind_session_privacy(reopened, policy):
        reopened.append_message({"role": "user", "content": "Continue inspection"})
        async for _ in LLM(local_settings, client=cast(Any, second)).stream_turn(reopened.messages):
            pass
    # 0047-RC v2.2: same local OS user gets identical aliases across session reload
    assert second.aliases[0] == client.aliases[0]


@pytest.mark.asyncio
async def test_title_suggestion_and_compaction_persist_local_values(
    tmp_path: Path,
    local_settings: Settings,
) -> None:
    root = tmp_path / _PROJECT
    root.mkdir()
    store = SessionStore(tmp_path / "sessions")
    session = store.create(root)
    session.append_message({"role": "user", "content": f"Inspect {_PROJECT}"})
    session.append_message({"role": "assistant", "content": f"Found {_PROJECT}"})
    policy = PrivacyPolicySnapshot(enabled=True, project_titles=(_PROJECT,))
    with bind_session_privacy(session, policy):
        title = await generate_session_title(
            LLM(local_settings, client=cast(Any, EchoClient(_PROJECT))),
            session,
        )
        assert title is not None
        assert title == f"Inspect {_PROJECT}"
        session.set_title(title)
        suggestions = await generate_structured_suggestions(
            LLM(
                local_settings,
                client=cast(Any, EchoClient(_PROJECT, answer="[verify] Test {alias}")),
            ),
            session,
            count=1,
        )
        assert [item.text for item in suggestions] == [f"Test {_PROJECT}"]
        assert suggestions[0].direction == "verify"
        assert await compact_session(
            LLM(
                local_settings, client=cast(Any, EchoClient(_PROJECT, answer="Objective: {alias}"))
            ),
            session,
            max_context_tokens=128_000,
            force=True,
        )
    saved = store.load(session.id)
    assert saved.title == f"Inspect {_PROJECT}"
    assert saved.compaction_summary == f"Objective: {_PROJECT}"


@pytest.mark.asyncio
async def test_structured_response_keeps_controls_and_escapes(
    tmp_path: Path,
    local_settings: Settings,
) -> None:
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    value = 'fixture"\\LocalPath'
    policy = PrivacyPolicySnapshot(enabled=True, custom_terms=(CustomTermRule(term=value),))
    client = EchoClient(value, answer='{"verdict":"{alias}","description":"{alias}"}')
    with bind_session_privacy(session, policy):
        parts: list[str] = []
        turn = None
        async for event in LLM(local_settings, client=cast(Any, client)).stream_turn(
            [{"role": "user", "content": value}], response_format={"type": "json_object"}
        ):
            if isinstance(event, TextDelta):
                parts.append(event.text)
            elif isinstance(event, TurnComplete):
                turn = event.turn
        assert turn is not None
        parsed = json.loads(turn.content)
        assert turn.content == "".join(parts)
        assert parsed["verdict"] == client.aliases[0] == parsed["description"]
        assert turn.restore_text_value(parsed["description"]) == value
        # Implicit JSON response (e.g. goal evaluation) remains opaque too.
        implicit = EchoClient(value, answer='{"verdict":"met","reason":"{alias}"}')
        async for event in LLM(local_settings, client=cast(Any, implicit)).stream_turn(
            [{"role": "user", "content": value}]
        ):
            if isinstance(event, TurnComplete):
                parsed = json.loads(event.turn.content)
                assert parsed["verdict"] == "met"
                assert event.turn.restore_text_value(parsed["reason"]) == value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer", ["Final only {alias}", "```bash\ncd {alias}\n```\nPath: {alias}"]
)
async def test_final_only_wire_response_and_blocked_ids(
    tmp_path: Path,
    local_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
) -> None:
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    policy = PrivacyPolicySnapshot(enabled=True, project_titles=(_PROJECT,))
    llm = LLM(local_settings, client=cast(Any, EchoClient(_PROJECT)))

    async def final_only(messages: Any, tools: Any, response_format: Any, **kwargs: Any):
        body = {"messages": messages}
        kwargs["on_sent"](body, True)
        alias = _ALIAS.search(json.dumps(body)).group()  # type: ignore[union-attr]
        yield TurnComplete(AssistantTurn(answer.replace("{alias}", alias), reasoning=alias))

    monkeypatch.setattr(llm, "_stream_once_wire", final_only)
    with bind_session_privacy(session, policy):
        events = [e async for e in llm.stream_turn([{"role": "user", "content": _PROJECT}])]
    last = cast(TurnComplete, events[-1])
    assert last.turn.content == answer.replace("{alias}", _PROJECT)
    assert last.turn.reasoning == _PROJECT
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == last.turn.content

    blocked: list[dict[str, Any]] = []
    bad_policy = PrivacyPolicySnapshot(enabled=True, providers=("not-current-provider",))
    with bind_session_privacy(session, bad_policy, event_sink=blocked.append):
        for mode in ("off", "enforce"):
            with pytest.raises(LLMError):
                async for _ in llm.stream_turn(
                    [{"role": "user", "content": _PROJECT}],
                    request_mode=mode,
                ):
                    pass
    event_ids = [e["request_id"] for e in blocked if e["type"] == "privacy/request_blocked"]
    assert len(event_ids) == 2 and len(set(event_ids)) == 2 and all(event_ids)


@pytest.mark.parametrize(
    "head,tail,opaque",
    [
        ("```bash\n", "\n```\nDetails: ", False),
        ("```python\n", "\n```\nDetails: ", False),
        ("```yaml\n", "\n```\nDetails: ", False),
        ("```\n", "\n```\nDetails: ", False),
        ("```jsonnet\n", "\n```\nDetails: ", False),
        ("  ````bash\n", "\n````\nDetails: ", False),
        ("~~~yaml\n", "\n~~~\nDetails: ", False),
        ("```json\n", "\n```\nDetails: ", True),
        ("``` JSONC\r\n", "\r\n```\nDetails: ", True),
        ("~~~json\n", "\n~~~\nDetails: ", True),
        ("```" + " " * 65 + "json\n", "\n```\nDetails: ", True),
        ('{"path":"', '","other":"', True),
    ],
)
def test_fence_initial_classification_is_chunk_independent(
    head: str,
    tail: str,
    opaque: bool,
) -> None:
    from xsgent.privacy_proxy import StreamRehydrator

    scope = PrivacyScope()
    value = 'fixture"\\LocalPath'
    alias = scope.engine_scope.alias_for("WS", value, free_text=True)
    project = scope.engine_scope.alias_for("PROJECT", _PROJECT, free_text=False)
    host = scope.engine_scope.alias_for("HOST", "demo.internal", free_text=True)
    unissued = scope.engine_scope.alias_for("HOST", "never-sent.internal", free_text=True)
    issued = {alias, project, host}
    scope.confirm_issued(issued, scope.generation)
    # Unknown aliases and irreversible credentials must stay unchanged.
    suffix = f" {unissued} Project_aaaaaaaaaaaa <REDACTED:secret>"
    body = head + alias + tail + project + " " + host + suffix
    expected = body if opaque else head + value + tail + _PROJECT + " demo.internal" + suffix
    for chunks in ([body], list(body), *([body[:i], body[i:]] for i in range(len(body) + 1))):
        rehydrator = StreamRehydrator(
            scope,
            issued_aliases=issued,
            expected_generation=scope.generation,
            protect_structured=True,
        )
        assert "".join(rehydrator.feed(c) for c in chunks) + rehydrator.flush() == expected


@pytest.mark.asyncio
async def test_explicit_preserve_model_text_overrides_ordinary_fence(
    tmp_path: Path,
    local_settings: Settings,
) -> None:
    session = SessionStore(tmp_path / "sessions").create(tmp_path)
    policy = PrivacyPolicySnapshot(enabled=True, project_titles=(_PROJECT,))
    answer = "```bash\ncd {alias}\n```\nDetails: {alias}"
    client = EchoClient(_PROJECT, answer=answer)
    with bind_session_privacy(session, policy):
        events = [
            e
            async for e in LLM(local_settings, client=cast(Any, client)).stream_turn(
                [{"role": "user", "content": _PROJECT}],
                preserve_model_text=True,
            )
        ]
    last = cast(TurnComplete, events[-1]).turn
    assert last.content == last.parser_content == answer.replace("{alias}", client.aliases[0])
    assert "".join(e.text for e in events if isinstance(e, TextDelta)) == last.content


def test_unknown_or_malformed_alias_does_not_expand() -> None:
    scope = PrivacyScope()
    alias = scope.engine_scope.alias_for("PROJECT", _PROJECT, free_text=False)
    binding = CallPrivacyBinding(scope, scope.generation, frozenset({alias}))
    from xsgent.privacy_proxy import StreamRehydrator

    for value in (alias + "x", "prefix" + alias, "Project_aaaaaaaaaaaa"):
        r = StreamRehydrator(binding.scope, issued_aliases=binding.issued_aliases)
        assert "".join(r.feed(ch) for ch in value) + r.flush() == value
